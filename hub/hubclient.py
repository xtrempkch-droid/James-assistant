"""Cliente minimo do Hub para o painel.

Existe porque ``admin.service`` roda em **processo separado** de
``hub.service``: o Hub atende devices e nunca escreve ``/config``; o painel
escreve ``/config`` e por isso nao carrega o Hub em memoria. Quando o painel
precisa de uma resposta do assistente (a pagina de conversa), ele fala com o
Hub por HTTP local, como qualquer outro cliente -- com ``X-API-Key``.

Somente ``urllib`` da biblioteca padrao: nada de ``requests``, que traria uma
dependencia nova para fazer o que 40 linhas ja' fazem.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request

# O Hub escuta em 127.0.0.1:8080 por padrao (``hub.api``). Loopback de
# proposito: o painel esta' na mesma maquina.
DEFAULT_HUB_URL = "http://127.0.0.1:8080"

# Uma inferencia em CPU pode levar dezenas de segundos com modelo grande. Curto
# demais viraria "o assistente nao responde" com o assistente respondendo.
DEFAULT_TIMEOUT_S = 120.0


class HubError(RuntimeError):
    """Falha ao falar com o Hub.

    ``status`` e' o HTTP recebido (``0`` quando nem houve resposta) e ``detail``
    e' a mensagem que o Hub devolveu, quando houver. Separar os dois permite a
    interface dizer *o que* fazer: 503 e' modelo ausente, 0 e' Hub fora do ar.
    """

    def __init__(self, message: str, *, status: int = 0,
                 detail: str = "", retry_after_s: int | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.detail = detail or message
        # Tempo sugerido pelo Hub quando ele recusa por ocupacao. A interface
        # mostra esse numero em vez de inventar um.
        self.retry_after_s = retry_after_s


def _request(url: str, *, api_key: str, payload: dict | None,
             timeout: float) -> dict:
    """Executa ``POST`` (ou ``GET`` sem payload) e devolve o JSON da resposta."""
    data = None
    headers = {"Accept": "application/json"}
    if api_key:
        headers["X-API-Key"] = api_key
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=headers,
                                     method="POST" if data else "GET")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read()
    except urllib.error.HTTPError as exc:
        raw = b""
        try:
            raw = exc.read()
        except OSError:
            pass
        detail = _extract_detail(raw) or f"HTTP {exc.code}"
        raise HubError(f"o Hub respondeu {exc.code}", status=exc.code,
                       detail=detail,
                       retry_after_s=_extract_retry_after(raw)) from None
    except urllib.error.URLError as exc:
        raise HubError(f"nao consegui falar com o Hub em {url} ({exc.reason})",
                       status=0) from None
    except TimeoutError:
        raise HubError("o Hub nao respondeu dentro do tempo limite",
                       status=0) from None
    except OSError as exc:
        raise HubError(f"falha de rede ao falar com o Hub ({exc})", status=0) from None
    try:
        return json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise HubError("o Hub respondeu algo que nao e' JSON", status=0) from None


def _extract_detail(body: bytes) -> str:
    """Mensagem de erro que o Hub mandou, ou string vazia."""
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return ""
    if not isinstance(payload, dict):
        return ""
    detail = payload.get("detail") or payload.get("error") or ""
    return detail if isinstance(detail, str) else ""


def _extract_retry_after(body: bytes) -> int | None:
    """``retry_after_s`` que o Hub mandou no corpo do erro, se houver."""
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    value = payload.get("retry_after_s")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return max(int(value), 1)


def ask(base_url: str, api_key: str, *, message: str,
        new_window: bool = False, priority: str | None = None,
        timeout: float = DEFAULT_TIMEOUT_S) -> dict:
    """Pede uma resposta ao assistente.

    O **aparelho vem da chave**, nao do corpo: o Hub resolve ``device_id`` a
    partir da ``X-API-Key`` e ignora qualquer ``device_id`` enviado no JSON.
    E' por isso que trocar de aparelho na pagina significa trocar de chave, e
    nao acrescentar um campo.
    """
    payload = {
        "input_mode": "text",
        "input_text": message,
        # So' texto: o painel nao toca audio, e pedir WAV gastaria a CPU do
        # Kokoro (2 nucleos dedicados) para gerar algo que ninguem ouve.
        "response_mode": "text",
        "new_window": bool(new_window),
    }
    # ``priority`` so' REBAIXA (ver hub.routing.clamp_priority). O chat manda
    # "low" para ceder lugar a voz; omitido, vale a prioridade do aparelho.
    if priority:
        payload["priority"] = priority
    return _request(f"{base_url.rstrip('/')}/v1/ask", api_key=api_key,
                    payload=payload, timeout=timeout)


def resume(base_url: str, api_key: str, *, window_id: str,
           timeout: float = 30.0) -> dict:
    """Pede ao Hub que reabra uma conversa anterior (``window_id``).

    O Hub reconstroi a janela a partir do raw em ``/memoria``. Retomar e' o que
    permite "continuar de onde parei" na pagina de conversa: sem isso, a janela
    antiga ja' teria expirado e o modelo nao lembraria do contexto.
    """
    return _request(f"{base_url.rstrip('/')}/v1/windows/resume", api_key=api_key,
                    payload={"window_id": window_id}, timeout=timeout)


def health(base_url: str, timeout: float = 5.0) -> dict:
    """``/v1/health`` -- usado para dizer, na pagina, por que nao responde."""
    return _request(f"{base_url.rstrip('/')}/v1/health", api_key="",
                    payload=None, timeout=timeout)
