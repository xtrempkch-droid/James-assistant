"""Servidor HTTP do Hub Orquestrador (GDS secao 5, 11 e 13).

Expoe ``/v1/ask`` e ``/v1/forget`` autenticados por ``X-API-Key``, mais leitura
publica de saude, versao, registry, saudacao e chime. Fala com os binarios
externos (``llama-server``, STT, TTS) por ``urllib`` em ``127.0.0.1``.

Nao faz streaming de audio, nao sintetiza saudacao, nao gerencia GPU e nao trata
login web -- esses papeis vivem em ``hub/greetings.py``, ``hub/budget.py`` e
``hub/admin.py``.

Privacidade: nenhum log contem body, audio ou API key; apenas caminho, device,
status e latencia.
"""

from __future__ import annotations

import base64
import datetime
import http.client
import http.server
import json
import logging
import signal
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any

from hub import __version__, rawlog
from hub.auth import AuthError, DeviceStore, authenticate
from hub.budget import compute_for_model
from hub.greetings import GreetingSelector
from hub.memory import MemoryStore
from hub.routing import (DEFAULT_PRIORITY, PRIORITY_RANK, ModelRegistry,
                          Queue, clamp_priority)
from hub.web import WebLookup, format_for_prompt
from hub.window import WindowManager

logger = logging.getLogger(__name__)

MAX_BODY_BYTES = 10 * 1024 * 1024
MAX_WINDOWS = 5
WINDOW_TTL_S = 60.0
DEFAULT_MAX_TOKENS = 512
SYSTEM_PROMPT = "Voce e o assistente residencial. Responda em portugues."
GIT_COMMIT = "dev"

TIMEOUT_STT = 30
TIMEOUT_LLM = 120
# Teto de tokens de resposta para pedido ``low``. O chat do navegador e' o caso
# de uso: respostas curtas significam geracao curta, e geracao curta significa
# que um pedido de voz que chegue logo depois espera menos. E' o mesmo
# compromisso do "chat gratuito": menos texto, menos espera para os outros.
LOW_PRIORITY_MAX_TOKENS = 256
# Quanto tempo o cliente deve esperar antes de tentar de novo quando o
# assistente esta' ocupado com um pedido mais importante.
BUSY_RETRY_AFTER_S = 15
TIMEOUT_TTS = 10
TIMEOUT_HEALTH = 2

class _Conflict(RuntimeError):
    """Janela em estado inesperado (defesa contra 409)."""


class _QueueFull(RuntimeError):
    """Fila do modelo cheia: vira 429 com ``Retry-After``."""

    def __init__(self, retry_after_s: int = 30) -> None:
        super().__init__("fila cheia")
        self.retry_after_s = int(retry_after_s)


class _Busy(RuntimeError):
    """Pedido de prioridade baixa recusado: um pedido mais importante ocupa o modelo.

    Vira 429 com ``Retry-After`` e uma mensagem que o cliente pode mostrar tal
    como esta'. Nao e' erro do pedido -- e' a politica de prioridade
    funcionando, e por isso o texto tem que dizer isso.
    """

    def __init__(self, retry_after_s: int = BUSY_RETRY_AFTER_S,
                 detail: str | None = None) -> None:
        super().__init__("assistente ocupado")
        self.retry_after_s = int(retry_after_s)
        self.detail = detail or ("o assistente esta' atendendo um pedido "
                                 "mais importante; tente de novo em instantes")


class _TooManyWindows(RuntimeError):
    """Limite global de janelas atingido: vira 429."""

    def __init__(self, retry_after_s: int = 5) -> None:
        super().__init__("muitas janelas abertas")
        self.retry_after_s = int(retry_after_s)


def _utcnow() -> datetime.datetime:
    """Agora em UTC naive."""
    return datetime.datetime.utcnow()


# Porta do socket TCP (linha JSON). Fica ao lado do HTTP porque os satelites
# simples -- microcontrolador sem pilha HTTP, netcat, script de teste -- nao
# tem cliente HTTP a mao. Mesma autenticacao: X-API-Key no corpo ou no cabecalho.
SOCKET_PORT = 5001


def api_index() -> dict:
    """Descricao da API, segura para mostrar sem autenticacao."""
    return {
        "service": "james-assistant",
        "version": __version__,
        "git_commit": GIT_COMMIT,
        "auth": {
            "header": "X-API-Key",
            "note": "toda rota /v1 exige a chave; cada chave identifica um "
                    "device_id e o canal de audio de volta",
        },
        "endpoints": [
            {"method": "GET", "path": "/v1/health", "auth": False,
             "purpose": "sinal de vida e disponibilidade de cada modelo"},
            {"method": "GET", "path": "/v1/version", "auth": False,
             "purpose": "versao e commit"},
            {"method": "GET", "path": "/v1/models", "auth": False,
             "purpose": "modelos do registry com estado"},
            {"method": "GET", "path": "/v1/greeting", "auth": True,
             "purpose": "saudacao em audio (WAV) para o device"},
            {"method": "GET", "path": "/v1/chime", "auth": True,
             "purpose": "bipe de confirmacao (WAV)"},
            {"method": "POST", "path": "/v1/ask", "auth": True,
             "purpose": "pergunta em texto; devolve a resposta"},
            {"method": "POST", "path": "/v1/forget", "auth": True,
             "purpose": "apaga memoria de um intervalo"},
            {"method": "POST", "path": "/v1/windows/resume", "auth": True,
             "purpose": "reabre uma conversa anterior a partir do historico"},
        ],
        "socket": {
            "port": SOCKET_PORT,
            "protocol": "uma requisicao JSON por linha; uma resposta JSON por linha",
            "example": '{"api_key": "<chave>", "path": "/v1/health"}',
        },
    }


