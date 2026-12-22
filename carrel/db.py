"""SQLite connection, schema migrations, full-text index and backups."""

import shutil
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

SCHEMA_V1 = """
CREATE TABLE items (
    id INTEGER PRIMARY KEY,
    title TEXT NOT NULL DEFAULT '',
    doc_type TEXT NOT NULL DEFAULT '',
    date TEXT NOT NULL DEFAULT '',
    creator TEXT NOT NULL DEFAULT '',
    recipient TEXT NOT NULL DEFAULT '',
    publisher TEXT NOT NULL DEFAULT '',
    archive TEXT NOT NULL DEFAULT '',
    collection TEXT NOT NULL DEFAULT '',
    box TEXT NOT NULL DEFAULT '',
    folder TEXT NOT NULL DEFAULT '',
    extra TEXT NOT NULL DEFAULT '{}',
    summary TEXT NOT NULL DEFAULT '',
    transcribed INTEGER NOT NULL DEFAULT 0,
    processed INTEGER NOT NULL DEFAULT 0,
    gemini_fields TEXT NOT NULL DEFAULT '[]',
    vault_filename TEXT,
    vault_fingerprint TEXT,
    vault_conflict INTEGER NOT NULL DEFAULT 0,
    import_key TEXT UNIQUE,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE pages (
    id INTEGER PRIMARY KEY,
    item_id INTEGER NOT NULL REFERENCES items ON DELETE CASCADE,
    position INTEGER NOT NULL,
    path TEXT NOT NULL,
    mimetype TEXT NOT NULL DEFAULT '',
    pdf_page INTEGER NOT NULL DEFAULT 0,
    width INTEGER,
    height INTEGER,
    angle REAL NOT NULL DEFAULT 0,
    crop_x INTEGER, crop_y INTEGER, crop_w INTEGER, crop_h INTEGER
);
CREATE INDEX pages_item ON pages (item_id, position);
CREATE TABLE prompts (
    id INTEGER PRIMARY KEY,
    sha256 TEXT NOT NULL UNIQUE,
    text TEXT NOT NULL,
    first_used_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE transcriptions (
    id INTEGER PRIMARY KEY,
    item_id INTEGER NOT NULL REFERENCES items ON DELETE CASCADE,
    text TEXT NOT NULL,
    origin TEXT NOT NULL CHECK (origin IN ('gemini', 'tropy', 'user')),
    page_models TEXT NOT NULL DEFAULT '[]',
    prompt_id INTEGER REFERENCES prompts,
    metadata_model TEXT NOT NULL DEFAULT '',
    metadata_prompt_id INTEGER REFERENCES prompts,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cost REAL,
    pipeline_version TEXT NOT NULL DEFAULT '',
    reviewed INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX transcriptions_item ON transcriptions (item_id, id);
CREATE TABLE notes (
    id INTEGER PRIMARY KEY,
    item_id INTEGER NOT NULL REFERENCES items ON DELETE CASCADE,
    text TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX notes_item ON notes (item_id, id);
CREATE TABLE entities (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('person', 'organization', 'place', 'theme')),
    name TEXT NOT NULL,
    aliases TEXT NOT NULL DEFAULT '[]',
    UNIQUE (kind, name)
);
CREATE TABLE item_entities (
    item_id INTEGER NOT NULL REFERENCES items ON DELETE CASCADE,
    entity_id INTEGER NOT NULL REFERENCES entities ON DELETE CASCADE,
    origin TEXT NOT NULL CHECK (origin IN ('tropy', 'gemini', 'user')),
    accepted INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (item_id, entity_id)
);
CREATE TABLE tags (
    item_id INTEGER NOT NULL REFERENCES items ON DELETE CASCADE,
    tag TEXT NOT NULL,
    PRIMARY KEY (item_id, tag)
);
CREATE TABLE jobs (
    id INTEGER PRIMARY KEY,
    item_id INTEGER NOT NULL REFERENCES items ON DELETE CASCADE,
    kind TEXT NOT NULL DEFAULT 'transcribe',
    status TEXT NOT NULL DEFAULT 'queued' CHECK (status IN ('queued', 'running', 'done', 'failed')),
    error TEXT NOT NULL DEFAULT '',
    cost REAL NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    finished_at TEXT
);
CREATE INDEX jobs_status ON jobs (status, id);
CREATE VIRTUAL TABLE search USING fts5(title, creator, collection, folder, transcription, notes);
"""

