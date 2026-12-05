-- sessions.db — índice derivado de /memoria
-- Reconstruível a partir de raw/, windows/, daily/, weekly/
-- SQLite 3.x (stdlib Python ≥ 3.8 tem FTS5 embutido)

PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA foreign_keys = ON;
PRAGMA temp_store = MEMORY;

-- ============================================================
-- Tabelas
-- ============================================================

CREATE TABLE IF NOT EXISTS devices (
    device_id     TEXT PRIMARY KEY,
    display_name  TEXT NOT NULL,
    first_seen_ts TEXT NOT NULL,
    last_seen_ts  TEXT NOT NULL,
    enabled       INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS windows (
    window_id        TEXT PRIMARY KEY,
    device_id        TEXT NOT NULL REFERENCES devices(device_id),
    user_id          TEXT NOT NULL DEFAULT '__anon__',
    started_ts       TEXT NOT NULL,
    ended_ts         TEXT NOT NULL,
    turn_count       INTEGER NOT NULL,
    truncated_turns  INTEGER NOT NULL DEFAULT 0,
    summary_file     TEXT NOT NULL,
    summary_tokens   INTEGER NOT NULL,
    raw_refs         TEXT NOT NULL,
    end_reason       TEXT NOT NULL
                     CHECK(end_reason IN ('silence','goodbye','timeout','error')),
    model_name       TEXT NOT NULL,
    gpu_index        INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS daily_summaries (
    day              TEXT NOT NULL,
    device_id        TEXT NOT NULL REFERENCES devices(device_id),
    user_id          TEXT NOT NULL DEFAULT '__anon__',
    summary_file     TEXT NOT NULL,
    summary_tokens   INTEGER NOT NULL,
    facts_count      INTEGER NOT NULL,
    generated_ts     TEXT NOT NULL,
    model_name       TEXT NOT NULL,
    PRIMARY KEY (day, device_id, user_id)
);

CREATE TABLE IF NOT EXISTS weekly_summaries (
    week             TEXT NOT NULL,
    device_id        TEXT NOT NULL REFERENCES devices(device_id),
    user_id          TEXT NOT NULL DEFAULT '__anon__',
    summary_file     TEXT NOT NULL,
    summary_tokens   INTEGER NOT NULL,
    days_covered     INTEGER NOT NULL,
    generated_ts     TEXT NOT NULL,
    PRIMARY KEY (week, device_id, user_id)
);

CREATE TABLE IF NOT EXISTS facts (
    fact_id          INTEGER PRIMARY KEY AUTOINCREMENT,
    device_id        TEXT NOT NULL REFERENCES devices(device_id),
    user_id          TEXT NOT NULL DEFAULT '__anon__',
    entity           TEXT NOT NULL,
    attribute        TEXT NOT NULL,
    value            TEXT NOT NULL,
    valid_from_ts    TEXT NOT NULL,
    valid_to_ts      TEXT,
    confidence       REAL NOT NULL CHECK(confidence BETWEEN 0 AND 1),
    source_day       TEXT NOT NULL,
    source_window    TEXT,
    superseded_by    INTEGER REFERENCES facts(fact_id)
);

CREATE TABLE IF NOT EXISTS maintenance_log (
    event_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          TEXT NOT NULL,
    event_type  TEXT NOT NULL
                CHECK(event_type IN ('rebuild','retention','forget','summarize_failed')),
    details     TEXT NOT NULL
);

-- ============================================================
-- Índices
-- ============================================================

CREATE INDEX IF NOT EXISTS idx_windows_device_ts
    ON windows(device_id, started_ts DESC);

CREATE INDEX IF NOT EXISTS idx_windows_user_ts
    ON windows(user_id, started_ts DESC);

CREATE INDEX IF NOT EXISTS idx_daily_device_day
    ON daily_summaries(device_id, day DESC);

CREATE INDEX IF NOT EXISTS idx_weekly_device_week
    ON weekly_summaries(device_id, week DESC);

CREATE INDEX IF NOT EXISTS idx_facts_entity
    ON facts(entity, attribute, valid_from_ts DESC);

CREATE INDEX IF NOT EXISTS idx_facts_device
    ON facts(device_id, valid_from_ts DESC);

CREATE INDEX IF NOT EXISTS idx_facts_valid
    ON facts(device_id, valid_to_ts) WHERE valid_to_ts IS NULL;

-- ============================================================
-- FTS5 (busca textual unificada)
-- ============================================================

CREATE VIRTUAL TABLE IF NOT EXISTS search_index USING fts5(
    source_type,
    source_id,
    device_id,
    user_id,
    content,
    tokenize = 'unicode61 remove_diacritics 2'
);