class HubState:
    """Dependencias do Hub ja construidas e prontas para servir.

    Tudo o que um handler precisa vive aqui: memoria, devices, registry,
    janelas, saudacoes e uma fila por modelo ``llm``. ``memory.init()`` roda no
    construtor, entao o estado so existe se o armazenamento estiver utilizavel.
    """

    def __init__(self, memoria_dir: str, config_dir: str, schema_dir: str,
                 state_dir: str = "/var/lib/hub") -> None:
        """Monta as dependencias e inicializa o armazenamento."""
        # Guardado tambem como caminho: retomar uma conversa le o raw direto
        # (``hub.rawlog``), sem passar pelo SQLite.
        self.memoria_dir = str(memoria_dir)
        self.memory = MemoryStore(memoria_dir, schema_dir)
        self.devices = DeviceStore(f"{config_dir}/devices.json")
        self.registry = ModelRegistry(f"{config_dir}/models.json")
        self.windows = WindowManager(max_windows=MAX_WINDOWS, window_ttl_s=WINDOW_TTL_S)
        self.greetings: GreetingSelector | None = self._build_greetings(
            config_dir, memoria_dir)
        # Consultas externas: desligado a menos que /config/internet.yaml exista
        # com enabled: true. Desligado, WebLookup.lookup() devolve None sem
        # tocar a rede -- o comportamento offline de sempre.
        self.web = WebLookup(config_dir, state_dir)
        self.queues: dict[str, Queue] = {}
        for model in self.registry.all():
            if model.get("role") == "llm" and isinstance(model.get("max_queue"), int):
                self.queues[str(model["name"])] = Queue(
                    int(model["max_queue"]), int(model.get("queue_ttl_s", 30)))
        self._lock = threading.Lock()
        # Quantos pedidos cada modelo esta' atendendo agora, por prioridade.
        # E' o que permite o chat por texto ceder para a voz: sem saber o que
        # esta' EM CURSO, a fila so' contabiliza -- e o chat seguraria o modelo
        # por dezenas de segundos enquanto alguem fala na sala.
        self._inflight: dict[str, dict[str, int]] = {}
        self._inflight_lock = threading.Lock()
        self._started_at = _utcnow()
        self._budgets: dict[str, int] = {}
        self.memory.init()
        logger.info("HubState pronto: %d device(s), %d modelo(s), %d fila(s)",
                    self.devices.count(), len(self.registry.all()), len(self.queues))

    @staticmethod
    def _build_greetings(config_dir: str, memoria_dir: str) -> GreetingSelector | None:
        """Cria o seletor de saudacoes; config ausente degrada para ``None``.

        Saudacao e cosmetica: um ``greetings.yaml`` faltando nao deve impedir o
        Hub de atender. Os endpoints devolvem 204 nesse caso.
        """
        try:
            return GreetingSelector(
                config_path=f"{config_dir}/greetings.yaml",
                cache_dir=f"{config_dir}/../cache/greetings",
                state_path=f"{memoria_dir}/../greetings_state.json")
        except ValueError as exc:
            logger.warning("saudacoes desabilitadas: %s", exc)
            return None

    @property
    def uptime_s(self) -> int:
        """Segundos desde a construcao do estado."""
        return int((_utcnow() - self._started_at).total_seconds())

    def begin_request(self, model_name: str, priority: str) -> bool:
        """Reserva a vez do modelo; ``False`` se um pedido mais importante ocupa.

        Pedido ``low`` (chat por texto) e' recusado enquanto houver qualquer
        pedido de prioridade maior em curso. Pedido de prioridade maior nunca e'
        recusado por causa de um ``low`` -- e' a garantia de que o chat nao
        atrapalha a voz, e o motivo de existir a reserva.
        """
        with self._inflight_lock:
            counts = self._inflight.setdefault(str(model_name), {})
            if priority == "low":
                busy = sum(count for other, count in counts.items() if other != "low")
                if busy:
                    logger.info(
                        "pedido low recusado: %d pedido(s) de maior prioridade "
                        "em curso em %s", busy, model_name)
                    return False
            counts[priority] = counts.get(priority, 0) + 1
            return True

    def end_request(self, model_name: str, priority: str) -> None:
        """Libera a reserva feita por :meth:`begin_request`."""
        with self._inflight_lock:
            counts = self._inflight.get(str(model_name))
            if not counts:
                return
            remaining = counts.get(priority, 0) - 1
            if remaining > 0:
                counts[priority] = remaining
            else:
                counts.pop(priority, None)
            if not counts:
                self._inflight.pop(str(model_name), None)

    def inflight(self) -> dict[str, dict[str, int]]:
        """Copia de quem esta' usando cada modelo agora (para health/testes)."""
        with self._inflight_lock:
            return {name: dict(counts) for name, counts in self._inflight.items()}

    def budget_tokens(self, model: dict) -> int:
        """Tokens de contexto do modelo, calculados uma vez por processo.

        ``context_budget_tokens: "AUTO"`` significa "calculado no boot". Como o
        calculo detecta GPU e le o header GGUF, o resultado fica em cache; falha
        vira 0, o que apenas desliga o resumo antecipado da janela.
        """
        declared = model.get("context_budget_tokens")
        if isinstance(declared, int) and not isinstance(declared, bool):
            return max(int(declared), 0)

        name = str(model.get("name", ""))
        with self._lock:
            if name in self._budgets:
                return self._budgets[name]

        try:
            tokens = int(compute_for_model(
                int(model.get("gpu", 0)), str(model.get("model_file", "")),
                str(model.get("cache_type", "fp16"))).get("budget_final", 0))
        except Exception:
            logger.warning("budget de %s indisponivel; janela sem resumo antecipado", name)
            logger.debug("detalhe do budget", exc_info=True)
            tokens = 0

        with self._lock:
            self._budgets[name] = tokens
        return tokens


