"""Socket TCP do Hub: uma requisicao JSON por linha, uma resposta por linha.

Existe porque nem todo cliente da casa tem pilha HTTP. Um ESP32 com pouca RAM,
o `nc` do terminal e qualquer script de teste conseguem abrir um socket e mandar
uma linha; montar `POST /v1/ask` com cabecalho, `Content-Length` e chunked nao.

O protocolo e' simetrico e burro de proposito:

    -> {"api_key": "...", "path": "/v1/ask", "body": {"text": "que horas sao"}}
    <- {"status": 200, "body": {"text": "...", "model": "..."}}

A autenticacao e' a mesma do HTTP (`hub.auth.authenticate`), entao a chave do
device vale nos dois transportes e o `device_id` sai do mesmo lugar. A logica
das rotas tambem e' a mesma -- o socket so' troca o transporte.
"""

from __future__ import annotations

import json
import logging
import socket
import threading

from hub import __version__
from hub.api import (GIT_COMMIT, HubRequestHandler, HubState, _handle_ask_impl,
                     _handle_forget_impl, api_index)
from hub.auth import AuthError, authenticate

logger = logging.getLogger("hub.socket")

# Linha maxima aceita. Um pedido de /v1/ask tem poucos KB; 64 KB cobre o
# dispositivo mais falador e evita que um cliente defeituoso consuma memoria.
MAX_LINE_BYTES = 64 * 1024
# Sem isso, um cliente que abre o socket e nao manda nada segura uma thread.
CLIENT_TIMEOUT_S = 30.0
BACKLOG = 16


class ProtocolError(Exception):
    """Linha ilegivel ou pedido fora do formato."""


def _parse_request(raw: bytes) -> dict:
    """Converte a linha recebida no pedido normalizado."""
    try:
        text = raw.decode("utf-8").strip()
    except UnicodeDecodeError as exc:
        raise ProtocolError(f"linha nao e' UTF-8 ({exc})") from None
    if not text:
        raise ProtocolError("linha vazia")
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ProtocolError(f"JSON invalido: {exc.msg} (coluna {exc.colno})") from None
    if not isinstance(payload, dict):
        raise ProtocolError("o pedido deve ser um objeto JSON")
    path = payload.get("path")
    if not isinstance(path, str) or not path.startswith("/"):
        raise ProtocolError('campo "path" obrigatorio, comecando com "/"')
    body = payload.get("body")
    if body is not None and not isinstance(body, dict):
        raise ProtocolError('campo "body" deve ser um objeto JSON')
    return payload


def _headers(payload: dict) -> dict[str, str]:
    """Cabecalhos equivalentes ao HTTP, para reusar `authenticate`."""
    key = payload.get("api_key")
    if key is None:
        key = payload.get("x-api-key")
    return {"X-API-Key": str(key)} if key else {}


def handle_request(state: HubState, payload: dict) -> dict:
    """Executa uma requisicao ja' parseada; devolve ``{"status", "body"}``."""
    path = str(payload["path"]).rstrip("/") or "/"
    body = payload.get("body") or {}

    # Rotas publicas: as mesmas do HTTP.
    if path in ("/", "/v1"):
        return {"status": 200, "body": api_index()}
    if path == "/v1/health":
        return {"status": 200,
                "body": HubRequestHandler._health_payload(state)}
    if path == "/v1/version":
        return {"status": 200,
                "body": {"version": __version__, "git_commit": GIT_COMMIT}}
    if path == "/v1/models":
        # Publico no HTTP tambem: o cliente precisa descobrir o que existe
        # antes de ter uma chave. Divergir entre os transportes aqui seria
        # surpresa para quem testa por um e usa pelo outro.
        return {"status": 200,
                "body": {"models": HubRequestHandler._models_payload(state)}}

    try:
        device = authenticate(_headers(payload), state.devices)
    except AuthError as exc:
        return {"status": exc.code, "body": {"ok": False, "error": exc.message}}

    if path == "/v1/ask":
        try:
            return {"status": 200, "body": _handle_ask_impl(state, device, body)}
        except ValueError as exc:
            return {"status": 400, "body": {"ok": False, "error": "requisicao invalida",
                                            "detail": str(exc)}}
        except RuntimeError as exc:
            # _Busy/_QueueFull sao 429 no HTTP: o socket tem que dizer a mesma
            # coisa, senao o mesmo pedido muda de significado conforme o
            # transporte.
            retry = getattr(exc, "retry_after_s", None)
            if retry is not None:
                detail = getattr(exc, "detail", None) or str(exc)
                return {"status": 429, "body": {"ok": False,
                                                "error": "assistente ocupado",
                                                "detail": detail,
                                                "retry_after_s": int(retry)}}
            return {"status": 503, "body": {"ok": False, "error": "servico indisponivel",
                                            "detail": str(exc)}}
        except Exception as exc:  # noqa: BLE001 - o cliente precisa de resposta
            logger.exception("falha em /v1/ask pelo socket")
            return {"status": 500, "body": {"ok": False, "error": "erro interno",
                                            "detail": str(exc)}}
    if path == "/v1/forget":
        try:
            return {"status": 200, "body": _handle_forget_impl(state, body)}
        except ValueError as exc:
            return {"status": 400, "body": {"ok": False, "error": "requisicao invalida",
                                            "detail": str(exc)}}
        except Exception as exc:  # noqa: BLE001
            logger.exception("falha em /v1/forget pelo socket")
            return {"status": 500, "body": {"ok": False, "error": "erro interno",
                                            "detail": str(exc)}}
    if path in ("/v1/greeting", "/v1/chime"):
        # Audio e' stream WAV: nao cabe numa linha JSON. O cliente recebe o
        # motivo em vez de um erro generico.
        return {"status": 400,
                "body": {"ok": False, "error": "audio nao suportado no socket",
                         "detail": f"{path} devolve WAV; use o HTTP na porta 8080"}}
    return {"status": 404, "body": {"ok": False, "error": "rota inexistente",
                                    "path": path}}


