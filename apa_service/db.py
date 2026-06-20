"""AIPA — SQLite store for the European Parliament Open Data corpus.

A standalone, rebuildable structured store sourced only from the official EP
Open Data API (MEPs, roll-call votes, plenary speeches, legislative procedures).
Search and behaviour analysis are two views over the same store; it depends on
nothing external. The SQLite DB is a disposable derived index, rebuilt from the API.
"""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path

DEFAULT_DB_PATH = os.getenv(
    "APA_DB_PATH",
    str(Path(__file__).resolve().parent / "index" / "apa.db"),
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS meps (
    id              TEXT PRIMARY KEY,
    full_name       TEXT,
    first_name      TEXT,
    last_name       TEXT,
    country         TEXT,
    country_code    TEXT,
    group_label     TEXT,
    group_code      TEXT,
    national_group  TEXT,
    email           TEXT,
    twitter         TEXT,
    website         TEXT,
    birth_date      TEXT,
    birth_place     TEXT,
    term            TEXT,
    metadata_json   TEXT,
    path            TEXT,
    citation        TEXT,
    indexed_at      TEXT
);

CREATE TABLE IF NOT EXISTS votes (
    id                  TEXT PRIMARY KEY,
    is_main             INTEGER,
    timestamp           TEXT,
    date                TEXT,
    title               TEXT,
    description         TEXT,
    reference           TEXT,
    result              TEXT,
    procedure_type      TEXT,
    procedure_reference TEXT,
    snippet             TEXT,
    topics_json         TEXT,
    oeil_json           TEXT,
    committees_json     TEXT,
    geo_json            TEXT,
    total_for           INTEGER,
    total_against       INTEGER,
    total_abstention    INTEGER,
    total_dnv           INTEGER,
    source_url          TEXT,
    path                TEXT,
    citation            TEXT,
    indexed_at          TEXT,
    -- Official EP Open Data fields (10th term):
    meeting_id          TEXT,
    decision_method     TEXT,
    is_rollcall         INTEGER,
    total_attendees     INTEGER
);

-- Plenary speeches (metadata now; verbatim text is a later enrichment).
CREATE TABLE IF NOT EXISTS speeches (
    id          TEXT PRIMARY KEY,
    meeting_id  TEXT,
    date        TEXT,
    mep_id      TEXT,
    title       TEXT,
    text        TEXT,
    agenda_item TEXT,           -- "YYYY-MM-DD#<item>" — links a speech to a procedure debate
    citation    TEXT,
    indexed_at  TEXT
);
CREATE INDEX IF NOT EXISTS idx_speeches_mep ON speeches(mep_id);
CREATE INDEX IF NOT EXISTS idx_speeches_date ON speeches(date);

-- One row per MEP per vote: the substrate for behaviour analysis.
CREATE TABLE IF NOT EXISTS vote_rows (
    vote_id       TEXT NOT NULL,
    mep_id        TEXT NOT NULL,
    position      TEXT,
    group_code    TEXT,
    country_code  TEXT,
    PRIMARY KEY (vote_id, mep_id)
);
CREATE INDEX IF NOT EXISTS idx_vote_rows_mep   ON vote_rows(mep_id);
CREATE INDEX IF NOT EXISTS idx_vote_rows_group ON vote_rows(group_code);
CREATE INDEX IF NOT EXISTS idx_vote_rows_vote  ON vote_rows(vote_id);

-- Per-group aggregate as reported by the source (FOR/AGAINST/ABSTENTION/DID_NOT_VOTE).
CREATE TABLE IF NOT EXISTS vote_group_stats (
    vote_id       TEXT NOT NULL,
    group_code    TEXT NOT NULL,
    group_label   TEXT,
    for_count     INTEGER,
    against_count INTEGER,
    abstention    INTEGER,
    did_not_vote  INTEGER,
    PRIMARY KEY (vote_id, group_code)
);

CREATE INDEX IF NOT EXISTS idx_votes_date ON votes(date);

-- Standalone FTS (no external-content rowid coupling — vote ids are TEXT).
CREATE VIRTUAL TABLE IF NOT EXISTS votes_fts USING fts5(
    vote_id UNINDEXED, title, description, snippet, reference
);
CREATE VIRTUAL TABLE IF NOT EXISTS meps_fts USING fts5(
    mep_id UNINDEXED, full_name, country, group_label, national_group
);
CREATE VIRTUAL TABLE IF NOT EXISTS speeches_fts USING fts5(
    speech_id UNINDEXED, title, text
);

-- Bookkeeping for incremental fetch / provenance (Stage 2 uses this).
-- Legislative procedures (Observatory / OEIL equivalent) from official Open Data.
CREATE TABLE IF NOT EXISTS procedures (
    reference     TEXT PRIMARY KEY,   -- 2024/0258(COD)
    process_id    TEXT,               -- 2024-0258
    title         TEXT,
    process_type  TEXT,               -- COD / RSP / NLE / CNS / INI ...
    current_stage TEXT,
    n_events      INTEGER,
    document_refs TEXT,               -- JSON list of document ids
    participation TEXT,               -- JSON (rapporteurs / players, raw)
    citation      TEXT,
    first_seen_at TEXT,
    last_seen_at  TEXT
);
CREATE TABLE IF NOT EXISTS procedure_events (
    reference     TEXT NOT NULL,
    event_id      TEXT NOT NULL,
    date          TEXT,
    activity_type TEXT,
    stage         TEXT,
    PRIMARY KEY (reference, event_id)
);
CREATE INDEX IF NOT EXISTS idx_proc_events_ref ON procedure_events(reference);
CREATE TABLE IF NOT EXISTS procedure_documents (
    reference TEXT NOT NULL,
    doc_id    TEXT NOT NULL,
    doc_type  TEXT,
    title     TEXT,
    PRIMARY KEY (reference, doc_id)
);
CREATE INDEX IF NOT EXISTS idx_proc_docs_ref ON procedure_documents(reference);
CREATE VIRTUAL TABLE IF NOT EXISTS procedures_fts USING fts5(reference UNINDEXED, title, process_type);

CREATE TABLE IF NOT EXISTS ingest_state (
    key        TEXT PRIMARY KEY,
    value      TEXT,
    updated_at TEXT
);

-- Job log for ingest/refresh runs (survives --rebuild on purpose: it is history).
CREATE TABLE IF NOT EXISTS apa_sync_runs (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    job_type      TEXT,
    status        TEXT,
    started_at    TEXT,
    completed_at  TEXT,
    from_date     TEXT,
    to_date       TEXT,
    counts_json   TEXT,
    error         TEXT
);
CREATE INDEX IF NOT EXISTS idx_sync_runs_started ON apa_sync_runs(started_at DESC);

-- EuroVoc thesaurus labels (concept_id -> human label), loaded once via
-- load_eurovoc.py. Reference data: survives --rebuild (expensive to re-fetch).
CREATE TABLE IF NOT EXISTS eurovoc_terms (
    concept_id TEXT NOT NULL,
    label      TEXT,
    lang       TEXT DEFAULT 'en',
    updated_at TEXT,
    PRIMARY KEY (concept_id, lang)
);
"""

DROP_FOR_REBUILD = [
    "DROP TABLE IF EXISTS meps",
    "DROP TABLE IF EXISTS votes",
    "DROP TABLE IF EXISTS vote_rows",
    "DROP TABLE IF EXISTS vote_group_stats",
    "DROP TABLE IF EXISTS speeches",
    "DROP TABLE IF EXISTS votes_fts",
    "DROP TABLE IF EXISTS meps_fts",
    "DROP TABLE IF EXISTS speeches_fts",
    "DROP TABLE IF EXISTS procedures",
    "DROP TABLE IF EXISTS procedure_events",
    "DROP TABLE IF EXISTS procedure_documents",
    "DROP TABLE IF EXISTS procedures_fts",
    "DROP TABLE IF EXISTS ingest_state",
]


def connect(db_path: str | None = None) -> sqlite3.Connection:
    path = db_path or DEFAULT_DB_PATH
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _ensure_column(conn: sqlite3.Connection, table: str, column: str, decl: str) -> None:
    """Additive migration: add a column to an existing table if it is missing."""
    cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
    if cols and column not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")


def init_db(conn: sqlite3.Connection, *, rebuild: bool = False) -> None:
    if rebuild:
        for stmt in DROP_FOR_REBUILD:
            conn.execute(stmt)
    conn.executescript(SCHEMA)
    # Lightweight additive migrations for existing databases (no data loss).
    _ensure_column(conn, "speeches", "agenda_item", "TEXT")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_speeches_agenda ON speeches(agenda_item)")
    conn.commit()
