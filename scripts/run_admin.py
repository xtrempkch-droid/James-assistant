"""Entry point da interface administrativa (``hub.admin``).

Roda em processo SEPARADO do Hub (``scripts.run_api``). O motivo e' hardening:
o Hub atende devices e nunca escreve ``/config``; so' o admin escreve
``models.json`` e ``priorities.json``. Juntar os dois obrigaria a dar escrita em
``/config`` ao processo exposto na rede.

Consequencia aceita na v1.0: sem ``hub_state``, ``/admin/api/metrics`` e
``/admin/api/rebuild`` degradam. Metricas parciais ficam em ``/v1/health`` e
``/v1/models`` (sem auth) e o rebuild via ``python3 -m scripts.rebuild_db``.

Uso::

    python3 -m scripts.run_admin --host 127.0.0.1 --port 8090
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from hub import __version__
from hub.admin import AdminState, serve

logger = logging.getLogger("scripts.run_admin")

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8090
DEFAULT_CONFIG_DIR = "/config"
DEFAULT_MEMORIA_DIR = "/memoria"
DEFAULT_SCHEMA_DIR = "/usr/share/james-assistant/schemas"
DEFAULT_SECRET_PATH = "/etc/hub/secret"
DEFAULT_STATE_DIR = "/var/lib/hub"

LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"

EXIT_OK = 0
EXIT_FATAL = 1
EXIT_PORT_CONFLICT = 2


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    """Interpreta a linha de comando."""
    parser = argparse.ArgumentParser(prog="run_admin",
                                     description="Sobe a interface administrativa.")
    parser.add_argument("--host", default=None,
                        help="bind address; se omitido, usa listen_host do "
                             f"admin.json (default {DEFAULT_HOST})")
    parser.add_argument("--port", type=int, default=None,
                        help=f"porta; se omitida, usa listen_port do admin.json "
                             f"(default {DEFAULT_PORT})")
    parser.add_argument("--config-dir", default=DEFAULT_CONFIG_DIR,
                        help=f"diretorio de configuracao (default {DEFAULT_CONFIG_DIR})")
    parser.add_argument("--memoria-dir", default=DEFAULT_MEMORIA_DIR,
                        help=f"mount point da memoria (default {DEFAULT_MEMORIA_DIR})")
    parser.add_argument("--schema-dir", default=DEFAULT_SCHEMA_DIR,
                        help=f"schemas (default {DEFAULT_SCHEMA_DIR})")
    parser.add_argument("--secret-path", default=DEFAULT_SECRET_PATH,
                        help=f"chave HMAC do cookie (default {DEFAULT_SECRET_PATH})")
    parser.add_argument("--state-dir", default=DEFAULT_STATE_DIR,
                        help=f"estado mutavel do painel (default {DEFAULT_STATE_DIR})")
    parser.add_argument("--verbose", action="store_true", help="habilita DEBUG")
    return parser.parse_args(argv)


def _read_json(path: Path) -> dict | None:
    """Le um JSON; ``None`` se ausente ou invalido (com WARNING)."""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("%s ilegivel (%s); ignorando", path, exc)
        return None
    return payload if isinstance(payload, dict) else None


def _warn_port_mismatch(config_dir: Path, port: int, *, from_cli: bool) -> None:
    """Avisa quando ``admin.json`` declara porta diferente da que sera' usada.

    So' faz sentido com ``--port`` explicito: sem ele, a porta do admin.json e'
    justamente a que sera' usada, e o aviso seria falso.
    """
    if not from_cli:
        return
    payload = _read_json(config_dir / "admin.json")
    declared = payload.get("listen_port") if payload else None
    if isinstance(declared, int) and not isinstance(declared, bool) and declared != port:
        logger.warning("admin.json declara porta %d; usando %d (--port)",
                       declared, port)


def _find_port_conflict(config_dir: Path, port: int) -> str | None:
    """Devolve o nome do modelo que ja ocupa ``port``, ou ``None``."""
    payload = _read_json(config_dir / "models.json")
    if payload is None:
        return None
    for model in payload.get("models") or []:
        if isinstance(model, dict) and model.get("port") == port:
            return str(model.get("name") or "?")
    return None


def main(argv: list[str] | None = None) -> int:
    """Entrypoint; devolve 0 no shutdown limpo, 1 em falha e 2 em colisao."""
    args = _parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format=LOG_FORMAT, force=True)

    # O AdminState e' carregado ANTES de decidir host/porta: o admin.json tem
    # listen_host e listen_port, e o painel os edita. Carregar depois obrigava
    # a duplicar a leitura do arquivo so' para saber onde escutar.
    try:
        state = AdminState(args.config_dir, args.memoria_dir, args.schema_dir,
                           hub_state=None, secret_path=args.secret_path,
                           chat_greeting_state=str(Path(args.state_dir) / "chat_greeting.json"))
    except (ValueError, RuntimeError) as exc:
        logger.error("falha ao carregar o admin: %s", exc)
        logger.debug("traceback", exc_info=True)
        return EXIT_FATAL

    # Precedencia: linha de comando > admin.json. Sem --host explicito, vale o
    # listen_host do arquivo (era validado e ignorado: mudar para 0.0.0.0 no
    # admin.json nao abria o painel na rede).
    host = args.host if args.host is not None else state.listen_host
    port = args.port if args.port is not None else state.listen_port

    config_dir = Path(args.config_dir)
    _warn_port_mismatch(config_dir, port, from_cli=args.port is not None)
    conflict = _find_port_conflict(config_dir, port)
    if conflict is not None:
        logger.error("porta %d colide com modelo %s; ajuste --port ou models.json",
                     port, conflict)
        return EXIT_PORT_CONFLICT

    logger.info("James-assistant Admin v%s em %s:%d", __version__, host, port)
    try:
        serve(state, host=host, port=port)
    except KeyboardInterrupt:
        logger.info("interrompido pelo usuario")
        return EXIT_OK
    except Exception as exc:
        logger.exception("erro fatal no servidor: %s", exc)
        return EXIT_FATAL
    logger.info("Admin encerrado")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
