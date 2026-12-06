"""Reconstroi ``sessions.db`` a partir dos JSONs em ``/memoria``.

Caminho de CLI para o operador. Existe porque o rebuild pela interface web
(``/admin/api/rebuild``) degrada na v1.0: o admin roda em processo separado do
Hub e nao tem ``hub_state``, entao nao alcanca o ``MemoryStore``.

O raw e' a fonte da verdade; ``sessions.db`` e' derivado. Um rebuild joga fora
o indice e o recria dos JSONL/JSON -- nenhuma conversa e' perdida.

Uso::

    sudo -u hub python3 -m scripts.rebuild_db --dry-run
    sudo -u hub python3 -m scripts.rebuild_db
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

from hub.memory import MemoryStore

logger = logging.getLogger("scripts.rebuild_db")

DEFAULT_MEMORIA_DIR = "/memoria"
DEFAULT_SCHEMA_DIR = "/usr/share/james-assistant/schemas"
DEFAULT_CONFIG_DIR = "/config"

LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"

EXIT_OK = 0
EXIT_FATAL = 1

# Subdiretorios de /memoria e o padrao de arquivo que cada um guarda.
SOURCES = (("raw", "*.jsonl"), ("windows", "*.json"),
           ("daily", "*.json"), ("weekly", "*.json"))


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    """Interpreta a linha de comando."""
    parser = argparse.ArgumentParser(prog="rebuild_db",
                                     description="Reconstroi sessions.db dos JSONs.")
    parser.add_argument("--memoria-dir", default=DEFAULT_MEMORIA_DIR,
                        help=f"mount point da memoria (default {DEFAULT_MEMORIA_DIR})")
    parser.add_argument("--schema-dir", default=DEFAULT_SCHEMA_DIR,
                        help=f"schemas e sessions.sql (default {DEFAULT_SCHEMA_DIR})")
    parser.add_argument("--config-dir", default=DEFAULT_CONFIG_DIR,
                        help=f"diretorio de configuracao (default {DEFAULT_CONFIG_DIR})")
    parser.add_argument("--dry-run", action="store_true",
                        help="so conta os arquivos que seriam usados")
    parser.add_argument("--verbose", action="store_true", help="habilita DEBUG")
    return parser.parse_args(argv)


def _count_sources(memoria_dir: Path) -> dict[str, int]:
    """Quantos arquivos de cada subdiretorio existem hoje."""
    return {name: sum(1 for _ in (memoria_dir / name).rglob(pattern))
            for name, pattern in SOURCES if (memoria_dir / name).is_dir()}


def _devices_in_config(config_dir: Path) -> int:
    """Devices que o rebuild vai reinserir (``MemoryStore`` le /config)."""
    try:
        payload = json.loads((config_dir / "devices.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return 0
    devices = payload.get("devices") if isinstance(payload, dict) else None
    return len(devices) if isinstance(devices, list) else 0


def main(argv: list[str] | None = None) -> int:
    """Entrypoint; devolve 0 em sucesso e 1 em falha."""
    args = _parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format=LOG_FORMAT, force=True)
    memoria_dir = Path(args.memoria_dir)

    if args.dry_run:
        counts = _count_sources(memoria_dir)
        logger.info("dry-run: nada sera' escrito")
        for name, pattern in SOURCES:
            logger.info("%s/%s: %d arquivo(s)", memoria_dir, name, counts.get(name, 0))
        logger.info("db alvo: %s", memoria_dir / "sessions.db")
        logger.info("devices em %s: %d", args.config_dir, _devices_in_config(
            Path(args.config_dir)))
        return EXIT_OK

    if not memoria_dir.is_dir():
        logger.error("%s nao existe; rode scripts.init_db primeiro", memoria_dir)
        return EXIT_FATAL

    store = MemoryStore(str(memoria_dir), args.schema_dir)
    try:
        # init() e' idempotente e garante DDL/schemas carregados antes do rebuild.
        store.init()
        result = store.rebuild_from_jsons()
    except RuntimeError as exc:
        logger.error("rebuild falhou: %s", exc)
        logger.debug("traceback", exc_info=True)
        return EXIT_FATAL
    finally:
        try:
            store.close()
        except Exception:
            logger.debug("falha ao fechar a memoria", exc_info=True)

    logger.info("rebuild concluido: %s", result)
    stats = {"windows": result.get("windows", 0), "daily": result.get("daily", 0),
             "weekly": result.get("weekly", 0), "facts": result.get("facts", 0),
             "devices": result.get("devices", 0)}
    for key, value in stats.items():
        logger.info("  %s: %d", key, value)
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