def serve_client(state: HubState, conn: socket.socket,
                 address: tuple) -> None:
    """Atende uma conexao ate' o cliente fechar."""
    logger.info("socket: conexao de %s:%s", *address[:2])
    with conn:
        conn.settimeout(CLIENT_TIMEOUT_S)
        buffer = b""
        try:
            while True:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                buffer += chunk
                if len(buffer) > MAX_LINE_BYTES:
                    _send(conn, {"status": 413, "body": {
                        "ok": False, "error": "linha maior que 64 KB"}})
                    break
                while b"\n" in buffer:
                    line, buffer = buffer.split(b"\n", 1)
                    _answer(state, conn, line)
        except socket.timeout:
            logger.info("socket: cliente %s:%s ficou calado; encerrando", *address[:2])
        except OSError as exc:
            logger.debug("socket: conexao encerrada (%s)", exc)


def _answer(state: HubState, conn: socket.socket, line: bytes) -> None:
    try:
        payload = _parse_request(line)
    except ProtocolError as exc:
        _send(conn, {"status": 400, "body": {"ok": False, "error": str(exc)}})
        return
    response = handle_request(state, payload)
    logger.info("socket: %s status=%s", payload.get("path"), response["status"])
    _send(conn, response)


def _send(conn: socket.socket, payload: dict) -> None:
    """Envia uma resposta JSON; nunca levanta (cliente pode ter sumido)."""
    data = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
    try:
        conn.sendall(data)
    except OSError as exc:
        logger.debug("socket: nao consegui responder (%s)", exc)


def build_server(host: str, port: int) -> socket.socket:
    """Cria o socket de escuta (falha alto se a porta estiver ocupada)."""
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    # Sem SO_REUSEADDR um restart do servico falha com "Address already in use"
    # enquanto conexoes antigas estiverem em TIME_WAIT -- 60 s de servico fora
    # do ar a cada deploy.
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind((host, port))
    server.listen(BACKLOG)
    return server


def serve(state: HubState, host: str = "0.0.0.0", port: int = 5001,
          stop: threading.Event | None = None) -> None:
    """Escuta ate' ``stop`` ser sinalizado; roda em thread propria.

    Nao derruba o Hub se a porta estiver ocupada: o HTTP continua atendendo e o
    aviso vai para o log. Um recurso opcional nao pode impedir o principal.
    """
    try:
        server = build_server(host, port)
    except OSError as exc:
        logger.error("socket TCP desabilitado: nao consegui escutar em %s:%d (%s)",
                     host, port, exc)
        return
    server.settimeout(0.5)
    logger.info("socket TCP ouvindo em tcp://%s:%d", host, port)
    try:
        while stop is None or not stop.is_set():
            try:
                conn, address = server.accept()
            except socket.timeout:
                continue
            except OSError as exc:
                logger.warning("socket: accept falhou (%s)", exc)
                continue
            threading.Thread(target=serve_client, args=(state, conn, address),
                             daemon=True).start()
    finally:
        server.close()
        logger.info("socket TCP encerrado")