# --------------------------- chamadas externas ----------------------------


def _post_json(port: int, path: str, payload: dict, timeout: int) -> bytes:
    """POST JSON em ``127.0.0.1:<port><path>`` e devolve o corpo cru.

    Levanta ``RuntimeError`` com detalhe curto para connection refused, timeout
    ou status nao-2xx. O corpo nunca entra em log.
    """
    url = f"http://127.0.0.1:{int(port)}{path}"
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        url, data=data, method="POST",
        headers={"Content-Type": "application/json; charset=utf-8"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.read()
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"servico em {port} retornou HTTP {exc.code}") from None
    except (socket.timeout, TimeoutError):
        raise RuntimeError(f"timeout de {timeout}s ao falar com a porta {port}") from None
    except urllib.error.URLError as exc:
        raise RuntimeError(f"servico na porta {port} indisponivel: {exc.reason}") from None
    except (OSError, http.client.HTTPException) as exc:
        # IncompleteRead e resposta truncada sao HTTPException, nao OSError.
        raise RuntimeError(f"falha de rede na porta {port}: {exc}") from None


def _port_of(model: dict) -> int:
    """Porta local do modelo, com erro legivel se ausente."""
    port = model.get("port")
    if not isinstance(port, int):
        raise RuntimeError(f"modelo {model.get('name')!r} sem porta valida")
    return port


def _call_stt(model: dict, audio_b64: str, timeout: int = TIMEOUT_STT) -> str:
    """Transcreve audio base64 via servico STT e devolve o texto."""
    started = time.monotonic()
    raw = _post_json(_port_of(model), "/v1/audio/transcriptions",
                     {"audio_b64": audio_b64}, timeout)
    try:
        text = json.loads(raw.decode("utf-8")).get("text", "")
    except (json.JSONDecodeError, UnicodeDecodeError, AttributeError):
        raise RuntimeError("resposta invalida do servico STT") from None
    logger.debug("stt: %d bytes -> %d chars em %.0f ms", len(audio_b64),
                 len(text), (time.monotonic() - started) * 1000)
    return str(text)


def _call_llm(model: dict, messages: list, timeout: int = TIMEOUT_LLM,
              max_tokens_cap: int | None = None) -> str:
    """Consulta o ``llama-server`` no formato OpenAI e devolve a resposta.

    ``max_tokens_cap`` reduz o teto de tokens da resposta. Usado para pedidos de
    prioridade baixa: gerar menos tokens e' o que faz a geracao terminar mais
    cedo, e e' assim que o chat por texto deixa de segurar a voz por dezenas de
    segundos.
    """
    started = time.monotonic()
    limit = int(model.get("max_tokens") or DEFAULT_MAX_TOKENS)
    if max_tokens_cap is not None and max_tokens_cap > 0:
        limit = min(limit, int(max_tokens_cap))
    payload = {
        "model": str(model.get("name", "assistente")),
        "messages": messages,
        "max_tokens": max(limit, 1),
        "temperature": 0.7,
    }
    raw = _post_json(_port_of(model), "/v1/chat/completions", payload, timeout)
    try:
        choices = json.loads(raw.decode("utf-8"))["choices"]
        text = choices[0]["message"]["content"]
    except (json.JSONDecodeError, UnicodeDecodeError, KeyError, IndexError, TypeError):
        raise RuntimeError("resposta invalida do llama-server") from None
    logger.debug("llm: %d chars em %.0f ms", len(str(text)),
                 (time.monotonic() - started) * 1000)
    return str(text)


def _call_tts(model: dict, text: str, timeout: int = TIMEOUT_TTS) -> bytes:
    """Sintetiza ``text`` e devolve os bytes do WAV."""
    started = time.monotonic()
    payload = {"text": text, "voice": str(model.get("voice", "pt-br-female-1")),
               "speed": 1.0}
    audio = _post_json(_port_of(model), "/v1/synthesize", payload, timeout)
    logger.debug("tts: %d chars -> %d bytes em %.0f ms", len(text), len(audio),
                 (time.monotonic() - started) * 1000)
    return audio


def _check_health(model: dict, timeout: int = TIMEOUT_HEALTH) -> bool:
    """``True`` se ``GET /health`` do modelo responde 2xx."""
    url = f"http://127.0.0.1:{int(model.get('port', 0))}/health"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            return 200 <= int(response.status) < 300
    except (urllib.error.URLError, OSError, ValueError):
        return False


# ------------------------------ /v1/ask -----------------------------------


def _first_with_role(registry: ModelRegistry, role: str) -> dict | None:
    """Primeiro modelo do registry com o papel pedido."""
    return next((m for m in registry.all() if m.get("role") == role), None)


