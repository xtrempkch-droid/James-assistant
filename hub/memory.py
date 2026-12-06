"""Primitivas de memoria de duas frentes (GDS secao 9 e Apendice A).

Cuida so do armazenamento: cria ``/memoria``, aplica o DDL, grava turnos brutos
em JSONL append-only, persiste resumos com escrita atomica e indexacao FTS5,
resolve conflito de fatos, busca e apaga. Nao sintetiza resumo, nao consolida
dia, nao aplica retencao e nao serve HTTP.

O raw e a fonte da verdade; ``sessions.db`` e derivado e sempre reconstruivel
com ``rebuild_from_jsons``.
"""

from __future__ import annotations

import datetime
import json
import logging
import os
import shutil
import sqlite3
import threading
from pathlib import Path

from hub import schema as schema_mod

logger = logging.getLogger(__name__)

_DEFAULT_SCHEMA_DIR = "doc/schemas"
_DB_NAME = "sessions.db"
_SUBDIRS = ("raw", "windows", "daily", "weekly")

_WINDOW_SQL = (
    "INSERT OR REPLACE INTO windows (window_id, device_id, user_id, started_ts,"
    " ended_ts, turn_count, truncated_turns, summary_file, summary_tokens, raw_refs,"
    " end_reason, model_name, gpu_index) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)
_DAILY_SQL = (
    "INSERT OR REPLACE INTO daily_summaries (day, device_id, user_id, summary_file,"
    " summary_tokens, facts_count, generated_ts, model_name) VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
)
_WEEKLY_SQL = (
    "INSERT OR REPLACE INTO weekly_summaries (week, device_id, user_id, summary_file,"
    " summary_tokens, days_covered, generated_ts) VALUES (?, ?, ?, ?, ?, ?, ?)"
)
_DEVICE_SQL = (
    "INSERT INTO devices (device_id, display_name, first_seen_ts, last_seen_ts, enabled)"
    " VALUES (?, ?, ?, ?, 1)"
    " ON CONFLICT(device_id) DO UPDATE SET last_seen_ts = excluded.last_seen_ts"
)


def _utcnow_iso() -> str:
    """Agora em UTC, ``YYYY-MM-DDTHH:MM:SSZ`` (sem microssegundos nem offset)."""
    return datetime.datetime.utcnow().isoformat(timespec="seconds") + "Z"


def _parse_day(value: str) -> datetime.date:
    """Converte ``YYYY-MM-DD`` em ``date``, com erro legivel."""
    try:
        return datetime.date.fromisoformat(value)
    except ValueError:
        raise ValueError(f"data invalida: {value!r} (esperado YYYY-MM-DD)") from None


def _week_bounds(week: str) -> tuple[datetime.date, datetime.date]:
    """Segunda e domingo (ISO) da semana ``YYYY-Www``."""
    try:
        year, number = week.split("-W")
        return (datetime.date.fromisocalendar(int(year), int(number), 1),
                datetime.date.fromisocalendar(int(year), int(number), 7))
    except (ValueError, AttributeError):
        raise ValueError(f"semana invalida: {week!r} (esperado YYYY-Www)") from None


def _iter_days(start: datetime.date, end: datetime.date):
    """Itera dia a dia de ``start`` a ``end``, inclusivos."""
    current = start
    while current <= end:
        yield current
        current += datetime.timedelta(days=1)


class _DatabaseCorrupt(RuntimeError):
    """DB ilegivel (nao e um banco SQLite valido); dispara rebuild no ``init``."""


class MemoryStore:
    """Capa de persistencia sobre ``/memoria`` e ``sessions.db``.

    Conexao SQLite aberta (``check_same_thread=False``), escritas serializadas
    por ``RLock`` e WAL para leituras concorrentes. ``fsync_raw=True`` custa
    ~10 ms por turno em HD mecanico e garante o raw contra queda de energia.
    """

    def __init__(self, memoria_dir: str, schema_dir: str | None = None,
                 fsync_raw: bool = True) -> None:
        """Guarda a configuracao; nada e criado antes de ``init()``."""
        self._memoria = Path(memoria_dir)
        self._schema_dir = Path(schema_dir or _DEFAULT_SCHEMA_DIR)
        self._fsync_raw = bool(fsync_raw)
        self._db_path = self._memoria / _DB_NAME
        self._conn: sqlite3.Connection | None = None
        self._lock = threading.RLock()
        self._schemas: dict[str, dict] = {}
        self._fts5_available = False

    # -- ciclo de vida -----------------------------------------------------

    def init(self) -> None:
        """Cria a arvore, abre o DB, aplica o DDL e verifica FTS5/integridade.

        Idempotente. DB ilegivel e reconstruido dos JSONs; se a reconstrucao
        falhar, levanta ``RuntimeError`` (o Hub nao sobe degradado).
        """
        try:
            self._memoria.mkdir(parents=True, exist_ok=True)
            for name in _SUBDIRS:
                (self._memoria / name).mkdir(exist_ok=True)
        except OSError as exc:
            raise RuntimeError(f"sem permissao para preparar {self._memoria}: {exc}") from None

        self._load_schemas()
        try:
            self._connect()
            self._apply_schema()
        except _DatabaseCorrupt as exc:
            logger.error("sessions.db ilegivel (%s); reconstruindo", exc)
            self.rebuild_from_jsons()
            logger.info("memoria inicializada em %s (db=%s)", self._memoria, self._db_path)
            return

        self._check_fts5()
        ok, message = self.integrity_check()
        if not ok:
            logger.error("sessions.db corrompido (%s); reconstruindo", message)
            self.rebuild_from_jsons()

        logger.info("memoria inicializada em %s (db=%s)", self._memoria, self._db_path)

    def close(self) -> None:
        """Fecha a conexao SQLite, se aberta."""
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.commit()
                    self._conn.close()
                finally:
                    self._conn = None
                    logger.debug("conexao com %s encerrada", self._db_path)

    def _load_schemas(self) -> None:
        """Carrega os tres JSON Schemas de resumo uma unica vez."""
        for name in ("window_summary", "daily_summary", "weekly_summary"):
            path = self._schema_dir / f"{name}.schema.json"
            try:
                self._schemas[name] = json.loads(path.read_text(encoding="utf-8"))
            except OSError as exc:
                raise RuntimeError(f"schema ausente {path}: {exc}") from None
            except json.JSONDecodeError as exc:
                raise RuntimeError(f"schema invalido {path}: {exc}") from None

    def _connect(self) -> None:
        """Abre a conexao e aplica os PRAGMAs."""
        if self._conn is not None:
            return
        try:
            self._conn = sqlite3.connect(str(self._db_path), check_same_thread=False)
            self._conn.row_factory = sqlite3.Row
            for pragma in ("journal_mode = WAL", "synchronous = NORMAL",
                           "foreign_keys = ON", "temp_store = MEMORY"):
                self._conn.execute(f"PRAGMA {pragma}")
        except sqlite3.DatabaseError as exc:
            self._conn = None
            raise _DatabaseCorrupt(f"{self._db_path}: {exc}") from None
        except sqlite3.Error as exc:
            self._conn = None
            raise RuntimeError(f"nao foi possivel abrir {self._db_path}: {exc}") from None

    def _apply_schema(self) -> None:
        """Executa ``sessions.sql`` (todo ``CREATE`` e ``IF NOT EXISTS``)."""
        ddl_path = self._schema_dir / "sessions.sql"
        try:
            ddl = ddl_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise RuntimeError(f"DDL ausente {ddl_path}: {exc}") from None
        try:
            self._db().executescript(ddl)
            self._db().commit()
        except sqlite3.DatabaseError as exc:
            raise _DatabaseCorrupt(f"falha ao aplicar {ddl_path}: {exc}") from None
        except sqlite3.Error as exc:
            raise RuntimeError(f"falha ao aplicar {ddl_path}: {exc}") from None

    def _check_fts5(self) -> None:
        """Confirma que a build do SQLite traz FTS5."""
        try:
            self._db().execute("CREATE VIRTUAL TABLE IF NOT EXISTS _fts5_probe USING fts5(x)")
            self._db().execute("DROP TABLE IF EXISTS _fts5_probe")
            self._db().commit()
            self._fts5_available = True
        except sqlite3.Error as exc:
            raise RuntimeError(
                "SQLite sem suporte a FTS5; o Hub precisa de FTS5 para a busca "
                f"de memoria (erro: {exc})") from None

    # -- helpers -----------------------------------------------------------

    def _db(self) -> sqlite3.Connection:
        """Conexao pronta ou ``RuntimeError`` se ``init()`` nao rodou."""
        if self._conn is None:
            raise RuntimeError("MemoryStore.init() nao foi chamado")
        return self._conn

    def _ensure_device(self, device_id: str) -> None:
        """Garante a linha em ``devices`` (as demais tabelas tem FK para ela)."""
        now = _utcnow_iso()
        self._db().execute(_DEVICE_SQL, (device_id, device_id, now, now))

    def _write_json_atomic(self, path: Path, payload: dict) -> str:
        """Grava ``payload`` em ``path`` via ``tmp`` + ``os.replace``."""
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = path.with_name(path.name + ".tmp")
        tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                            encoding="utf-8")
        os.replace(tmp_path, path)
        return str(path.resolve())

    def _validate(self, name: str, data: dict) -> None:
        """Valida ``data`` contra o schema ``name``; ``ValueError`` com a lista."""
        errors = schema_mod.validate_json_schema(data, self._schemas[name])
        if errors:
            raise ValueError(f"{name} invalido: {'; '.join(errors)}")

    def _index(self, source_type: str, source_id: str, device_id: str,
               user_id: str, content: str) -> None:
        """Troca a linha do resumo no ``search_index`` (FTS5)."""
        db = self._db()
        db.execute("DELETE FROM search_index WHERE source_type=? AND source_id=?",
                   (source_type, source_id))
        db.execute(
            "INSERT INTO search_index (source_type, source_id, device_id, user_id, content)"
            " VALUES (?, ?, ?, ?, ?)",
            (source_type, source_id, device_id, user_id, content))

    # -- frente 1: raw -----------------------------------------------------

    def append_raw_turn(self, device_id: str, turn: dict, ts: str | None = None) -> None:
        """Acrescenta um turno em ``raw/YYYY/MM/DD/device_<id>.jsonl``.

        Append-only. Alem de ``text_in``/``text_out``, campos como
        ``window_id``, ``turn_num``, ``speaker``, ``latency_ms``, ``lane`` e
        ``model`` passam direto. Nao precisa de ``init()``: so toca o disco.
        """
        stamp = ts or _utcnow_iso()
        day = stamp[:10]

        line = {"ts": stamp, "device": device_id,
                "window": turn.get("window_id"),
                "turn": turn.get("turn_num", turn.get("turn")),
                "speaker": turn.get("speaker", "__anon__"),
                "text_in": turn.get("text_in", ""),
                "text_out": turn.get("text_out", "")}
        for key in ("audio_hash", "latency_ms", "lane", "model"):
            if key in turn:
                line[key] = turn[key]
        for key, value in turn.items():
            if key not in line and key not in ("window_id", "turn_num", "turn"):
                line[key] = value

        path = self._memoria / "raw" / day.replace("-", "/") / f"device_{device_id}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)

        with self._lock:
            with open(path, "a", encoding="utf-8", newline="\n") as handle:
                handle.write(json.dumps(line, ensure_ascii=False) + "\n")
                handle.flush()
                if self._fsync_raw:
                    os.fsync(handle.fileno())

        logger.debug("raw: turno de %s gravado em %s", device_id, path)

    # -- resumos -----------------------------------------------------------

    def _persist(self, schema_name: str, path: Path, data: dict, store) -> str:
        """Valida, grava o JSON atomicamente, chama ``store`` e faz commit."""
        self._validate(schema_name, data)
        with self._lock:
            absolute = self._write_json_atomic(path, data)
            store(absolute)
            self._db().commit()
        return absolute

    def write_window_summary(self, window_id: str, data: dict) -> str:
        """Valida, grava ``windows/YYYY/MM/DD/window_<id>.json`` e indexa."""
        day = str(data.get("started_ts", ""))[:10]
        path = self._memoria / "windows" / day.replace("-", "/") / f"window_{window_id}.json"
        absolute = self._persist("window_summary", path, data,
                                 lambda f: self._store_window(window_id, data, f))
        logger.info("window summary %s gravado (%d turnos)", window_id, data["turn_count"])
        return absolute

    def _store_window(self, window_id: str, data: dict, summary_file: str) -> None:
        """Insere a janela e seu texto no indice."""
        self._ensure_device(str(data["device_id"]))
        self._db().execute(_WINDOW_SQL, (
            window_id, data["device_id"], data["user_id"], data["started_ts"],
            data["ended_ts"], data["turn_count"], data.get("truncated_turns", 0),
            summary_file, data["summary_tokens"],
            json.dumps(data.get("raw_refs", []), ensure_ascii=False),
            data["end_reason"], data["model_name"], data["gpu_index"]))
        self._index("window", window_id, str(data["device_id"]), str(data["user_id"]),
                    str(data["summary"]))

    def write_daily_summary(self, day: str, device_id: str, user_id: str,
                            data: dict) -> str:
        """Valida, grava ``daily/...``, indexa e resolve conflito de fatos."""
        path = (self._memoria / "daily" / day.replace("-", "/")
                / f"summary_{device_id}_{user_id}.json")
        absolute = self._persist("daily_summary", path, data,
                                 lambda f: self._store_daily(day, device_id, user_id, data, f))
        logger.info("daily summary %s/%s/%s gravado", day, device_id, user_id)
        return absolute

    def _store_daily(self, day: str, device_id: str, user_id: str,
                     data: dict, summary_file: str) -> None:
        """Insere o resumo diario, indexa e aplica os fatos."""
        self._ensure_device(device_id)
        self._db().execute(_DAILY_SQL, (
            day, device_id, user_id, summary_file, data["summary_tokens"],
            len(data.get("facts") or []), data["generated_ts"], data["model_name"]))
        self._index("daily", day, device_id, user_id, str(data["summary"]))
        for fact in data.get("facts") or []:
            self._insert_fact(day, device_id, user_id, fact)

    def _insert_fact(self, day: str, device_id: str, user_id: str, fact: dict) -> None:
        """Insere um fato, fechando os anteriores quando a confianca permite."""
        db = self._db()
        confidence = float(fact["confidence"])
        valid_from = str(fact["valid_from_ts"])

        new_id = db.execute(
            "INSERT INTO facts (device_id, user_id, entity, attribute, value,"
            " valid_from_ts, valid_to_ts, confidence, source_day, source_window)"
            " VALUES (?, ?, ?, ?, ?, ?, NULL, ?, ?, ?)",
            (device_id, user_id, fact["entity"], fact["attribute"], fact["value"],
             valid_from, confidence, day, fact.get("source_window")),
        ).lastrowid

        if confidence < 0.5:
            # Fato de curta duracao: nasce e morre no mesmo instante e nao
            # supersede o anterior (GDS A.5).
            db.execute("UPDATE facts SET valid_to_ts=? WHERE fact_id=?", (valid_from, new_id))
            return

        previous = db.execute(
            "SELECT fact_id FROM facts WHERE device_id=? AND user_id=? AND entity=?"
            " AND attribute=? AND valid_to_ts IS NULL AND fact_id<>?",
            (device_id, user_id, fact["entity"], fact["attribute"], new_id)).fetchall()
        for row in previous:
            db.execute("UPDATE facts SET valid_to_ts=?, superseded_by=? WHERE fact_id=?",
                       (valid_from, new_id, row["fact_id"]))

    def write_weekly_summary(self, week: str, device_id: str, user_id: str,
                             data: dict) -> str:
        """Valida, grava ``weekly/YYYY-Www/...`` e indexa."""
        _week_bounds(week)
        path = self._memoria / "weekly" / week / f"summary_{device_id}_{user_id}.json"
        absolute = self._persist("weekly_summary", path, data,
                                 lambda f: self._store_weekly(week, device_id, user_id, data, f))
        logger.info("weekly summary %s/%s/%s gravado", week, device_id, user_id)
        return absolute

    def _store_weekly(self, week: str, device_id: str, user_id: str,
                      data: dict, summary_file: str) -> None:
        """Insere o rollup semanal e indexa."""
        self._ensure_device(device_id)
        self._db().execute(_WEEKLY_SQL, (
            week, device_id, user_id, summary_file, data["summary_tokens"],
            data["days_covered"], data["generated_ts"]))
        self._index("weekly", week, device_id, user_id, str(data["summary"]))

    # -- busca -------------------------------------------------------------

    def search(self, query: str, device_id: str | None = None,
               user_id: str | None = None, date_from: str | None = None,
               date_to: str | None = None, limit: int = 10) -> list[dict]:
        """Busca full-text nos resumos e devolve os mais relevantes.

        O ``ts`` vem da tabela de origem e o filtro de data e aplicado em
        memoria. Query vazia ou com sintaxe FTS5 invalida devolve ``[]``.
        """
        text = (query or "").strip()
        if not text:
            return []

        escaped = text.replace('"', '""')
        start = _parse_day(date_from) if date_from else None
        end = _parse_day(date_to) if date_to else None
        sources = {
            "window": ("SELECT started_ts FROM windows WHERE window_id=?", 1),
            "daily": ("SELECT generated_ts FROM daily_summaries WHERE day=? AND"
                      " device_id=? AND user_id=?", 3),
            "weekly": ("SELECT generated_ts FROM weekly_summaries WHERE week=? AND"
                       " device_id=? AND user_id=?", 3),
        }
        results: list[dict] = []

        with self._lock:
            db = self._db()
            sql = ("SELECT source_type, source_id, device_id, user_id, content,"
                   " snippet(search_index, 4, '<b>', '</b>', '...', 12) AS snippet,"
                   " bm25(search_index) AS rank"
                   " FROM search_index WHERE search_index MATCH ?")
            params: list[object] = []
            for column, value in (("device_id", device_id), ("user_id", user_id)):
                if value is not None:
                    sql += f" AND {column} = ?"
                    params.append(value)
            sql += " LIMIT ?"

            for match in (escaped, f'"{escaped}"'):
                try:
                    rows = db.execute(sql, [match] + params + [max(limit * 3, limit)])
                    break
                except sqlite3.OperationalError as exc:
                    logger.debug("FTS5 recusou %r: %s", match, exc)
                    rows = []

            for row in rows:
                lookup = sources.get(row["source_type"])
                if lookup is None:
                    continue
                query_sql, arity = lookup
                keys = [row["source_id"]]
                if arity == 3:
                    keys += [row["device_id"], row["user_id"]]
                found = db.execute(query_sql, keys).fetchone()
                ts = "" if found is None else str(found[0])
                if start or end:
                    try:
                        day = datetime.date.fromisoformat(ts[:10]) if ts else None
                    except ValueError:
                        day = None
                    if day is not None and ((start and day < start) or (end and day > end)):
                        continue
                results.append({
                    "source_type": row["source_type"],
                    "source_id": row["source_id"],
                    "device_id": row["device_id"],
                    "user_id": row["user_id"],
                    "content": row["content"],
                    "snippet": row["snippet"],
                    "rank": float(row["rank"]),
                    "ts": ts,
                })

        results.sort(key=lambda item: item["rank"])
        logger.debug("search %r -> %d resultado(s)", text, len(results))
        return results[:max(limit, 0)]

    def get_facts(self, entity: str | None = None, attribute: str | None = None,
                  device_id: str | None = None, user_id: str | None = None,
                  current_only: bool = True, limit: int = 50) -> list[dict]:
        """Consulta a tabela ``facts`` com filtros opcionais."""
        sql = "SELECT * FROM facts WHERE 1=1"
        params: list[object] = []
        if current_only:
            sql += " AND valid_to_ts IS NULL"
        for column, value in (("entity", entity), ("attribute", attribute),
                              ("device_id", device_id), ("user_id", user_id)):
            if value is not None:
                sql += f" AND {column} = ?"
                params.append(value)
        sql += " ORDER BY valid_from_ts DESC LIMIT ?"
        params.append(max(int(limit), 0))
        with self._lock:
            try:
                rows = self._db().execute(sql, params).fetchall()
            except sqlite3.Error as exc:
                logger.debug("consulta de fatos falhou: %s", exc)
                return []
        return [dict(row) for row in rows]

    # -- forget ------------------------------------------------------------

    def forget(self, date_from: str, date_to: str,
               device_id: str | None = None) -> dict:
        """Apaga memoria do periodo em todas as camadas e registra no log.

        Devolve as contagens removidas. Os arquivos sao apagados apos o commit:
        o banco fica consistente mesmo se um ``unlink`` falhar.
        """
        start = _parse_day(date_from)
        end = _parse_day(date_to)
        if end < start:
            raise ValueError(f"periodo invertido: {date_from} > {date_to}")

        db = self._db()
        extra = " AND device_id = ?" if device_id else ""
        params: tuple = (device_id,) if device_id else ()
        counts = {"facts": 0, "daily": 0, "windows": 0, "weekly": 0, "raw_files": 0}
        doomed: list[Path] = []

        with self._lock:
            try:
                db.execute("BEGIN IMMEDIATE")
                counts["facts"] = db.execute(
                    "DELETE FROM facts WHERE source_day BETWEEN ? AND ?" + extra,
                    (date_from, date_to) + params).rowcount

                for row in db.execute(
                        "SELECT day, device_id, user_id FROM daily_summaries"
                        " WHERE day BETWEEN ? AND ?" + extra,
                        (date_from, date_to) + params).fetchall():
                    doomed.append(self._memoria / "daily" / str(row["day"]).replace("-", "/")
                                  / f"summary_{row['device_id']}_{row['user_id']}.json")
                    db.execute("DELETE FROM search_index WHERE source_type='daily'"
                               " AND source_id=?", (row["day"],))
                    counts["daily"] += 1
                db.execute("DELETE FROM daily_summaries WHERE day BETWEEN ? AND ?" + extra,
                           (date_from, date_to) + params)

                for row in db.execute(
                        "SELECT window_id, started_ts FROM windows WHERE"
                        " substr(started_ts,1,10) BETWEEN ? AND ?" + extra,
                        (date_from, date_to) + params).fetchall():
                    doomed.append(self._memoria / "windows"
                                  / str(row["started_ts"])[:10].replace("-", "/")
                                  / f"window_{row['window_id']}.json")
                    db.execute("DELETE FROM search_index WHERE source_type='window'"
                               " AND source_id=?", (row["window_id"],))
                    counts["windows"] += 1
                db.execute("DELETE FROM windows WHERE substr(started_ts,1,10)"
                           " BETWEEN ? AND ?" + extra, (date_from, date_to) + params)

                # Semana que apenas intersecta o periodo tambem sai: o proximo
                # timer a regenera (GDS A.9).
                for row in db.execute(
                        "SELECT week, device_id, user_id FROM weekly_summaries"
                        + (" WHERE device_id = ?" if device_id else ""),
                        params).fetchall():
                    week_start, week_end = _week_bounds(str(row["week"]))
                    if week_end < start or week_start > end:
                        continue
                    doomed.append(self._memoria / "weekly" / str(row["week"])
                                  / f"summary_{row['device_id']}_{row['user_id']}.json")
                    db.execute("DELETE FROM weekly_summaries WHERE week=? AND device_id=?"
                               " AND user_id=?",
                               (row["week"], row["device_id"], row["user_id"]))
                    db.execute("DELETE FROM search_index WHERE source_type='weekly'"
                               " AND source_id=?", (row["week"],))
                    counts["weekly"] += 1

                pattern = f"device_{device_id}.jsonl" if device_id else "device_*.jsonl"
                raw_files: list[Path] = []
                for day in _iter_days(start, end):
                    raw_files.extend(sorted(
                        (self._memoria / "raw" / day.strftime("%Y/%m/%d")).glob(pattern)))
                counts["raw_files"] = len(raw_files)

                db.execute("INSERT INTO maintenance_log (ts, event_type, details)"
                           " VALUES (?, ?, ?)",
                           (_utcnow_iso(), "forget", json.dumps(
                               {"date_from": date_from, "date_to": date_to,
                                "device_id": device_id, "counts": counts},
                               ensure_ascii=False)))
                db.commit()
            except Exception:
                db.rollback()
                logger.error("forget falhou; transacao revertida", exc_info=True)
                raise

            for path in doomed + raw_files:
                try:
                    path.unlink()
                except FileNotFoundError:
                    logger.debug("forget: %s ja nao existia", path)
                except OSError as exc:
                    logger.warning("forget: nao foi possivel apagar %s: %s", path, exc)

        logger.info("forget %s..%s (device=%s): %s", date_from, date_to,
                    device_id or "*", counts)
        return counts

    # -- rebuild -----------------------------------------------------------

    def rebuild_from_jsons(self) -> dict:
        """Reconstroi ``sessions.db`` a partir dos JSONs de ``/memoria``.

        Renomeia o DB antigo para ``sessions.db.corrupt.<ts>``, cria um novo e
        repopula em ordem cronologica. JSON invalido e pulado com ``WARNING``.
        """
        counts = {"windows": 0, "daily": 0, "weekly": 0, "facts": 0, "devices": 0}

        with self._lock:
            self.close()
            if self._db_path.exists():
                stamp = _utcnow_iso().replace(":", "")
                backup = self._db_path.with_name(f"{_DB_NAME}.corrupt.{stamp}")
                try:
                    shutil.move(str(self._db_path), str(backup))
                    for suffix in ("-wal", "-shm"):
                        extra = Path(str(self._db_path) + suffix)
                        if extra.exists():
                            extra.unlink()
                    logger.warning("sessions.db movido para %s", backup)
                except OSError as exc:
                    raise RuntimeError(f"nao foi possivel mover o DB antigo: {exc}") from None

            self._connect()
            self._apply_schema()
            self._check_fts5()
            db = self._db()

            try:
                self._reload_devices(db, counts)
                for path in sorted((self._memoria / "windows").rglob("*.json")):
                    counts["windows"] += self._replay(path, "window")
                for path in sorted((self._memoria / "daily").rglob("*.json"),
                                   key=lambda p: (p.name, str(p))):
                    counts["daily"] += self._replay(path, "daily")
                for path in sorted((self._memoria / "weekly").rglob("*.json")):
                    counts["weekly"] += self._replay(path, "weekly")
                counts["facts"] = db.execute("SELECT COUNT(*) FROM facts").fetchone()[0]

                db.execute("INSERT INTO maintenance_log (ts, event_type, details)"
                           " VALUES (?, ?, ?)",
                           (_utcnow_iso(), "rebuild", json.dumps(counts, ensure_ascii=False)))
                db.commit()
            except sqlite3.Error as exc:
                db.rollback()
                raise RuntimeError(f"rebuild falhou: {exc}") from None

        logger.info("rebuild concluido: %s", counts)
        return counts

    def _reload_devices(self, db: sqlite3.Connection, counts: dict) -> None:
        """Reinsere devices de ``/config/devices.json``, se existir."""
        for candidate in (Path("/config/devices.json"),
                          self._memoria.parent / "config" / "devices.json"):
            try:
                payload = json.loads(candidate.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            devices = payload.get("devices") if isinstance(payload, dict) else None
            if not isinstance(devices, list):
                continue
            now = _utcnow_iso()
            for item in devices:
                if isinstance(item, dict) and item.get("device_id"):
                    db.execute(
                        "INSERT OR REPLACE INTO devices (device_id, display_name,"
                        " first_seen_ts, last_seen_ts, enabled) VALUES (?, ?, ?, ?, ?)",
                        (str(item["device_id"]),
                         str(item.get("display_name") or item["device_id"]),
                         now, now, 1 if item.get("enabled", True) else 0))
                    counts["devices"] += 1
            return
        logger.debug("rebuild: nenhum devices.json legivel; seguindo sem devices")

    def _replay(self, path: Path, kind: str) -> int:
        """Reinsere um resumo JSON no DB. Devolve 1 se inseriu, 0 se pulou."""
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("rebuild: JSON invalido em %s (%s); pulando", path, exc)
            return 0

        if not isinstance(data, dict):
            logger.warning("rebuild: %s nao e objeto; pulando", path)
            return 0
        errors = schema_mod.validate_json_schema(data, self._schemas[f"{kind}_summary"])
        if errors:
            # Arquivo antigo pode violar o schema atual; pular e melhor do que
            # gravar lixo no indice (o raw continua intacto para reprocessar).
            logger.warning("rebuild: %s invalido (%s); pulando", path, errors[0])
            return 0

        try:
            if kind == "window":
                self._store_window(path.stem.removeprefix("window_"), data, str(path))
                return 1
            if kind == "daily":
                self._store_daily(data["day"], str(data["device_id"]),
                                  str(data["user_id"]), data, str(path))
                return 1
            self._store_weekly(data["week"], str(data["device_id"]),
                               str(data["user_id"]), data, str(path))
            return 1
        except (KeyError, TypeError, sqlite3.Error) as exc:
            logger.warning("rebuild: %s em %s (%s); pulando", kind, path, exc)
            return 0

    # -- diagnostico -------------------------------------------------------

    def integrity_check(self) -> tuple[bool, str]:
        """Roda ``PRAGMA integrity_check`` e devolve ``(ok, mensagem)``."""
        with self._lock:
            try:
                rows = self._db().execute("PRAGMA integrity_check").fetchall()
            except sqlite3.Error as exc:
                logger.error("integrity_check falhou: %s", exc)
                return False, str(exc)
        message = "; ".join(str(row[0]) for row in rows) if rows else "sem resultado"
        ok = bool(rows) and str(rows[0][0]).lower() == "ok"
        if not ok:
            logger.error("integrity_check: %s", message)
        return ok, message

    def stats(self) -> dict:
        """Contagens de arquivos e linhas, tamanho do DB e suporte a FTS5."""
        with self._lock:
            db = self._db()
            facts_total = db.execute("SELECT COUNT(*) FROM facts").fetchone()[0]
            facts_current = db.execute(
                "SELECT COUNT(*) FROM facts WHERE valid_to_ts IS NULL").fetchone()[0]

        return {
            "raw_files": sum(1 for _ in (self._memoria / "raw").rglob("*.jsonl")),
            "windows": sum(1 for _ in (self._memoria / "windows").rglob("*.json")),
            "daily": sum(1 for _ in (self._memoria / "daily").rglob("*.json")),
            "weekly": sum(1 for _ in (self._memoria / "weekly").rglob("*.json")),
            "facts_current": int(facts_current),
            "facts_total": int(facts_total),
            "db_size_bytes": self._db_path.stat().st_size if self._db_path.exists() else 0,
            "fts5_available": bool(self._fts5_available),
            "memoria_dir": str(self._memoria),
            "db_path": str(self._db_path),
        }
