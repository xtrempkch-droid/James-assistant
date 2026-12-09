#!/usr/bin/env python3
"""Conversa por texto com o James-assistant, pelo terminal.

O Hub ja' responde HTTP e socket, mas para *conversar* faltava uma coisa: manter
a janela e lembrar o que foi dito. Este cliente cuida disso e esconde o resto --
quem so' quer perguntar coisas nao deveria precisar montar JSON.

Uso::

    james-chat                          # acha a chave sozinho, fala com 127.0.0.1:8080
    james-chat --host 192.168.0.3       # falar com outra maquina da casa
    james-chat --socket                 # usar o socket TCP (porta 5001)
    james-chat --ask "que horas sao"    # uma pergunta e sai (serve para script)

Dentro da conversa::

    /novo      comeca uma janela nova (o modelo esquece o papo anterior)
    /memoria   liga/desliga a busca na memoria de longo prazo
    /sair      encerra

Sem dependencia externa: `urllib` e `socket` da stdlib. O sistema e' offline e
Python puro por decisao do projeto.
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8080
DEFAULT_SOCKET_PORT = 5001
DEFAULT_DEVICES = "/config/devices.json"
DEFAULT_TIMEOUT = 120
# Cada pergunta cria uma janela; este e' o TTL padrao (o mesmo do Hub).
DEFAULT_WINDOW_TTL_S = 300

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_NETWORK = 3
EXIT_AUTH = 4

HELP = """\
comandos:
  /novo      comeca uma janela nova (esquece o papo anterior)
  /memoria   liga/desliga a busca na memoria de longo prazo
  /ajuda     esta lista
  /sair      encerra (Ctrl+D tambem)
"""


# ------------------------------ configuracao -------------------------------


def find_api_key(explicit: str | None, devices_path: str) -> str | None:
    """Chave do device: --api-key, $JAMES_API_KEY, ou o devices.json local.

    Ler o ``devices.json`` evita o passo mais chato do primeiro uso: o arquivo
    ja' esta' na maquina do Hub, com as chaves de todos os devices.
    """
    if explicit:
        return explicit.strip()
    from_env = os.environ.get("JAMES_API_KEY", "").strip()
    if from_env:
        return from_env
    path = Path(devices_path)
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    devices = payload.get("devices") if isinstance(payload, dict) else payload
    for device in devices or []:
        if not isinstance(device, dict):
            continue
        key = str(device.get("api_key") or "").strip()
        if key and device.get("enabled", True):
            return key
    return None


def device_hint(devices_path: str) -> str:
    """Mensagem de ajuda quando nao ha' chave nenhuma."""
    return (
        "não achei a chave de nenhum aparelho.\n"
        f"  procurei em: $JAMES_API_KEY e {devices_path}\n"
        "  use uma destas:\n"
        "    james-chat --api-key <chave>\n"
        "    export JAMES_API_KEY=<chave>\n"
        "  as chaves estão no painel (aba Aparelhos) ou em "
        "/config/devices.json"
    )


# -------------------------------- transporte -------------------------------


class TransportError(Exception):
    """Falha de rede ou protocolo, com mensagem pronta para o usuario."""


def ask_http(host: str, port: int, key: str, body: dict,
             timeout: float) -> dict:
    """Um ``POST /v1/ask`` e devolve o corpo JSON."""
    url = f"http://{host}:{port}/v1/ask"
    data = json.dumps(body).encode("utf-8")
    request = urllib.request.Request(
        url, data=data, method="POST",
        headers={"Content-Type": "application/json", "X-API-Key": key})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")
        try:
            parsed = json.loads(detail)
            message = parsed.get("detail") or parsed.get("error") or detail
        except ValueError:
            message = detail
        raise TransportError(f"HTTP {exc.code}: {message}") from None
    except urllib.error.URLError as exc:
        raise TransportError(_connection_help(host, port, exc.reason)) from None
    except (OSError, ValueError) as exc:
        raise TransportError(f"{url}: {exc}") from None


def ask_socket(host: str, port: int, key: str, body: dict,
               timeout: float) -> dict:
    """Uma linha JSON no socket TCP e devolve o ``body`` da resposta."""
    request = {"api_key": key, "path": "/v1/ask", "body": body}
    line = (json.dumps(request, ensure_ascii=False) + "\n").encode("utf-8")
    try:
        with socket.create_connection((host, port), timeout=timeout) as conn:
            conn.sendall(line)
            conn.settimeout(timeout)
            buffer = b""
            while b"\n" not in buffer:
                chunk = conn.recv(65536)
                if not chunk:
                    break
                buffer += chunk
    except socket.timeout:
        raise TransportError(
            f"{host}:{port} nao respondeu em {timeout:.0f} s") from None
    except OSError as exc:
        raise TransportError(_connection_help(host, port, exc)) from None
    if not buffer:
        raise TransportError(f"{host}:{port} fechou a conexao sem responder")
    try:
        response = json.loads(buffer.decode("utf-8", "replace").splitlines()[0])
    except ValueError:
        raise TransportError(f"resposta ilegivel do socket: {buffer[:120]!r}") from None
    status = response.get("status", 0)
    body_out = response.get("body") or {}
    if status != 200:
        detail = body_out.get("detail") or body_out.get("error") or ""
        raise TransportError(f"socket respondeu {status}: {detail}")
    return body_out