def _validate_ask_body(body: dict) -> dict:
    """Normaliza e valida o body de ``/v1/ask``; ``ValueError`` quando invalido."""
    if not isinstance(body, dict):
        raise ValueError("corpo deve ser um objeto JSON")

    mode = body.get("input_mode", "text")
    if mode not in ("text", "audio"):
        raise ValueError("input_mode deve ser 'text' ou 'audio'")

    model = body.get("model") or ""
    if not isinstance(model, str):
        raise ValueError("model deve ser string")

    text = body.get("input_text", "")
    audio = body.get("input_audio_b64", "")
    if mode == "text" and (not isinstance(text, str) or not text.strip()):
        raise ValueError("input_text obrigatorio quando input_mode=text")
    if mode == "audio" and (not isinstance(audio, str) or not audio):
        raise ValueError("input_audio_b64 obrigatorio quando input_mode=audio")

    include_memory = body.get("include_memory", False)
    if not isinstance(include_memory, bool):
        raise ValueError("include_memory deve ser booleano")

    response_mode = body.get("response_mode", "text")
    # GDS secao 5 chama de "audio_stream", o codigo historicamente de "audio".
    # Aceitar os dois evita firmware escrito contra o GDS tomar 400.
    if response_mode == "audio_stream":
        response_mode = "audio"
    if response_mode not in ("text", "audio"):
        raise ValueError("response_mode deve ser 'audio_stream', 'audio' ou 'text'")

    ttl = body.get("window_ttl_s", 60)
    if isinstance(ttl, bool) or not isinstance(ttl, (int, float)) or ttl <= 0:
        raise ValueError("window_ttl_s deve ser numero positivo")

    # "comece uma conversa nova": encerra a janela atual do device antes de
    # abrir a proxima. Sem isto, quem conversa por texto nao tinha como
    # recomecar sem esperar o TTL -- todo pedido reaproveita a janela do
    # device, por desenho.
    new_window = body.get("new_window", False)
    if not isinstance(new_window, bool):
        raise ValueError("new_window deve ser booleano")

    # Dica de escalonamento. So' REBAIXA (ver clamp_priority): o cliente pode
    # dizer "pode me deixar por ultimo", nunca "passe na frente dos outros".
    priority = body.get("priority")
    if priority is not None:
        if not isinstance(priority, str) or priority not in PRIORITY_RANK:
            raise ValueError("priority deve ser 'low', 'normal' ou 'high'")

    return {"input_mode": mode, "model": model, "input_text": text,
            "input_audio_b64": audio, "include_memory": include_memory,
            "response_mode": response_mode, "window_ttl_s": float(ttl),
            "new_window": new_window, "priority": priority}


def _resolve_llm(registry: ModelRegistry, name: str) -> dict:
    """Modelo LLM pedido (ou o primeiro) e confirma que esta de pe."""
    if name:
        model = registry.get(name)
        if model is None:
            raise ValueError(f"modelo inexistente: {name}")
        if model.get("role") != "llm":
            raise ValueError(f"modelo {name!r} nao e de papel 'llm'")
    else:
        model = _first_with_role(registry, "llm")
        if model is None:
            raise ValueError("nenhum modelo 'llm' no registry")

    if not _check_health(model):
        raise RuntimeError(f"modelo {model.get('name')!r} indisponivel")
    return model


def _close_device_window(state: HubState, device: dict, reason: str) -> None:
    """Encerra a janela aberta do device, se houver uma.

    Usado pelo ``new_window`` do ``/v1/ask``. Encerrar (em vez de remover) deixa
    o resumo da janela acontecer pelo caminho normal, igual ao silencio.
    """
    device_id = str(device["device_id"])
    for current in list(getattr(state.windows, "_windows", {}).values()):
        if current.device_id == device_id and current.state == "ABERTA":
            state.windows.close(current.window_id, reason)
            logger.info("janela %s encerrada a pedido (new_window=%s)",
                        current.window_id, device_id)


def _acquire_window(state: HubState, device: dict, model: dict,
                    ttl_s: float):
    """Obtem a janela do device; ``_TooManyWindows``/``_Conflict`` em recusa."""
    window = state.windows.get_or_create(
        str(device["device_id"]), "__anon__", state.budget_tokens(model))
    if window is None:
        raise _TooManyWindows()
    if window.state != "ABERTA":
        raise _Conflict(f"janela {window.window_id} em estado {window.state}")
    window.window_ttl_s = ttl_s
    return window


def _enqueue(state: HubState, model: dict, device: dict, request: dict) -> None:
    """Coloca o pedido na fila do modelo e retira-o em seguida.

    v1 nao espera de verdade: o push/pop existe para aplicar a politica de
    transbordo (429) e para que a fila reflita a carga. Sob concorrencia o pop
    pode devolver outro pedido; nesse caso apenas registramos, porque ambos os
    pedidos seguem para o modelo.
    """
    queue = state.queues.get(str(model.get("name")))
    if queue is None:
        return

    req_id = queue.push(dict(request), str(device.get("priority", DEFAULT_PRIORITY)))
    if req_id is None:
        raise _QueueFull(retry_after_s=int(model.get("queue_ttl_s", 30)))

    taken = queue.pop()
    if taken is not None and taken.get("request_id") != request.get("request_id"):
        logger.warning("fila de %s devolveu %r ao inves de %r; seguindo",
                       model.get("name"), taken.get("request_id"), req_id)


# Quantos turnos anteriores entram no prompt. O limite de tokens tambem
# protege, mas um teto de turnos evita um prompt gigante quando as mensagens sao
# curtas ("ok", "sim").
MAX_HISTORY_TURNS = 12
# Fracao do contexto reservada para o historico. O resto e' do system prompt, da
# memoria e da resposta que o modelo ainda vai gerar -- estourar o contexto faz
# o llama.cpp truncar pelo INICIO, jogando fora justamente o system prompt.
HISTORY_BUDGET_FRACTION = 0.5
# Mesma estimativa usada em window.py (len // 4). Serve para decidir o corte,
# nao para medir de verdade.
def _approx_tokens(text: str) -> int:
    return len(text or "") // 4


