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

LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"

EXIT_OK = 0
EXIT_FATAL = 1
EXIT_PORT_CONFLICT = 2


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    """Interpreta a linha de comando."""
    parser = argparse.ArgumentParser(prog="run_admin",
                                     description="Sobe a interface administrativa.")
    parser.add_argument("--host", default=DEFAULT_HOST,
                        help=f"bind address (default {DEFAULT_HOST})")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT,
                        help=f"porta (default {DEFAULT_PORT})")
    parser.add_argument("--config-dir", default=DEFAULT_CONFIG_DIR,
                        help=f"diretorio de configuracao (default {DEFAULT_CONFIG_DIR})")
    parser.add_argument("--memoria-dir", default=DEFAULT_MEMORIA_DIR,
                        help=f"mount point da memoria (default {DEFAULT_MEMORIA_DIR})")
    parser.add_argument("--schema-dir", default=DEFAULT_SCHEMA_DIR,
                        help=f"schemas (default {DEFAULT_SCHEMA_DIR})")
    parser.add_argument("--secret-path", default=DEFAULT_SECRET_PATH,
                        help=f"chave HMAC do cookie (default {DEFAULT_SECRET_PATH})")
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


def _warn_port_mismatch(config_dir: Path, port: int) -> None:
    """Avisa quando ``admin.json`` declara porta diferente da linha de comando."""
    payload = _read_json(config_dir / "admin.json")
    declared = payload.get("listen_port") if payload else None
    if isinstance(declared, int) and not isinstance(declared, bool) and declared != port:
        logger.warning("admin.json declara porta %d; usando %d (do systemd)",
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
    config_dir = Path(args.config_dir)

    _warn_port_mismatch(config_dir, args.port)
    conflict = _find_port_conflict(config_dir, args.port)
    if conflict is not None:
        logger.error("porta %d colide com modelo %s; ajuste --port ou models.json",
                     args.port, conflict)
        return EXIT_PORT_CONFLICT

    try:
        state = AdminState(args.config_dir, args.memoria_dir, args.schema_dir,
                           hub_state=None, secret_path=args.secret_path)
    except (ValueError, RuntimeError) as exc:
        logger.error("falha ao carregar o admin: %s", exc)
        logger.debug("traceback", exc_info=True)
        return EXIT_FATAL

    logger.info("James-assistant Admin v%s em %s:%d", __version__, args.host, args.port)
    try:
        serve(state, host=args.host, port=args.port)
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
