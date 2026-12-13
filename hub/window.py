"""Janelas de conversa e sua maquina de estados (GDS secao 8).

Uma janela nasce com o wake word, acumula turnos e morre ao fechar (silencio,
despedida, timeout ou erro), passando por ``ENCERRANDO``/``SUMARIZANDO``
enquanto o resumo e gerado. ``Window`` guarda o estado e o orcamento de
contexto; ``WindowManager`` garante uma janela por ``(device_id, user_id)`` e
impoe o limite global de janelas simultaneas.

O alvo de tokens e apenas um gatilho para o resumo: o budget real de contexto e
calculado no boot por ``hub/budget.py`` e nao e recalculado aqui.
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field
from datetime import datetime

logger = logging.getLogger(__name__)

_END_REASONS = ("silence", "goodbye", "timeout", "error")

#: Fracao do budget que dispara o resumo antecipado.
_SUMMARIZE_THRESHOLD = 0.85

#: TTL padrao de silencio, em segundos (GDS secao 8).
_DEFAULT_WINDOW_TTL_S = 60.0

#: Transicoes aceitas pela maquina de estados.
#:
#: A lista canonica e FECHADA->ABERTA, ABERTA->ENCERRANDO,
#: ENCERRANDO->SUMARIZANDO e SUMARIZANDO->FECHADA. Duas arestas extras existem
#: porque o proprio contrato as exige: ABERTA->SUMARIZANDO (``add_turn`` ao
#: atingir 85% do budget, igual ao diagrama do GDS) e SUMARIZANDO->ENCERRANDO
#: (fechar uma janela que ja entrou em resumo por contexto cheio).
_ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    "FECHADA": frozenset({"ABERTA"}),
    "ABERTA": frozenset({"ENCERRANDO", "SUMARIZANDO"}),
    "ENCERRANDO": frozenset({"SUMARIZANDO"}),
    "SUMARIZANDO": frozenset({"FECHADA", "ENCERRANDO"}),
}


def _utcnow() -> datetime:
    """Agora em UTC (naive). Isolado para permitir substituicao em testes."""
    return datetime.utcnow()


def _isoformat(moment: datetime | None) -> str | None:
    """Formata um ``datetime`` como ``2006-01-02T15:04:05Z``."""
    if moment is None:
        return None
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


class WindowState:
    """Estados possiveis de uma janela de conversa."""

    FECHADA = "FECHADA"
    ABERTA = "ABERTA"
    ENCERRANDO = "ENCERRANDO"
    SUMARIZANDO = "SUMARIZANDO"


@dataclass
class Window:
    """Uma janela de conversa de um device.

    O estado segue ``WindowState``. Os turnos sao dicts ``text_in``/``text_out``/
    ``ts``. ``estimated_tokens`` e uma aproximacao grosseira usada apenas como
    gatilho de ``SUMARIZANDO``; o budget real vem do calculo de boot.
    """

    window_id: str
    device_id: str
    user_id: str
    context_budget_tokens: int
    state: str = WindowState.FECHADA
    turns: list[dict] = field(default_factory=list)
    started_ts: datetime | None = None
    last_activity_ts: datetime | None = None
    ended_ts: datetime | None = None
    estimated_tokens: int = 0
    window_ttl_s: float = _DEFAULT_WINDOW_TTL_S
    _end_reason: str | None = field(default=None, repr=False)

    def open(self) -> None:
        """Marca a janela como ``ABERTA`` e registra o inicio em UTC."""
        self.transition_to(WindowState.ABERTA)
        self.started_ts = _utcnow()
        self.last_activity_ts = self.started_ts
        logger.debug("janela %s aberta (device=%s)", self.window_id, self.device_id)

    def add_turn(self, text_in: str, text_out: str) -> None:
        """Registra um turno e atualiza o estimador de tokens.

        O estimador e ``len(texto) // 4``: aproximacao deliberadamente grosseira,
        so para decidir quando resumir. Ao cruzar 85% do ``context_budget_tokens``
        a janela vai para ``SUMARIZANDO`` e quem chamou deve disparar o resumo.

        Turnos so entram em janela ``ABERTA``; fora disso o pedido e descartado
        com ``WARNING`` em vez de corromper o estado.
        """
        if self.state != WindowState.ABERTA:
            logger.warning(
                "turno descartado: janela %s esta em %s (esperado ABERTA)",
                self.window_id,
                self.state,
            )
            return

        now = _utcnow()
        self.turns.append({"text_in": text_in, "text_out": text_out, "ts": now})

        # Aproximacao (len // 4). O budget real e calculado no boot; aqui o
        # numero serve apenas como gatilho para SUMARIZANDO.
        self.estimated_tokens += len(text_in + text_out) // 4
        self.last_activity_ts = now

        if self.context_budget_tokens > 0 and (
            self.estimated_tokens >= _SUMMARIZE_THRESHOLD * self.context_budget_tokens
        ):
            logger.info(
                "janela %s atingiu %d/%d tokens; passando a SUMARIZANDO",
                self.window_id,
                self.estimated_tokens,
                self.context_budget_tokens,
            )
            self.transition_to(WindowState.SUMARIZANDO)

    def should_close(self, silence_s: float) -> bool:
        """``True`` se o silencio passou do TTL e a janela ainda esta ``ABERTA``."""
        return self.state == WindowState.ABERTA and silence_s >= self.window_ttl_s

    def transition_to(self, new_state: str) -> None:
        """Aplica uma transicao valida da maquina de estados.

        Levanta ``ValueError`` para estado desconhecido ou transicao proibida,
        incluindo a reabertura de uma janela ja fechada.
        """
        if new_state not in _ALLOWED_TRANSITIONS:
            raise ValueError(f"estado desconhecido: {new_state!r}")

        allowed = _ALLOWED_TRANSITIONS.get(self.state, frozenset())
        if new_state not in allowed:
            raise ValueError(
                f"transicao invalida em {self.window_id}: {self.state} -> {new_state}"
            )

        logger.debug("janela %s: %s -> %s", self.window_id, self.state, new_state)
        self.state = new_state

    def to_summary_dict(self) -> dict:
        """Retorna o resumo serializavel da janela, pronto para o JSON em disco."""
        return {
            "window_id": self.window_id,
            "device_id": self.device_id,
            "user_id": self.user_id,
            "started_ts": _isoformat(self.started_ts),
            "ended_ts": _isoformat(self.ended_ts),
            "turn_count": len(self.turns),
            "estimated_tokens": self.estimated_tokens,
            "state": self.state,
            "end_reason": self._end_reason,
        }


class WindowManager:
    """Cria, rastreia e encerra janelas, respeitando o limite global.

    Protegido por um ``threading.Lock`` nas operacoes de ciclo de vida. Uma
    janela por ``(device_id, user_id)``; o par so e liberado em ``close``, e a
    janela permanece em ``_windows`` ate ``finalize`` (depois do resumo).
    """

    def __init__(self, max_windows: int = 5, window_ttl_s: float = 60.0) -> None:
        self._max_windows = max(int(max_windows), 0)
        self._window_ttl_s = float(window_ttl_s)
        self._windows: dict[str, Window] = {}
        self._by_device_user: dict[tuple[str, str], str] = {}
        self._id_second = ""
        self._issued_ids: set[str] = set()
        self._lock = threading.Lock()

    def _unique_id(self, device_id: str, user_id: str) -> str:
        """Gera ``w_<UTC>_<device>_<user>`` livre no segundo corrente.

        O formato pedido tem resolucao de segundo. Fechar e reabrir a mesma
        janela dentro do mesmo segundo -- ou dois devices com o mesmo nome --
        geraria ids iguais, sobrescrevendo a janela antiga e o arquivo de resumo
        em ``/memoria/windows``. Nesse caso acrescenta ``_2``, ``_3``...
        O conjunto de ids usados e reiniciado quando o segundo muda, o que
        limita a memoria e continua garantindo unicidade (fora do segundo, o
        proprio timestamp ja distingue).
        """
        second = f"{_utcnow():%Y%m%d%H%M%S}"
        if second != self._id_second:
            self._id_second = second
            self._issued_ids = set()

        base = f"w_{second}_{device_id}_{user_id}"
        candidate = base
        suffix = 2
        while candidate in self._windows or candidate in self._issued_ids:
            candidate = f"{base}_{suffix}"
            suffix += 1

        self._issued_ids.add(candidate)
        return candidate

    def get_or_create(
        self,
        device_id: str,
        user_id: str,
        context_budget_tokens: int,
    ) -> Window | None:
        """Retorna a janela aberta do device ou cria uma nova.

        Devolve ``None`` quando o limite de ``max_windows`` foi atingido; nesse
        caso o chamador responde 429 (GDS secao 5).
        """
        key = (device_id, user_id)

        with self._lock:
            current_id = self._by_device_user.get(key)
            if current_id is not None:
                current = self._windows.get(current_id)
                if current is not None and current.state == WindowState.ABERTA:
                    logger.debug(
                        "reaproveitando janela %s (device=%s)",
                        current.window_id,
                        device_id,
                    )
                    return current
                self._by_device_user.pop(key, None)

            # Antes de recusar, tenta liberar espaco. Sem isto as janelas
            # encerradas ficam no registro para sempre (nada chama `finalize`
            # nesta versao) e, depois de `max_windows` conversas, TODO pedido
            # passa a receber 429 -- inclusive de aparelho que nunca falou.
            if len(self._windows) >= self._max_windows:
                freed = self._prune_locked()
                if freed:
                    logger.info("limite de %d janelas: %d liberada(s) antes de "
                                "recusar device=%s", self._max_windows, freed, device_id)
            if len(self._windows) >= self._max_windows:
                logger.info(
                    "limite de %d janelas atingido; recusando device=%s",
                    self._max_windows,
                    device_id,
                )
                return None

            window_id = self._unique_id(device_id, user_id)
            window = Window(window_id, device_id, user_id, context_budget_tokens)
            window.window_ttl_s = self._window_ttl_s
            window.open()

            self._windows[window_id] = window
            self._by_device_user[key] = window_id
            logger.info(
                "janela %s criada (device=%s, budget=%d)",
                window_id,
                device_id,
                context_budget_tokens,
            )
            return window

    def _prune_locked(self) -> int:
        """Remove janelas terminadas e encerra as ociosas. Exige o lock tomado.

        Devolve quantas sairam do registro. Uma janela encerrada nao tem
        trabalho pendente nesta versao -- o raw em ``/memoria`` ja' guarda os
        turnos, e nada consome ``to_summary_dict`` -- entao descarta-la nao
        perde dado.
        """
        now = _utcnow()
        removed = 0
        for window_id, window in list(self._windows.items()):
            finished = window.state in (WindowState.ENCERRANDO, WindowState.FECHADA)
            idle = False
            if not finished and window.state == WindowState.ABERTA \
                    and window.last_activity_ts is not None:
                silence = (now - window.last_activity_ts).total_seconds()
                idle = window.should_close(silence)

            if finished:
                if window.state == WindowState.ENCERRANDO:
                    window.transition_to(WindowState.SUMARIZANDO)
                    window.transition_to(WindowState.FECHADA)
            elif idle:
                window._end_reason = window._end_reason or "silence"
                window.ended_ts = now
                window.transition_to(WindowState.ENCERRANDO)
                window.transition_to(WindowState.SUMARIZANDO)
                window.transition_to(WindowState.FECHADA)
                logger.debug("janela %s encerrada por ociosidade (%.0f s)",
                             window_id, window.window_ttl_s)
            else:
                continue

            self._windows.pop(window_id, None)
            key = (window.device_id, window.user_id)
            if self._by_device_user.get(key) == window_id:
                self._by_device_user.pop(key, None)
            removed += 1
        return removed

    def prune(self) -> int:
        """Versao publica de :meth:`_prune_locked` (para manutencao e testes)."""
        with self._lock:
            return self._prune_locked()

    def get(self, window_id: str) -> Window | None:
        """Retorna a janela de id ``window_id`` ou ``None``."""
        return self._windows.get(window_id)

    def reopen(
        self,
        device_id: str,
        user_id: str,
        window_id: str,
        context_budget_tokens: int,
        turns: list[dict],
    ) -> Window:
        """Reinstala uma janela antiga, com o mesmo id, a partir do raw.

        E' o que faz "continuar aquela conversa" no navegador funcionar: o raw
        em ``/memoria`` e' a fonte da verdade (o projeto ja' trata o SQLite como
        indice derivado), entao uma janela encerrada pode ser reconstruida em
        memoria com o mesmo ``window_id``.

        Devolve a janela ja' aberta. Se ela ainda estiver viva, devolve a que
        existe -- reidratar por cima duplicaria os turnos.
        """
        with self._lock:
            existing = self._windows.get(window_id)
            if existing is not None and existing.state == WindowState.ABERTA:
                return existing

            key = (device_id, user_id)
            # A janela corrente do aparelho sai do registro: o par
            # ``(device, user)`` aponta para uma so', e deixar a antiga
            # ocupando vaga em ``_max_windows`` faria a retomada consumir
            # duas vagas.
            current_id = self._by_device_user.get(key)
            if current_id is not None and current_id != window_id:
                previous = self._windows.pop(current_id, None)
                if previous is not None and previous.state == WindowState.ABERTA:
                    # A maquina de estados nao tem atalho ABERTA -> FECHADA;
                    # o caminho e' ABERTA -> ENCERRANDO -> SUMARIZANDO ->
                    # FECHADA (o mesmo que `finalize` percorre). Ir direto
                    # levantaria ValueError e a retomada falharia sempre que
                    # houvesse conversa aberta -- que e' o caso normal de quem
                    # clica numa conversa antiga na barra lateral.
                    #
                    # Nao chama `finalize`: ele pega `self._lock` e ja' estamos
                    # com o lock na mao (o Lock nao e' reentrante).
                    previous._end_reason = "goodbye"
                    previous.ended_ts = _utcnow()
                    previous.transition_to(WindowState.ENCERRANDO)
                    previous.transition_to(WindowState.SUMARIZANDO)
                    previous.transition_to(WindowState.FECHADA)
                    logger.info("janela %s fechada para retomar %s",
                                current_id, window_id)

            window = Window(window_id, device_id, user_id, context_budget_tokens)
            window.window_ttl_s = self._window_ttl_s
            window.open()
            for turn in turns:
                window.add_turn(str(turn.get("text_in") or ""),
                                str(turn.get("text_out") or ""))

            self._windows[window_id] = window
            self._by_device_user[key] = window_id
            logger.info("janela %s retomada (device=%s, turnos=%d)",
                        window_id, device_id, len(window.turns))
            return window

    def close(self, window_id: str, reason: str) -> None:
        """Encerra a janela com ``reason`` e libera o par ``(device, user)``.

        A janela continua em ``_windows`` ate ``finalize``, porque o resumo
        ainda vai consumir GPU. Fechar duas vezes e no-op.
        """
        if reason not in _END_REASONS:
            raise ValueError(f"end_reason invalido: {reason!r}")

        with self._lock:
            window = self._windows.get(window_id)
            if window is None:
                logger.warning("close ignorado: janela %s nao existe", window_id)
                return

            if window.state in (WindowState.FECHADA, WindowState.ENCERRANDO):
                logger.debug("close ignorado: janela %s ja esta em %s", window_id, window.state)
                return

            window._end_reason = reason
            window.ended_ts = _utcnow()
            window.transition_to(WindowState.ENCERRANDO)

            key = (window.device_id, window.user_id)
            if self._by_device_user.get(key) == window_id:
                self._by_device_user.pop(key, None)

            logger.info(
                "janela %s encerrando (motivo=%s, turnos=%d)",
                window_id,
                reason,
                len(window.turns),
            )

    def finalize(self, window_id: str) -> None:
        """Fecha a janela apos o resumo e a remove do registro.

        Aceita janelas em ``ENCERRANDO`` (passando por ``SUMARIZANDO``) e em
        ``SUMARIZANDO`` (direto para ``FECHADA``).
        """
        with self._lock:
            window = self._windows.get(window_id)
            if window is None:
                logger.warning("finalize ignorado: janela %s nao existe", window_id)
                return

            if window.state == WindowState.ABERTA:
                logger.warning(
                    "finalize em janela %s ainda ABERTA; encerrando como 'error'",
                    window_id,
                )
                if window._end_reason is None:
                    window._end_reason = "error"
                window.transition_to(WindowState.ENCERRANDO)

            if window.state == WindowState.ENCERRANDO:
                window.transition_to(WindowState.SUMARIZANDO)

            if window.state != WindowState.FECHADA:
                window.transition_to(WindowState.FECHADA)

            if window.ended_ts is None:
                window.ended_ts = _utcnow()

            self._windows.pop(window_id, None)

            key = (window.device_id, window.user_id)
            if self._by_device_user.get(key) == window_id:
                self._by_device_user.pop(key, None)

            logger.info("janela %s finalizada", window_id)

    def count(self) -> int:
        """Quantidade de janelas registradas (inclui as em ENCERRANDO/SUMARIZANDO)."""
        with self._lock:
            return len(self._windows)

    def expire_idle(self, silence_s: float) -> list[str]:
        """Lista as janelas abertas que passaram do TTL de silencio.

        Nao fecha nada: o chamador decide e invoca ``close`` com ``"silence"``.
        """
        expired: list[str] = []

        with self._lock:
            for window_id, window in self._windows.items():
                if window.should_close(silence_s):
                    expired.append(window_id)

        if expired:
            logger.info("%d janela(s) ociosa(s): %s", len(expired), ", ".join(expired))
        return expired