SCHEMA_V2 = "ALTER TABLE pages ADD COLUMN missing INTEGER NOT NULL DEFAULT 0;"

SCHEMA_V3 = """
ALTER TABLE pages ADD COLUMN checksum TEXT NOT NULL DEFAULT '';
ALTER TABLE pages ADD COLUMN size INTEGER;
"""

# Page within the source (a newspaper page, or a page of a report); shown in the location line.
SCHEMA_V4 = "ALTER TABLE items ADD COLUMN page TEXT NOT NULL DEFAULT '';"

# A region cut from a whole page into an article item points back at that page.
SCHEMA_V5 = "ALTER TABLE pages ADD COLUMN source_page_id INTEGER REFERENCES pages ON DELETE SET NULL;"

# Items kept in the workbench but never sent for transcription; and deleted items, remembered so
# a re-import (by import key, or a newspaper file's checksum) doesn't bring them back.
SCHEMA_V6 = """
ALTER TABLE items ADD COLUMN no_transcribe INTEGER NOT NULL DEFAULT 0;
CREATE TABLE deleted_items (
    id INTEGER PRIMARY KEY,
    title TEXT NOT NULL DEFAULT '',
    import_key TEXT,
    checksums TEXT NOT NULL DEFAULT '[]',
    deleted_at TEXT NOT NULL DEFAULT (datetime('now'))
);
"""

# Links looked up by entity (counts per entity, merges, deletes) were a full scan per entity.
SCHEMA_V7 = "CREATE INDEX item_entities_entity ON item_entities (entity_id, accepted);"

# Each job runs with the model picked for it ('' = gemini.DEFAULT_MODEL), on every page or only
# the pages a model declined.
SCHEMA_V8 = """
ALTER TABLE jobs ADD COLUMN model TEXT NOT NULL DEFAULT '';
ALTER TABLE jobs ADD COLUMN only_declined INTEGER NOT NULL DEFAULT 0;
"""

# A page marked skip (a folder cover, a blank back) stays in the item but is never sent to a model.
SCHEMA_V9 = "ALTER TABLE pages ADD COLUMN skip INTEGER NOT NULL DEFAULT 0;"

# Topic model runs (carrel topics): settings and results as JSON, dated, never overwritten.
SCHEMA_V10 = """
CREATE TABLE topic_runs (
    id INTEGER PRIMARY KEY,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    settings TEXT NOT NULL,
    result TEXT NOT NULL
);
"""

# Leads: Jason's analysis notes (read from Obsidian) and meaning vectors for them and for
# transcription passages, so the item page can suggest notes as themes; and dismissed suggestions.
SCHEMA_V11 = """
CREATE TABLE analysis_notes (
    title TEXT PRIMARY KEY,
    path TEXT NOT NULL,
    text TEXT NOT NULL,
    hash TEXT NOT NULL,
    embedding BLOB,
    embedded_hash TEXT,
    vector BLOB
);
CREATE TABLE passage_vectors (
    item_id INTEGER NOT NULL REFERENCES items ON DELETE CASCADE,
    version_id INTEGER NOT NULL,
    n INTEGER NOT NULL,
    text TEXT NOT NULL,
    embedding BLOB NOT NULL,
    PRIMARY KEY (item_id, n)
);
CREATE TABLE lead_dismissals (
    item_id INTEGER NOT NULL REFERENCES items ON DELETE CASCADE,
    title TEXT NOT NULL,
    PRIMARY KEY (item_id, title)
);
"""