def _history_messages(window: "object | None", model: dict, state: HubState
                      ) -> list:
    """Turnos anteriores da janela, do mais antigo para o mais recente.

    Sem isto o Hub era **sem memoria de conversa**: cada pergunta era enviada
    sozinha ao modelo. Medido no servidor real, dois pedidos na mesma janela:

        > "Meu nome e Charles. Guarde isso."
        < "Claro, Charles. Estou pronto para ajudar."
        > "Qual e o meu nome?"
        < "Desculpe, mas nao tenho informacoes sobre seu nome."

    A janela existia (mesmo `window_id`, `turn_num` 2 e 3) e os turnos estavam
    gravados em `window.turns`; eles simplesmente nunca eram enviados.
    """
    turns = list(getattr(window, "turns", None) or [])
    if not turns:
        return []

    budget = state.budget_tokens(model)
    limit = int(budget * HISTORY_BUDGET_FRACTION) if budget > 0 else 0

    recent = turns[-MAX_HISTORY_TURNS:]
    messages: list[dict] = []
    used = 0
    # Do mais recente para o mais antigo, para o corte descartar o comeco da
    # conversa e nao o que acabou de ser dito.
    for turn in reversed(recent):
        cost = _approx_tokens(turn.get("text_in", "")) + \
            _approx_tokens(turn.get("text_out", ""))
        if limit and used + cost > limit:
            logger.debug("historico cortado em %d turno(s) por orcamento", len(messages) // 2)
            break
        messages.insert(0, {"role": "assistant",
                            "content": str(turn.get("text_out", ""))})
        messages.insert(0, {"role": "user",
                            "content": str(turn.get("text_in", ""))})
        used += cost
    return messages


def _build_messages(state: HubState, device: dict, input_text: str,
                    include_memory: bool, window: "object | None" = None,
                    model: dict | None = None,
                    web_context: str | None = None) -> list:
    """Monta as mensagens do chat: system, memoria, externo, historico e pergunta."""
    messages = [{"role": "system", "content": SYSTEM_PROMPT}]

    if web_context:
        # Antes do historico: e' informacao de apoio para a pergunta atual, nao
        # parte da conversa.
        messages.append({"role": "system", "content": web_context})

    if include_memory and input_text:
        try:
            hits = state.memory.search(query=input_text,
                                       device_id=str(device["device_id"]), limit=5)
        except Exception:
            logger.warning("busca na memoria falhou; seguindo sem contexto")
            hits = []
        if hits:
            snippets = "\n".join(f"- {hit.get('snippet') or hit.get('content', '')[:200]}"
                                 for hit in hits)
            messages.append({"role": "system",
                             "content": f"Contexto da memoria:\n{snippets}"})

    messages.extend(_history_messages(window, model or {}, state))
    messages.append({"role": "user", "content": input_text})
    return messages


def _external_context(state: HubState, input_text: str) -> str | None:
    """Contexto de uma consulta externa curta, ou ``None``.

    Desligado por padrao: sem ``/config/internet.yaml`` com ``enabled: true``
    esta funcao devolve ``None`` na primeira linha e nada muda no
    comportamento offline do projeto.

    Qualquer falha devolve ``None`` -- a resposta sai sem o dado extra em vez de
    virar erro. Uma pergunta sobre o clima nunca deve falhar porque a internet
    da casa caiu.
    """
    lookup = getattr(state, "web", None)
    if lookup is None or not lookup.enabled:
        return None
    try:
        result = lookup.lookup(input_text)
    except Exception:
        logger.warning("consulta externa falhou; seguindo sem contexto",
                       exc_info=True)
        return None
    return format_for_prompt(result) if result is not None else None


def _synthesize(state: HubState, response_text: str) -> str | None:
    """Converte a resposta em WAV base64; ``None`` quando TTS nao esta disponivel."""
    tts_model = _first_with_role(state.registry, "tts")
    if tts_model is None:
        logger.warning("response_mode=audio sem modelo 'tts' no registry")
        return None
    try:
        audio = _call_tts(tts_model, response_text)
    except RuntimeError as exc:
        logger.warning("TTS falhou (%s); respondendo sem audio", exc)
        return None
    return base64.b64encode(audio).decode("ascii")


def _handle_ask_impl(state: HubState, device: dict, body: dict) -> dict:
    """Logica de ``/v1/ask`` sem HTTP: valida, chama STT/LLM/TTS e grava.

    ``ValueError`` vira 400, ``_QueueFull``/``_TooManyWindows``/``_Busy`` viram
    429, ``_Conflict`` vira 409 e qualquer ``RuntimeError`` vira 503.
    """
    started = time.monotonic()
    fields = _validate_ask_body(body)

    model = _resolve_llm(state.registry, fields["model"])

    # Prioridade efetiva: a do aparelho, rebaixada se o cliente pediu (o chat do
    # navegador pede ``low``). Nunca promovida -- ver clamp_priority.
    priority = clamp_priority(str(device.get("priority", DEFAULT_PRIORITY)),
                              fields["priority"])
    model_name = str(model.get("name") or "")

    # A reserva vale do inicio do trabalho ate' a resposta do modelo, e inclui o
    # STT: um pedido de voz que chegue enquanto o chat espera o modelo tambem
    # precisa encontrar o caminho livre.
    if not state.begin_request(model_name, priority):
        raise _Busy(BUSY_RETRY_AFTER_S,
                    detail=("o assistente esta' atendendo um pedido de voz agora. "
                            f"Tente de novo em {BUSY_RETRY_AFTER_S} segundos."))

    try:
        input_text = fields["input_text"]
        if fields["input_mode"] == "audio":
            stt_model = _first_with_role(state.registry, "stt")
            if stt_model is None:
                raise ValueError("input_mode=audio requer modelo STT")
            input_text = _call_stt(stt_model, fields["input_audio_b64"])
            if not input_text.strip():
                raise RuntimeError("STT nao produziu texto")

        if fields["new_window"]:
            _close_device_window(state, device, "goodbye")

        window = _acquire_window(state, device, model, fields["window_ttl_s"])

        request_id = uuid.uuid4().hex
        _enqueue(state, model, device, {
            "request_id": request_id,
            "device_id": device.get("device_id"),
            "window_id": window.window_id,
            "priority": priority,
        })

        web_context = _external_context(state, input_text)

        messages = _build_messages(state, device, input_text,
                                   fields["include_memory"], window, model,
                                   web_context)
        response_text = _call_llm(
            model, messages,
            max_tokens_cap=(LOW_PRIORITY_MAX_TOKENS if priority == "low" else None))
    finally:
        state.end_request(model_name, priority)

    turn_num = len(window.turns) + 1
    state.memory.append_raw_turn(str(device["device_id"]), {
        "window_id": window.window_id,
        "turn_num": turn_num,
        "text_in": input_text,
        "text_out": response_text,
        "model": model.get("name"),
    })
    window.add_turn(input_text, response_text)

    audio_b64 = None
    if fields["response_mode"] == "audio":
        audio_b64 = _synthesize(state, response_text)

    return {
        "ok": True,
        "window_id": window.window_id,
        "turn_num": turn_num,
        "response_text": response_text,
        "response_audio_b64": audio_b64,
        "latency_ms": int((time.monotonic() - started) * 1000),
        "model": model.get("name"),
    }


# --------------------------- HTTP plumbing --------------------------------


def _handle_forget_impl(state: "HubState", body: dict) -> dict:
    """Valida e executa ``/v1/forget``; ``ValueError`` quando o corpo e' invalido.

    Separado do handler HTTP para o socket TCP reusar a mesma regra -- duas
    validacoes diferentes para o mesmo verbo acabariam divergindo.
    """
    date_from, date_to = body.get("date_from"), body.get("date_to")
    target = body.get("device_id")
    if not isinstance(date_from, str) or not isinstance(date_to, str):
        raise ValueError("date_from e date_to sao obrigatorios (YYYY-MM-DD)")
    if target is not None and not isinstance(target, str):
        raise ValueError("device_id deve ser string")
    counts = state.memory.forget(date_from, date_to, target or None)
    return {"ok": True, "counts": counts}


def _handle_resume_impl(state: "HubState", device: dict, body: dict) -> dict:
    """Reabre uma conversa antiga a partir do raw; ``ValueError`` se invalido.

    A conversa e' do aparelho da chave: ``window_id`` de outro aparelho nao e'
    encontrado (a busca e' no arquivo daquele device), o que impede uma chave
    de ler a conversa de outro comodo.
    """
    window_id = body.get("window_id")
    if not isinstance(window_id, str) or not window_id.strip():
        raise ValueError("window_id obrigatorio")
    window_id = window_id.strip()
    device_id = str(device["device_id"])

    current = state.windows.get(window_id)
    if current is not None and current.state == "ABERTA" \
            and current.device_id == device_id:
        return {"ok": True, "window_id": window_id, "resumed": True,
                "already_open": True, "turns": len(current.turns)}

    try:
        turns = rawlog.window_turns(state.memoria_dir, device_id, window_id)
    except rawlog.RawLogError as exc:
        raise ValueError(str(exc)) from None
    if not turns:
        raise ValueError(f"conversa {window_id!r} nao encontrada no historico")

    # NAO usa _resolve_llm: retomar uma conversa antiga tem que funcionar com o
    # llama-server fora do ar -- e' justamente quando alguem quer reler o que ja'
    # foi dito. Sem modelo sauda'vel o budget fica 0, o que apenas desliga o
    # resumo antecipado da janela.
    model = _first_with_role(state.registry, "llm") or {}
    budget = state.budget_tokens(model) if model else 0
    window = state.windows.reopen(device_id, "__anon__", window_id, budget, turns)
    return {"ok": True, "window_id": window.window_id, "resumed": True,
            "already_open": False, "turns": len(window.turns)}


class HubRequestHandler(http.server.BaseHTTPRequestHandler):
    """Handler HTTP do Hub; ``hub_state`` e injetado por :func:`serve`."""

    hub_state: HubState
    server_version = "JamesHub/1.0"
    sys_version = ""

    def log_message(self, fmt: str, *args: Any) -> None:
        """Desvia o log padrao (stderr) para o logger do modulo."""
        logger.debug("%s", fmt % args)

    def _send_json(self, code: int, data: dict) -> None:
        """Envia ``data`` como JSON UTF-8."""
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_error(self, code: int, error: str, detail: str = "") -> None:
        """Envia o JSON de erro uniforme."""
        self._send_json(code, {"ok": False, "error": error, "detail": detail})

    def _send_429(self, retry_after_s: int, detail: str | None = None,
                  error: str = "fila cheia") -> None:
        """Envia 429 com ``Retry-After``.

        ``detail`` permite distinguir "fila cheia" de "ocupado com pedido mais
        importante": o cliente mostra o texto ao usuario e as duas situacoes
        pedem acoes diferentes.
        """
        retry = max(int(retry_after_s), 1)
        body = json.dumps({"ok": False, "error": error,
                           "detail": detail or "estou com muitos pedidos agora",
                           "retry_after_s": retry}, ensure_ascii=False).encode("utf-8")
        self.send_response(429)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Retry-After", str(retry))
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_wav(self, code: int, path: str) -> int:
        """Envia o WAV de ``path`` e devolve o status; 404 se nao existe."""
        try:
            with open(path, "rb") as handle:
                payload = handle.read()
        except OSError as exc:
            logger.debug("wav indisponivel em %s: %s", path, exc)
            self._send_error(404, "arquivo nao encontrado", str(exc))
            return 404

        self.send_response(code)
        self.send_header("Content-Type", "audio/wav")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)
        return code

    def _send_no_content(self) -> None:
        """Envia 204 sem corpo."""
        self.send_response(204)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _read_json_body(self) -> tuple[dict | None, int]:
        """Le o corpo JSON (limite 10 MB).

        Devolve ``(body, 0)`` em sucesso e ``(None, status)`` em erro, ja tendo
        respondido. O status volta para o caller logar o que de fato foi enviado.
        """
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length < 0:
            self._send_error(400, "Content-Length invalido")
            return None, 400
        if length > MAX_BODY_BYTES:
            # Nao drenar o corpo: 10 MB nao devem ser lidos so para descartar.
            self.close_connection = True
            self._send_error(413, "corpo grande demais",
                             f"limite de {MAX_BODY_BYTES // (1024 * 1024)} MB")
            return None, 413

        try:
            raw = self.rfile.read(length) if length else b""
            parsed = json.loads(raw.decode("utf-8") or "{}")
        except OSError as exc:
            self._send_error(400, "falha ao ler o corpo", str(exc))
            return None, 400
        except (json.JSONDecodeError, UnicodeDecodeError):
            self._send_error(400, "corpo JSON invalido")
            return None, 400

        if not isinstance(parsed, dict):
            self._send_error(400, "corpo JSON deve ser um objeto")
            return None, 400
        return parsed, 0

    def _authenticate(self) -> tuple[dict | None, int]:
        """Autentica o pedido; devolve ``(device, 0)`` ou ``(None, status)``."""
        try:
            return authenticate(dict(self.headers.items()), self.hub_state.devices), 0
        except AuthError as exc:
            self._send_error(exc.code, exc.message)
            return None, exc.code

    # -- roteamento ----------------------------------------------------

    def do_GET(self) -> None:
        """Rotas de leitura: health, version, models, greeting e chime."""
        started = time.monotonic()
        parsed = urllib.parse.urlsplit(self.path)
        route = parsed.path.rstrip("/") or "/"
        state = self.hub_state
        status = 200

        try:
            if route in ("/", "/v1"):
                # Sem isso, abrir http://<maquina>:8080/ dava 404 e parecia que
                # o Hub estava fora do ar. O indice prova que ele responde e diz
                # o que existe.
                self._send_json(200, api_index())
            elif route == "/v1/health":
                self._send_json(200, self._health_payload(state))
            elif route == "/v1/version":
                self._send_json(200, {"version": __version__, "git_commit": GIT_COMMIT})
            elif route == "/v1/models":
                self._send_json(200, {"models": self._models_payload(state)})
            elif route == "/v1/greeting":
                status = self._serve_greeting(state, parsed.query)
            elif route == "/v1/chime":
                status = self._serve_chime(state)
            else:
                status = 404
                self._send_error(404, "rota inexistente", route)
        except Exception:
            logger.exception("erro nao tratado em GET %s", route)
            status = 500
            self._send_error(500, "erro interno")
        finally:
            logger.info("GET %s status=%d %.0f ms", route, status,
                        (time.monotonic() - started) * 1000)

    def do_POST(self) -> None:
        """Rotas de escrita: /v1/ask e /v1/forget."""
        started = time.monotonic()
        route = urllib.parse.urlsplit(self.path).path.rstrip("/") or "/"
        state = self.hub_state
        status = 200
        device_label = "-"

        try:
            if route == "/v1/ask":
                status, device_label = self._post_ask(state)
            elif route == "/v1/forget":
                status, device_label = self._post_forget(state)
            elif route == "/v1/windows/resume":
                status, device_label = self._post_resume(state)
            else:
                status = 404
                self._send_error(404, "rota inexistente", route)
        except Exception:
            logger.exception("erro nao tratado em POST %s", route)
            status = 500
            self._send_error(500, "erro interno")
        finally:
            logger.info("POST %s device=%s status=%d %.0f ms", route, device_label,
                        status, (time.monotonic() - started) * 1000)

    # -- endpoints -----------------------------------------------------

    @staticmethod
    def _health_payload(state: HubState) -> dict:
        """Status agregado do Hub e de cada modelo."""
        models: dict[str, dict] = {}
        for model in state.registry.all():
            name = str(model.get("name"))
            queue = state.queues.get(name)
            models[name] = {
                "available": _check_health(model),
                "queue_size": queue.size() if queue is not None else 0,
            }
        # "internet" fica visivel de proposito: quem administra a casa precisa
        # saber, sem abrir arquivo, se a maquina esta' mandando consultas para
        # fora. `enabled: false` e' o padrao do projeto.
        web = getattr(state, "web", None)
        return {"ok": True, "version": __version__, "uptime_s": state.uptime_s,
                "models": models,
                "internet": {"enabled": bool(web is not None and web.enabled)}}

    @staticmethod
    def _models_payload(state: HubState) -> list[dict]:
        """Lista do registry com disponibilidade."""
        return [{
            "name": model.get("name"),
            "role": model.get("role"),
            "gpu": model.get("gpu"),
            "port": model.get("port"),
            "available": _check_health(model),
        } for model in state.registry.all()]

    def _serve_greeting(self, state: HubState, query: str) -> int:
        """Responde com o WAV de saudacao do device (204 quando nao ha)."""
        params = urllib.parse.parse_qs(query)
        device_id = (params.get("device_id") or [""])[0].strip()
        if not device_id:
            self._send_error(400, "device_id obrigatorio")
            return 400
        if state.greetings is None:
            self._send_no_content()
            return 204

        device = state.devices.get(device_id) or {}
        path = state.greetings.pick(device_id,
                                    playful_enabled=bool(device.get("playful_enabled")))
        if path is None:
            self._send_no_content()
            return 204
        return self._send_wav(200, path)

    def _serve_chime(self, state: HubState) -> int:
        """Responde com o WAV do chime (204 quando nao ha)."""
        path = state.greetings.get_chime() if state.greetings is not None else None
        if path is None:
            self._send_no_content()
            return 204
        self._send_wav(200, path)
        return 200

    def _prepare_post(self, state: HubState) -> tuple[int, dict | None, dict | None, str]:
        """Le o corpo e autentica.

        Devolve ``(status, body, device, label)``. ``status`` 0 significa que o
        pedido seguiu; qualquer outro valor e' o codigo ja respondido ao cliente.
        """
        body, error = self._read_json_body()
        if error:
            return error, None, None, "-"
        device, error = self._authenticate()
        if error:
            return error, None, None, "-"
        return 0, body, device, str(device.get("device_id", "-"))

    def _post_ask(self, state: HubState) -> tuple[int, str]:
        """Executa ``/v1/ask`` e traduz as excecoes nos codigos do contrato."""
        error, body, device, label = self._prepare_post(state)
        if error or body is None or device is None:
            return error or 400, label

        try:
            result = _handle_ask_impl(state, device, body)
        except ValueError as exc:
            self._send_error(400, "requisicao invalida", str(exc))
            return 400, label
        except _Busy as exc:
            # Prioridade baixa cedendo lugar: o corpo diz isso em palavras, para
            # a interface poder explicar em vez de mostrar "fila cheia".
            self._send_429(exc.retry_after_s, detail=exc.detail,
                           error="assistente ocupado")
            return 429, label
        except (_QueueFull, _TooManyWindows) as exc:
            self._send_429(exc.retry_after_s)
            return 429, label
        except _Conflict as exc:
            self._send_error(409, "conflito de janela", str(exc))
            return 409, label
        except RuntimeError as exc:
            self._send_error(503, "servico indisponivel", str(exc))
            return 503, label
        except Exception:
            logger.exception("falha inesperada em /v1/ask")
            self._send_error(500, "erro interno")
            return 500, label

        self._send_json(200, result)
        return 200, label

    def _post_resume(self, state: HubState) -> tuple[int, str]:
        """Executa ``/v1/windows/resume`` (retomar conversa anterior)."""
        error, body, device, label = self._prepare_post(state)
        if error or body is None or device is None:
            return error or 400, label

        try:
            result = _handle_resume_impl(state, device, body)
        except ValueError as exc:
            self._send_error(400, "requisicao invalida", str(exc))
            return 400, label
        except Exception:
            logger.exception("falha inesperada em /v1/windows/resume")
            self._send_error(500, "erro interno")
            return 500, label

        self._send_json(200, result)
        return 200, label

    def _post_forget(self, state: HubState) -> tuple[int, str]:
        """Executa ``/v1/forget`` e devolve as contagens removidas."""
        error, body, _device, label = self._prepare_post(state)
        if error or body is None:
            return error or 400, label

        try:
            result = _handle_forget_impl(state, body)
        except ValueError as exc:
            self._send_error(400, "requisicao invalida", str(exc))
            return 400, label
        except Exception:
            logger.exception("falha inesperada em /v1/forget")
            self._send_error(500, "erro interno")
            return 500, label

        self._send_json(200, result)
        return 200, label