def _connection_help(host: str, port: int, reason: object) -> str:
    """Explica o motivo *provável*, nao so' o erro do sistema."""
    text = str(reason)
    hint = ""
    if "refused" in text.lower() or "10061" in text:
        hint = ("  a porta esta' fechada: o servico nao esta' rodando no "
                "servidor (rc-service james-hub start)")
    elif ("unreachable" in text.lower() or "timeout" in text.lower()
          or "timed out" in text.lower()):
        hint = ("  a maquina nao respondeu: confira o IP (é o SERVIDOR, nao "
                "este computador) e se estao na mesma rede")
    elif "name or service" in text.lower() or "getaddrinfo" in text.lower():
        hint = "  nome nao resolvido: use o IP em vez do nome"
    return f"{host}:{port}: {text}" + (f"\n{hint}" if hint else "")


# --------------------------------- conversa --------------------------------


def ask_once(args: argparse.Namespace, key: str, body: dict) -> int:
    """Modo --ask: uma pergunta, imprime a resposta e sai."""
    try:
        if args.socket:
            result = ask_socket(args.host, args.socket_port, key, body,
                                args.timeout)
        else:
            result = ask_http(args.host, args.port, key, body, args.timeout)
    except TransportError as exc:
        print(f"erro: {exc}", file=sys.stderr)
        return EXIT_NETWORK
    if not result.get("ok"):
        print(f"erro: {result.get('detail') or result.get('error')}", file=sys.stderr)
        return EXIT_NETWORK
    print(result.get("response_text", ""))
    return EXIT_OK


def interactive(args: argparse.Namespace, key: str) -> int:
    """Conversa ate' /sair, mantendo a janela do Hub."""
    use_memory = False
    # O Hub reaproveita a janela do device sozinho; o cliente so' precisa pedir
    # uma nova de vez em quando (/novo).
    start_new = False

    where = f"{args.host}:{args.socket_port} (socket)" if args.socket \
        else f"{args.host}:{args.port}"
    print(f"James-assistant — conversa com {where}")
    print("digite /ajuda para os comandos, /sair para encerrar")
    print()

    while True:
        try:
            line = input("você  > ").strip()
        except EOFError:
            print()
            return EXIT_OK
        except KeyboardInterrupt:
            print()
            return EXIT_OK

        if not line:
            continue

        lowered = line.lower()
        if lowered in ("/sair", "/exit", "/quit"):
            return EXIT_OK
        if lowered in ("/ajuda", "/help", "?"):
            print(HELP)
            continue
        if lowered in ("/novo", "/new"):
            start_new = True
            print("  janela nova a partir da próxima pergunta")
            continue
        if lowered in ("/memoria", "/memory"):
            use_memory = not use_memory
            print(f"  busca na memória: {'ligada' if use_memory else 'desligada'}")
            continue
        if line.startswith("/"):
            print(f"  comando desconhecido: {line}   (veja /ajuda)")
            continue

        body = {
            "input_text": line,
            "input_mode": "text",
            "response_mode": "text",
            "include_memory": use_memory,
            "window_ttl_s": args.window_ttl,
        }
        if start_new:
            body["new_window"] = True
            start_new = False

        started = time.monotonic()
        try:
            if args.socket:
                result = ask_socket(args.host, args.socket_port, key, body,
                                    args.timeout)
            else:
                result = ask_http(args.host, args.port, key, body, args.timeout)
        except TransportError as exc:
            print(f"  erro: {exc}", file=sys.stderr)
            continue

        if not result.get("ok"):
            print(f"  erro: {result.get('detail') or result.get('error')}",
                  file=sys.stderr)
            continue

        elapsed = (time.monotonic() - started) * 1000
        prefix = "James > " if args.plain else ""
        text = result.get("response_text", "")
        for index, paragraph in enumerate(text.split("\n")):
            print(f"{prefix if index == 0 else ' ' * len(prefix)}{paragraph}")
        if not args.plain:
            print(f"        [{elapsed:.0f} ms | turno {result.get('turn_num')} "
                  f"| {result.get('model')}]")
        print()


# ----------------------------------- main ----------------------------------


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="james-chat",
        description="Conversa por texto com o James-assistant.")
    parser.add_argument("--host", default=DEFAULT_HOST,
                        help=f"IP do servidor (default {DEFAULT_HOST})")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT,
                        help=f"porta HTTP (default {DEFAULT_PORT})")
    parser.add_argument("--socket-port", type=int, default=DEFAULT_SOCKET_PORT,
                        help=f"porta do socket TCP (default {DEFAULT_SOCKET_PORT})")
    parser.add_argument("--socket", action="store_true",
                        help="usar o socket TCP em vez de HTTP")
    parser.add_argument("--api-key", default=None,
                        help="chave do aparelho (default: $JAMES_API_KEY ou "
                             "devices.json)")
    parser.add_argument("--devices", default=DEFAULT_DEVICES,
                        help=f"onde procurar a chave (default {DEFAULT_DEVICES})")
    parser.add_argument("--ask", default=None, metavar="TEXTO",
                        help="faz uma pergunta, imprime a resposta e sai")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT,
                        help=f"espera maxima por resposta, em segundos "
                             f"(default {DEFAULT_TIMEOUT})")
    parser.add_argument("--window-ttl", type=float, default=DEFAULT_WINDOW_TTL_S,
                        help="segundos de inatividade que encerram a janela")
    parser.add_argument("--plain", action="store_true",
                        help="sem prefixo nem rodape (bom para pipe)")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    key = find_api_key(args.api_key, args.devices)
    if not key:
        print(device_hint(args.devices), file=sys.stderr)
        return EXIT_AUTH

    if args.ask:
        return ask_once(args, key, {"input_text": args.ask,
                                    "input_mode": "text",
                                    "response_mode": "text"})
    return interactive(args, key)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(EXIT_OK)