# Which transcription paragraph (by its ^block id) an applied Leads note matched, so the item page
# can offer the embed for that note.
SCHEMA_V12 = """
CREATE TABLE lead_anchors (
    item_id INTEGER NOT NULL REFERENCES items ON DELETE CASCADE,
    title TEXT NOT NULL,
    block_id TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (item_id, title)
);
"""

# Places geocoded against GeoNames (places.py): only confident matches are stored; geo_how says how.
SCHEMA_V13 = """
ALTER TABLE entities ADD COLUMN lat REAL;
ALTER TABLE entities ADD COLUMN lon REAL;
ALTER TABLE entities ADD COLUMN geonameid TEXT NOT NULL DEFAULT '';
ALTER TABLE entities ADD COLUMN geo_name TEXT NOT NULL DEFAULT '';
ALTER TABLE entities ADD COLUMN geo_how TEXT NOT NULL DEFAULT '';
"""

# Each `carrel leads` run that embedded something, with its estimated cost. Runs before this table
# weren't recorded, so one row estimates them from the text stored then (chars / 4 tokens at
# $0.15 per million, leads.PRICE_PER_MILLION_TOKENS).
SCHEMA_V14 = """
CREATE TABLE embedding_runs (
    id INTEGER PRIMARY KEY,
    at TEXT NOT NULL DEFAULT (datetime('now')),
    notes_embedded INTEGER NOT NULL DEFAULT 0,
    items_embedded INTEGER NOT NULL DEFAULT 0,
    chars INTEGER NOT NULL DEFAULT 0,
    estimated_cost REAL NOT NULL DEFAULT 0,
    backfill INTEGER NOT NULL DEFAULT 0
);
INSERT INTO embedding_runs (notes_embedded, items_embedded, chars, estimated_cost, backfill)
SELECT n, i, c, c / 4.0 / 1000000 * 0.15, 1 FROM (
    SELECT (SELECT count(*) FROM analysis_notes WHERE embedding IS NOT NULL) AS n,
           (SELECT count(DISTINCT item_id) FROM passage_vectors) AS i,
           (SELECT coalesce(sum(length(title) + 1 + min(length(text), 8000)), 0) FROM analysis_notes WHERE embedding IS NOT NULL)
         + (SELECT coalesce(sum(length(text)), 0) FROM passage_vectors) AS c)
WHERE c > 0;
"""

# Transcriptions can come from a scan's own OCR text layer (Internet Archive periodicals, archive.py):
# origin 'ocr'. SQLite can't change a CHECK in place, so the table is rebuilt with the same rows and ids.
SCHEMA_V15 = """
CREATE TABLE transcriptions_v15 (
    id INTEGER PRIMARY KEY,
    item_id INTEGER NOT NULL REFERENCES items ON DELETE CASCADE,
    text TEXT NOT NULL,
    origin TEXT NOT NULL CHECK (origin IN ('gemini', 'tropy', 'user', 'ocr')),
    page_models TEXT NOT NULL DEFAULT '[]',
    prompt_id INTEGER REFERENCES prompts,
    metadata_model TEXT NOT NULL DEFAULT '',
    metadata_prompt_id INTEGER REFERENCES prompts,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cost REAL,
    pipeline_version TEXT NOT NULL DEFAULT '',
    reviewed INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
INSERT INTO transcriptions_v15 SELECT * FROM transcriptions;
DROP TABLE transcriptions;
ALTER TABLE transcriptions_v15 RENAME TO transcriptions;
CREATE INDEX transcriptions_item ON transcriptions (item_id, id);
"""

# Highlights (issue #29): a quote in a transcription filed under a theme, with an optional note. The
# paragraph holding it carries the ^block id; several highlights can share a theme or a paragraph.
# Leads anchors (one per theme per item) become highlights with no quote of their own.
SCHEMA_V16 = """
CREATE TABLE highlights (
    id INTEGER PRIMARY KEY,
    item_id INTEGER NOT NULL REFERENCES items ON DELETE CASCADE,
    theme TEXT NOT NULL,
    block_id TEXT NOT NULL,
    quote TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (item_id, theme, block_id, quote)
);
INSERT INTO highlights (item_id, theme, block_id, created_at)
SELECT item_id, title, block_id, created_at FROM lead_anchors;
DROP TABLE lead_anchors;
"""