# ------------------------------- servidor ---------------------------------


def serve(state: HubState, host: str = "127.0.0.1", port: int = 8080,
          socket_port: int = SOCKET_PORT, socket_host: str = "0.0.0.0") -> None:
    """Sobe o Hub e bloqueia ate SIGTERM/SIGINT.

    Cada pedido roda em sua thread; o shutdown roda em outra porque
    ``shutdown()`` nao pode ser chamado de dentro do ``serve_forever()``.

    O socket TCP (linha JSON) sobe na mesma chamada, em thread propria. Ele
    existe para os satelites sem pilha HTTP e usa a mesma autenticacao. Falha ao
    abrir a porta dele nao impede o HTTP: um recurso opcional nao derruba o
    principal.
    """
    HubRequestHandler.hub_state = state
    server = http.server.ThreadingHTTPServer((host, port), HubRequestHandler)
    server.daemon_threads = True

    stop = threading.Event()
    if socket_port > 0:
        from hub import tcpsocket
        threading.Thread(
            target=tcpsocket.serve,
            args=(state, socket_host, socket_port, stop),
            name="hub-socket", daemon=True).start()

    def _shutdown(signum: int, _frame: object) -> None:
        logger.info("sinal %d recebido; encerrando o Hub", signum)
        threading.Thread(target=server.shutdown, daemon=True).start()

    try:
        signal.signal(signal.SIGTERM, _shutdown)
        signal.signal(signal.SIGINT, _shutdown)
    except ValueError:
        # Fora da thread principal (testes, embed) nao ha handlers de sinal;
        # o shutdown passa a depender de KeyboardInterrupt ou do processo pai.
        logger.debug("handlers de sinal indisponiveis fora da thread principal")

    logger.info("Hub ouvindo em http://%s:%d", host, port)
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        logger.info("interrompido pelo teclado")
    finally:
        stop.set()
        server.server_close()
        try:
            state.memory.close()
        except Exception:
            logger.debug("falha ao fechar a memoria", exc_info=True)
        logger.info("Hub encerrado")
