"""Aplica a politica de retencao em ``/memoria`` (GDS secao 20, A.7).

O raw e' a fonte da verdade, mas nao e' infinito. Depois de
``retention_days_raw`` dias, cada arquivo ``device_*.jsonl`` vira tombstone:

- se nenhuma ``windows.raw_refs`` aponta para o arquivo, ele e' removido;
- se alguma aponta, o arquivo e' reescrito mantendo o **numero de linhas**
  (para ``raw_refs`` por ``#L<n>`` continuar valido), com hash das linhas
  referenciadas e sem o texto original.

``windows/``, ``daily/`` e ``weekly/`` sao permanentes por padrao
(``*_days`` = 0). Roda no timer diario, 03:30, depois do consolidate.

Este script NAO usa ``MemoryStore``: ``init()`` cria o ``sessions.db`` quando
falta e o reconstroi quando esta' corrompido, e as duas coisas sao perigosas
aqui. Sem indice, todo raw antigo pareceria sem referencia e seria apagado;
por isso o DB e' validado em modo somente-leitura e, se estiver ausente ou
quebrado, a retencao aborta com exit 3 sem tocar em nada.

Uso::

    python3 -m scripts.retention --dry-run
    python3 -m scripts.retention --retention-days 30
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import logging
import os
import sqlite3
import sys
import time
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

logger = logging.getLogger("scripts.retention")

DEFAULT_MEMORIA_DIR = "/memoria"
DEFAULT_SCHEMA_DIR = "/usr/share/james-assistant/schemas"
DEFAULT_CONFIG_DIR = "/config"
DEFAULT_RAW_DAYS = 90
DB_NAME = "sessions.db"

LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"

EXIT_OK = 0
EXIT_USAGE = 1
EXIT_NO_MEMORIA = 2
EXIT_DB_BROKEN = 3


class _Fatal(Exception):
    """Aborta com um exit code do contrato."""

    def __init__(self, code: int, message: str) -> None:
        """Guarda ``code`` e ``message`` para ``main`` logar e retornar."""
        super().__init__(message)
        self.code = code
        self.message = message


class _Parser(argparse.ArgumentParser):
    """``ArgumentParser`` que sai com ``EXIT_USAGE`` em vez do 2 do argparse."""

    def error(self, message: str) -> None:
        """Levanta ``_Fatal(EXIT_USAGE)`` preservando o texto do argparse."""
        raise _Fatal(EXIT_USAGE, f"argumentos invalidos: {message}")


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    """Interpreta a linha de comando."""
    parser = _Parser(prog="retention",
                     description="Aplica retencao em /memoria (tombstones no raw).")
    parser.add_argument("--memoria-dir", default=DEFAULT_MEMORIA_DIR,
                        help=f"mount point da memoria (default {DEFAULT_MEMORIA_DIR})")
    parser.add_argument("--schema-dir", default=DEFAULT_SCHEMA_DIR,
                        help=f"schemas (default {DEFAULT_SCHEMA_DIR})")
    parser.add_argument("--config-dir", default=DEFAULT_CONFIG_DIR,
                        help=f"diretorio de configuracao (default {DEFAULT_CONFIG_DIR})")
    parser.add_argument("--retention-days", type=int, default=None,
                        help="dias de raw a manter (default: priorities.json ou 90)")
    parser.add_argument("--dry-run", action="store_true",
                        help="mostra o que faria, sem apagar nada")
    parser.add_argument("--verbose", action="store_true", help="habilita DEBUG")
    return parser.parse_args(argv)


# ------------------------------- config -----------------------------------


def _load_priorities(config_dir: Path) -> dict:
    """Le ``priorities.json``; ``{}`` se ausente ou invalido (com WARNING)."""
    path = config_dir / "priorities.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        logger.debug("%s ausente; usando defaults", path)
        return {}
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("%s ilegivel (%s); usando defaults", path, exc)
        return {}
    return payload if isinstance(payload, dict) else {}


def _retention_setting(priorities: dict, top_key: str, nested_key: str,
                       default: int) -> int:
    """Le a retencao de ``priorities.json`` em qualquer dos dois formatos.

    O contrato usa ``retention_days_raw`` no topo; o ``priorities.example.json``
    versionado usa ``retention.raw_days``. Aceitar os dois evita um arquivo de
    config que so' funciona em uma das formas -- e o exemplo do proprio repo
    ficaria silenciosamente ignorado.
    """
    for candidate in (priorities.get(top_key),
                      (priorities.get("retention") or {}).get(nested_key)
                      if isinstance(priorities.get("retention"), dict) else None):
        if isinstance(candidate, int) and not isinstance(candidate, bool):
            return candidate
    return default


# --------------------------------- DB -------------------------------------


def _connect(db_path: Path) -> sqlite3.Connection:
    """Abre o ``sessions.db`` em somente-leitura para consultar ``raw_refs``."""
    try:
        return sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10)
    except sqlite3.Error as exc:
        raise _Fatal(EXIT_DB_BROKEN, f"{db_path}: nao foi possivel abrir ({exc})")


def _referenced_lines(db: sqlite3.Connection, rel_path: str) -> set[int]:
    """Numeros de linha referenciados em ``windows.raw_refs`` para o arquivo."""
    pattern = f"%{rel_path}#L%"
    try:
        rows = db.execute("SELECT raw_refs FROM windows WHERE raw_refs LIKE ?",
                          (pattern,)).fetchall()
    except sqlite3.Error as exc:
        raise _Fatal(EXIT_DB_BROKEN, f"falha ao consultar raw_refs ({exc})")

    prefix = f"{rel_path}#L"
    lines: set[int] = set()
    for (raw_refs,) in rows:
        try:
            refs = json.loads(raw_refs)
        except (json.JSONDecodeError, TypeError):
            logger.warning("raw_refs malformado em windows (%r); ignorando",
                           str(raw_refs)[:60])
            continue
        if not isinstance(refs, list):
            logger.warning("raw_refs nao e' lista; ignorando")
            continue
        for ref in refs:
            if not isinstance(ref, str) or not ref.startswith(prefix):
                logger.warning("referencia fora do padrao: %r; ignorando", ref)
                continue
            try:
                lines.add(int(ref[len(prefix):]))
            except ValueError:
                logger.warning("numero de linha invalido em %r; ignorando", ref)
    return lines


def _verify_db(db_path: Path) -> None:
    """Confere que o DB existe, abre e tem ``windows``; senao ``EXIT_DB_BROKEN``.

    Somente leitura: a retencao nunca cria nem reconstroi ``sessions.db``.
    """
    if not db_path.is_file():
        raise _Fatal(EXIT_DB_BROKEN,
                     f"{db_path} ausente; rode scripts.init_db (a retencao precisa "
                     f"de raw_refs para nao apagar dado referenciado)")
    try:
        with sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10) as db:
            status = db.execute("PRAGMA integrity_check").fetchone()
            tabelas = {row[0] for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    except sqlite3.Error as exc:
        raise _Fatal(EXIT_DB_BROKEN, f"{db_path} ilegivel ({exc}); rode scripts.rebuild_db")
    if status and str(status[0]).lower() != "ok":
        raise _Fatal(EXIT_DB_BROKEN,
                     f"{db_path} corrompido ({status[0]}); rode scripts.rebuild_db")
    if "windows" not in tabelas:
        raise _Fatal(EXIT_DB_BROKEN,
                     f"{db_path} sem a tabela windows; rode scripts.rebuild_db")


def _log_maintenance(db_path: Path, details: dict) -> None:
    """Registra o run em ``maintenance_log`` (falha nao aborta a retencao)."""
    stamp = datetime.datetime.utcnow().isoformat(timespec="seconds") + "Z"
    try:
        with sqlite3.connect(str(db_path), timeout=10) as db:
            db.execute("INSERT INTO maintenance_log (ts, event_type, details)"
                       " VALUES (?, 'retention', ?)",
                       (stamp, json.dumps(details, ensure_ascii=False)))
            db.commit()
    except sqlite3.Error as exc:
        logger.warning("nao foi possivel registrar em maintenance_log: %s", exc)


# ------------------------------ truncamento -------------------------------


def _line_ts(line: str) -> str:
    """Extrai ``ts`` da linha; string vazia se a linha nao for JSON valido."""
    try:
        data = json.loads(line)
    except json.JSONDecodeError:
        return ""
    return str(data.get("ts", "")) if isinstance(data, dict) else ""


def _already_truncated(lines: list[str]) -> bool:
    """``True`` quando toda linha ja e' tombstone de um run anterior."""
    if not lines:
        return False
    for line in lines:
        if not line.strip():
            continue
        try:
            data = json.loads(line)
        except json.JSONDecodeError:
            return False
        if not isinstance(data, dict) or data.get("_t") != "truncated":
            return False
    return True