# The page of the source a highlight's quote starts on (its <!-- page N --> section); NULL when not
# recorded, and the page holding its paragraph stands in.
SCHEMA_V17 = """
ALTER TABLE highlights ADD COLUMN page INTEGER;
"""

# A code's memo (issue #35): Jason's thinking about a theme, kept in Carrel and written into its Themes/ file.
SCHEMA_V18 = """
ALTER TABLE entities ADD COLUMN memo TEXT NOT NULL DEFAULT '';
"""

# Notes now live in the vault's 05 Sources itself (vault_dir), beside the hand-made ones Carrel adopts;
# the ones sent before stay where they are, in its Carrel/ folder.
SCHEMA_V19 = """
UPDATE items SET vault_filename = 'Carrel/' || vault_filename
WHERE coalesce(vault_filename, '') != '' AND vault_filename NOT LIKE '%/%';
"""

# The Library and the Transcription page ask for each item's latest job, and whether articles were cut
# from its pages, once per row; without these each ask read the whole jobs or pages table.
SCHEMA_V20 = """
CREATE INDEX jobs_item ON jobs (item_id, id);
CREATE INDEX pages_source ON pages (source_page_id) WHERE source_page_id IS NOT NULL;
"""

# The frontmatter values Carrel last wrote to each sent note (JSON), so an edit made in Obsidian wins
# and isn't undone by the next sync (issue #40). NULL: none yet (see vault.prepare).
SCHEMA_V21 = """
ALTER TABLE items ADD COLUMN vault_fields TEXT;
"""

# Folders under the photo roots Jason has looked at and decided not to bring into Carrel: the
# Inbox's backlog leaves them out, with everything below them (issue #40).
SCHEMA_V22 = """
CREATE TABLE inbox_skips (
    folder TEXT PRIMARY KEY,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
"""

# Jason's names for topics, per run (topics shift between runs, so a name belongs to the run it was given in).
SCHEMA_V23 = """
CREATE TABLE topic_names (
    run_id INTEGER NOT NULL REFERENCES topic_runs(id),
    topic_id TEXT NOT NULL,
    name TEXT NOT NULL,
    PRIMARY KEY (run_id, topic_id)
);
"""

MIGRATIONS = [SCHEMA_V1, SCHEMA_V2, SCHEMA_V3, SCHEMA_V4, SCHEMA_V5, SCHEMA_V6, SCHEMA_V7, SCHEMA_V8, SCHEMA_V9, SCHEMA_V10, SCHEMA_V11, SCHEMA_V12, SCHEMA_V13, SCHEMA_V14, SCHEMA_V15, SCHEMA_V16, SCHEMA_V17, SCHEMA_V18, SCHEMA_V19, SCHEMA_V20, SCHEMA_V21, SCHEMA_V22, SCHEMA_V23]
BACKUP_NAME = "carrel-%Y-%m-%d-%H%M%S.db"
# Retention: the newest KEEP_TODAY backups from today, then the last one of each earlier day, for
# KEEP_DAYS days that have backups. Restarts and merges add backups; they can't push out old days.
# Each copy is the whole database (~500 MB), so few are kept locally; the daily offsite copy keeps
# a month (issue #42).
KEEP_TODAY = 3
KEEP_DAYS = 4
OFFSITE_DAYS = 30


def connect(path: Path, backup_dir: Path | None = None) -> sqlite3.Connection:
    """Open (and migrate) the database; with backup_dir, back up first when a migration is pending."""
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    migrate(conn, backup_dir)
    return conn


def migrate(conn: sqlite3.Connection, backup_dir: Path | None = None) -> None:
    conn.execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL)")
    current = conn.execute("SELECT max(version) FROM schema_version").fetchone()[0] or 0
    if backup_dir and 0 < current < len(MIGRATIONS):  # an existing database about to change shape
        backup(conn, backup_dir)
    for version, sql in enumerate(MIGRATIONS, 1):
        if version > current:
            conn.executescript(sql)
            conn.execute("INSERT INTO schema_version VALUES (?)", (version,))
    conn.commit()


