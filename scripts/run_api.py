"""Entry point do Hub HTTP (``hub.api``) para systemd e uso manual.

Monta o ``HubState`` (memoria, devices, registry, janelas, saudacoes) e sobe o
servidor. Se qualquer dependencia obrigatoria falhar, o processo sai com 1 e o
systemd reinicia conforme ``Restart=on-failure``.

Uso::

    python3 -m scripts.run_api --host 0.0.0.0 --port 8080
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from hub import __version__
from hub.api import SOCKET_PORT, HubState, serve

logger = logging.getLogger("scripts.run_api")

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8080
DEFAULT_SOCKET_PORT = SOCKET_PORT
DEFAULT_CONFIG_DIR = "/config"
DEFAULT_MEMORIA_DIR = "/memoria"
DEFAULT_SCHEMA_DIR = "/usr/share/james-assistant/schemas"
DEFAULT_STATE_DIR = "/var/lib/hub"

LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"

EXIT_OK = 0
EXIT_FATAL = 1


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    """Interpreta a linha de comando."""
    parser = argparse.ArgumentParser(prog="run_api", description="Sobe o Hub HTTP (API de device).")
    parser.add_argument("--host", default=DEFAULT_HOST,
                        help=f"bind address (default {DEFAULT_HOST})")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT,
                        help=f"porta HTTP (default {DEFAULT_PORT})")
    parser.add_argument("--socket-port", type=int, default=DEFAULT_SOCKET_PORT,
                        help=f"porta do socket TCP com linha JSON (default "
                             f"{DEFAULT_SOCKET_PORT}; 0 desliga)")
    parser.add_argument("--config-dir", default=DEFAULT_CONFIG_DIR,
                        help=f"diretorio de configuracao (default {DEFAULT_CONFIG_DIR})")
    parser.add_argument("--memoria-dir", default=DEFAULT_MEMORIA_DIR,
                        help=f"mount point da memoria (default {DEFAULT_MEMORIA_DIR})")
    parser.add_argument("--schema-dir", default=DEFAULT_SCHEMA_DIR,
                        help=f"schemas e sessions.sql (default {DEFAULT_SCHEMA_DIR})")
    parser.add_argument("--state-dir", default=DEFAULT_STATE_DIR,
                        help=f"estado do Hub, ex. cache das consultas externas "
                             f"(default {DEFAULT_STATE_DIR})")
    parser.add_argument("--verbose", action="store_true", help="habilita DEBUG")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Entrypoint; devolve 0 no shutdown limpo e 1 em falha fatal."""
    args = _parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format=LOG_FORMAT, force=True)

    logger.info("James-assistant Hub API v%s em %s:%d", __version__, args.host, args.port)
    try:
        state = HubState(args.memoria_dir, args.config_dir, args.schema_dir,
                         args.state_dir)
    except Exception as exc:
        logger.exception("falha ao montar o estado do Hub: %s", exc)
        return EXIT_FATAL

    try:
        serve(state, host=args.host, port=args.port,
              socket_port=args.socket_port)
    except KeyboardInterrupt:
        logger.info("interrompido pelo usuario")
        return EXIT_OK
    except Exception as exc:
        logger.exception("erro fatal no servidor: %s", exc)
        return EXIT_FATAL
    finally:
        try:
            state.memory.close()
        except Exception:
            logger.debug("falha ao fechar a memoria", exc_info=True)
    logger.info("Hub API encerrado")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