def _truncate_file(path: Path, referenced: set[int]) -> int:
    """Reescreve ``path`` com tombstones, preservando a contagem de linhas."""
    try:
        original = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise _Fatal(EXIT_DB_BROKEN, f"{path}: leitura falhou ({exc})")

    new_lines: list[str] = []
    for number, line in enumerate(original, start=1):
        tomb = {"_t": "truncated", "ts": _line_ts(line)}
        if number in referenced:
            tomb["sha256"] = hashlib.sha256(line.encode("utf-8")).hexdigest()[:16]
        tomb["__truncated__"] = True
        new_lines.append(json.dumps(tomb, ensure_ascii=False))

    tmp = path.with_suffix(".jsonl.tmp")
    try:
        tmp.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except OSError as exc:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise _Fatal(EXIT_DB_BROKEN, f"{path}: escrita falhou ({exc})")
    return len(original)


def _process_raw_file(path: Path, memoria_dir: Path, db: sqlite3.Connection,
                      *, dry_run: bool) -> str:
    """Processa um arquivo do raw: ``removed``/``truncated``/``skipped``."""
    rel_path = path.relative_to(memoria_dir).as_posix()
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        logger.warning("%s ilegivel (%s); pulando", path, exc)
        return "skipped"

    if _already_truncated(lines):
        logger.warning("%s ja truncado por um run anterior; skip", path)
        return "skipped"

    referenced = _referenced_lines(db, rel_path)
    if not referenced:
        if dry_run:
            logger.info("[dry-run] removeria %s (%d linhas)", path, len(lines))
        else:
            try:
                path.unlink()
            except OSError as exc:
                logger.warning("%s nao pode ser removido (%s)", path, exc)
                return "skipped"
            logger.info("removido: %s (%d linhas)", path, len(lines))
        return "removed"

    if dry_run:
        logger.info("[dry-run] truncaria %s (%d linhas, %d referenciadas)",
                    path, len(lines), len(referenced))
        return "truncated"
    total = _truncate_file(path, referenced)
    logger.info("truncado: %s (%d linhas, %d referenciadas)", path, total,
                len(referenced))
    return "truncated"