def reindex(conn: sqlite3.Connection, item_id: int) -> None:
    """Refresh the item's full-text row from its metadata and current versions."""
    item = conn.execute(
        "SELECT title, creator, collection, folder FROM items WHERE id=?", (item_id,)
    ).fetchone()
    conn.execute("DELETE FROM search WHERE rowid=?", (item_id,))
    if not item:
        return
    latest = "SELECT text FROM {} WHERE item_id=? ORDER BY id DESC LIMIT 1"
    transcription = conn.execute(latest.format("transcriptions"), (item_id,)).fetchone()
    notes = conn.execute(latest.format("notes"), (item_id,)).fetchone()
    conn.execute(
        "INSERT INTO search (rowid, title, creator, collection, folder, transcription, notes) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (item_id, *item, transcription[0] if transcription else "", notes[0] if notes else ""),
    )


def _backups(backup_dir: Path) -> list[Path]:
    """Backup files, oldest first; names that don't parse (strays) are ignored."""
    found = []
    for p in backup_dir.glob("carrel-*.db"):
        try:
            datetime.strptime(p.name, BACKUP_NAME)
        except ValueError:
            continue
        found.append(p)
    return sorted(found)


def backup(conn: sqlite3.Connection, backup_dir: Path, now: datetime | None = None) -> Path:
    """Copy the live database with SQLite's backup API, then prune old copies (see KEEP_TODAY)."""
    backup_dir.mkdir(parents=True, exist_ok=True)
    now = now or datetime.now()
    while (backup_dir / now.strftime(BACKUP_NAME)).exists():  # two backups in one second
        now += timedelta(seconds=1)
    dest = backup_dir / now.strftime(BACKUP_NAME)
    out = sqlite3.connect(dest)
    try:
        conn.backup(out)
    finally:
        out.close()
    _prune(backup_dir, now.date())
    return dest


def _prune(backup_dir: Path, today, keep_today: int = KEEP_TODAY, keep_days: int = KEEP_DAYS) -> None:
    by_day: dict = {}
    for p in _backups(backup_dir):
        by_day.setdefault(datetime.strptime(p.name, BACKUP_NAME).date(), []).append(p)
    for n, day in enumerate(sorted(by_day, reverse=True)):
        files = by_day[day]  # oldest first
        keep = files[-keep_today:] if day == today else files[-1:] if n < keep_days else []
        for p in files:
            if p not in keep:
                p.unlink()


def copy_offsite(backup_dir: Path, offsite_dir: Path, now: datetime | None = None) -> Path | None:
    """Copy the newest backup to offsite_dir when its newest copy is a day old or there is none."""
    now = now or datetime.now()
    newest = max(_backups(backup_dir), default=None)
    if newest is None:
        return None
    offsite_dir.mkdir(parents=True, exist_ok=True)
    last = max(_backups(offsite_dir), default=None)
    if last and now - datetime.strptime(last.name, BACKUP_NAME) < timedelta(days=1):
        return None
    dest = offsite_dir / newest.name
    partial = dest.with_suffix(".partial")  # a sync client never sees a half-copied backup
    shutil.copy2(newest, partial)
    partial.rename(dest)
    _prune(offsite_dir, now.date(), keep_today=1, keep_days=OFFSITE_DAYS)
    return dest


def backup_if_due(conn: sqlite3.Connection, backup_dir: Path,
                  now: datetime | None = None, max_age: timedelta = timedelta(days=1)) -> Path | None:
    """Back up when the newest backup is older than max_age (a day) or there is none."""
    now = now or datetime.now()
    newest = max(_backups(backup_dir), default=None)
    if newest and now - datetime.strptime(newest.name, BACKUP_NAME) < max_age:
        return None
    return backup(conn, backup_dir, now=now)