def _raw_day_dirs(memoria_dir: Path, cutoff: datetime.date) -> list[Path]:
    """Diretorios ``raw/YYYY/MM/DD`` anteriores ao cutoff, do mais antigo."""
    root = memoria_dir / "raw"
    if not root.is_dir():
        return []
    days: list[Path] = []
    for year_dir in sorted(root.iterdir()):
        if not year_dir.is_dir() or not year_dir.name.isdigit():
            continue
        for month_dir in sorted(year_dir.iterdir()):
            if not month_dir.is_dir() or not month_dir.name.isdigit():
                continue
            for day_dir in sorted(month_dir.iterdir()):
                if not day_dir.is_dir() or not day_dir.name.isdigit():
                    continue
                try:
                    stamp = datetime.date(int(year_dir.name), int(month_dir.name),
                                          int(day_dir.name))
                except ValueError:
                    logger.warning("diretorio de data invalido: %s", day_dir)
                    continue
                if stamp < cutoff:
                    days.append(day_dir)
    return days


# --------------------------- outros diretorios ----------------------------


def _prune_by_mtime(directory: Path, cutoff: datetime.date, pattern: str,
                    *, dry_run: bool) -> int:
    """Remove ``pattern`` de ``directory`` com mtime anterior ao cutoff."""
    if not directory.is_dir():
        return 0
    threshold = datetime.datetime.combine(cutoff, datetime.time.min).timestamp()
    removed = 0
    for path in sorted(directory.rglob(pattern)):
        try:
            if path.stat().st_mtime >= threshold:
                continue
        except OSError as exc:
            logger.warning("%s: stat falhou (%s); pulando", path, exc)
            continue
        if dry_run:
            logger.info("[dry-run] removeria %s", path)
            removed += 1
            continue
        try:
            path.unlink()
        except OSError as exc:
            logger.warning("%s nao pode ser removido (%s)", path, exc)
            continue
        logger.info("removido: %s", path)
        removed += 1
    return removed


def _prune_weeks(directory: Path, cutoff: datetime.date, *, dry_run: bool) -> int:
    """Remove semanas inteiras quando qualquer dia delas precede o cutoff.

    ``weekly/2026-W49/`` cobre uma semana; apagar dia a dia deixaria um resumo
    semanal orfao, entao o criterio e' a semana inteira.
    """
    if not directory.is_dir():
        return 0
    removed = 0
    for week_dir in sorted(directory.iterdir()):
        if not week_dir.is_dir():
            continue
        try:
            year_part, week_part = week_dir.name.split("-W", 1)
            monday = datetime.date.fromisocalendar(int(year_part), int(week_part), 1)
        except (ValueError, AttributeError):
            logger.debug("%s nao e' diretorio de semana; pulando", week_dir)
            continue
        if monday >= cutoff:
            continue
        if dry_run:
            logger.info("[dry-run] removeria a semana %s", week_dir)
            removed += 1
            continue
        try:
            for path in sorted(week_dir.rglob("*.json")):
                path.unlink()
            week_dir.rmdir()
        except OSError as exc:
            logger.warning("%s nao pode ser removido (%s)", week_dir, exc)
            continue
        logger.info("removido: %s", week_dir)
        removed += 1
    return removed


# --------------------------------- run ------------------------------------


def _print_summary(summary: dict) -> None:
    """Imprime o sumario no stdout, no formato do contrato.

    Em ``--dry-run`` as contagens sao projecoes (o que *seria* feito), nao
    resultados; ``dry_run: True`` vem no proprio sumario para nao haver duvida.
    """
    print("retention:")
    for key, value in summary.items():
        print(f"  {key}: {value}")


def _run(args: argparse.Namespace) -> int:
    """Fluxo principal da retencao."""
    started = time.monotonic()
    memoria_dir = Path(args.memoria_dir)
    db_path = memoria_dir / DB_NAME

    if not memoria_dir.is_dir():
        raise _Fatal(EXIT_NO_MEMORIA,
                     f"{memoria_dir} nao existe; rode scripts.init_db primeiro")

    priorities = _load_priorities(Path(args.config_dir))
    raw_days = (args.retention_days if args.retention_days is not None
                else _retention_setting(priorities, "retention_days_raw",
                                        "raw_days", DEFAULT_RAW_DAYS))
    windows_days = _retention_setting(priorities, "retention_windows_days",
                                      "windows_days", 0)
    daily_days = _retention_setting(priorities, "retention_daily_days",
                                    "daily_days", 0)
    weekly_days = _retention_setting(priorities, "retention_weekly_days",
                                     "weekly_days", 0)

    if raw_days < 0:
        raise _Fatal(EXIT_USAGE, f"--retention-days nao pode ser negativo ({raw_days})")
    if args.dry_run:
        logger.info("dry-run: nada sera' apagado")

    counts = {"raw_files_removed": 0, "raw_files_truncated": 0,
              "windows_removed": 0, "daily_removed": 0, "weekly_removed": 0}

    if raw_days == 0:
        logger.info("retention_days_raw=0; retencao de raw desativada")
    else:
        # NAO usar MemoryStore.init() aqui: ele cria o DB quando falta e o
        # reconstroi quando esta' corrompido. Com o indice zerado, todo raw
        # antigo pareceria "sem referencia" e seria apagado -- exatamente o
        # oposto do que a retencao deve fazer. Sem DB confiavel, aborta.
        _verify_db(db_path)

        cutoff = (datetime.datetime.utcnow().date()
                  - datetime.timedelta(days=raw_days))
        db = _connect(db_path)
        try:
            for day_dir in _raw_day_dirs(memoria_dir, cutoff):
                for path in sorted(day_dir.glob("device_*.jsonl")):
                    outcome = _process_raw_file(path, memoria_dir, db,
                                                dry_run=args.dry_run)
                    if outcome == "removed":
                        counts["raw_files_removed"] += 1
                    elif outcome == "truncated":
                        counts["raw_files_truncated"] += 1
        finally:
            db.close()

    today = datetime.datetime.utcnow().date()
    for name, days, key in (("windows", windows_days, "windows_removed"),
                            ("daily", daily_days, "daily_removed")):
        if days <= 0:
            logger.debug("%s: retencao desativada (permanente)", name)
            continue
        cutoff = today - datetime.timedelta(days=days)
        counts[key] = _prune_by_mtime(memoria_dir / name, cutoff, "*.json",
                                      dry_run=args.dry_run)

    if weekly_days > 0:
        cutoff = today - datetime.timedelta(days=weekly_days)
        counts["weekly_removed"] = _prune_weeks(memoria_dir / "weekly", cutoff,
                                               dry_run=args.dry_run)
    else:
        logger.debug("weekly: retencao desativada (permanente)")

    summary = {"retention_days_raw": raw_days, **counts,
               "dry_run": args.dry_run,
               "total_time_s": round(time.monotonic() - started, 3)}
    _print_summary(summary)

    if not args.dry_run and db_path.is_file():
        _log_maintenance(db_path, summary)
    return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    """Entrypoint; devolve o exit code do contrato."""
    logging.basicConfig(level=logging.INFO, format=LOG_FORMAT, force=True)
    try:
        args = _parse_args(argv)
        if args.verbose:
            logging.getLogger().setLevel(logging.DEBUG)
        return _run(args)
    except _Fatal as exc:
        logger.error("%s", exc.message)
        logger.debug("traceback", exc_info=True)
        return exc.code
    except KeyboardInterrupt:
        logger.warning("interrompido pelo usuario")
        return EXIT_USAGE
    except Exception as exc:
        if logger.isEnabledFor(logging.DEBUG):
            logger.exception("erro inesperado: %s", exc)
        else:
            logger.error("erro inesperado: %s (use --verbose para o traceback)", exc)
        return EXIT_USAGE


if __name__ == "__main__":
    sys.exit(main())
