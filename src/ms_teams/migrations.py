"""Versioned SQLite schema migrations, automatic pre-migration backup, and sink doctor.

Natural growth pattern:
  1. Increment SCHEMA_VERSION (e.g. 1 -> 2).
  2. Register a migration function in MIGRATIONS[2] using idempotent helpers
     like `ensure_column(con, "messages", "thread_root_id", "TEXT NOT NULL DEFAULT ''")`.
  3. Existing sink.db files are backed up via SQLite online backup before upgrading,
     migrated transactionally step-by-step, and protected against accidental downgrades.
  4. Views are versioned independently via `VIEWS_HASH` so analytics improvements
     apply cleanly without touching table data.
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
from datetime import datetime, timezone
from typing import Callable

from .config import CliError

from . import ledger

SCHEMA_VERSION = 3

TABLES_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA foreign_keys = ON;
PRAGMA busy_timeout = 10000;

CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS chats (
    chat_id TEXT PRIMARY KEY,
    account_upn TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL DEFAULT 'chat',
    title TEXT NOT NULL DEFAULT '',
    topic TEXT NOT NULL DEFAULT '',
    other_oid TEXT NOT NULL DEFAULT '',
    other_email TEXT NOT NULL DEFAULT '',
    last_message_id TEXT NOT NULL DEFAULT '',
    last_message_at TEXT NOT NULL DEFAULT '',
    horizon_read_id TEXT NOT NULL DEFAULT '',
    unread INTEGER NOT NULL DEFAULT 0,
    folder_id TEXT NOT NULL DEFAULT '',
    folder_name TEXT NOT NULL DEFAULT '',
    folder_type TEXT NOT NULL DEFAULT '',
    is_favorite INTEGER NOT NULL DEFAULT 0,
    sync_high_watermark_id TEXT NOT NULL DEFAULT '',
    sync_low_watermark_cursor TEXT NOT NULL DEFAULT '',
    backfill_done INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_chats_account ON chats(account_upn);
CREATE INDEX IF NOT EXISTS idx_chats_last_at ON chats(last_message_at DESC);
CREATE INDEX IF NOT EXISTS idx_chats_folder ON chats(folder_name, is_favorite);

CREATE TABLE IF NOT EXISTS people (
    oid TEXT PRIMARY KEY,
    display_name TEXT NOT NULL DEFAULT '',
    email TEXT NOT NULL DEFAULT '',
    upn TEXT NOT NULL DEFAULT '',
    dept_tag TEXT NOT NULL DEFAULT '',
    updated_at INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_people_email ON people(email);
CREATE INDEX IF NOT EXISTS idx_people_dept ON people(dept_tag);

CREATE TABLE IF NOT EXISTS messages (
    chat_id TEXT NOT NULL,
    message_id TEXT NOT NULL,
    account_upn TEXT NOT NULL DEFAULT '',
    message_type TEXT NOT NULL DEFAULT '',
    sender_oid TEXT NOT NULL DEFAULT '',
    sender_name TEXT NOT NULL DEFAULT '',
    from_me INTEGER NOT NULL DEFAULT 0,
    sent_at TEXT NOT NULL DEFAULT '',
    sent_ts_ms INTEGER NOT NULL DEFAULT 0,
    text_readable TEXT NOT NULL DEFAULT '',
    reply_to_id TEXT NOT NULL DEFAULT '',
    mentions_me INTEGER NOT NULL DEFAULT 0,
    mention_oids_json TEXT NOT NULL DEFAULT '[]',
    reactions_json TEXT NOT NULL DEFAULT '[]',
    reaction_count INTEGER NOT NULL DEFAULT 0,
    links_json TEXT NOT NULL DEFAULT '[]',
    link_count INTEGER NOT NULL DEFAULT 0,
    attachment_count INTEGER NOT NULL DEFAULT 0,
    has_code INTEGER NOT NULL DEFAULT 0,
    char_count INTEGER NOT NULL DEFAULT 0,
    word_count INTEGER NOT NULL DEFAULT 0,
    edited_at TEXT NOT NULL DEFAULT '',
    deleted INTEGER NOT NULL DEFAULT 0,
    meta_json TEXT NOT NULL DEFAULT '{}',
    synced_at TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (chat_id, message_id)
);

CREATE INDEX IF NOT EXISTS idx_messages_sent_ts ON messages(sent_ts_ms DESC);
CREATE INDEX IF NOT EXISTS idx_messages_chat_ts ON messages(chat_id, sent_ts_ms DESC);
CREATE INDEX IF NOT EXISTS idx_messages_sender ON messages(sender_oid, sent_ts_ms DESC);
CREATE INDEX IF NOT EXISTS idx_messages_mentions_me ON messages(mentions_me, sent_ts_ms DESC);

CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
    text_readable,
    sender_name,
    content='messages',
    content_rowid='rowid',
    tokenize='trigram'
);

CREATE TRIGGER IF NOT EXISTS trg_messages_ai AFTER INSERT ON messages BEGIN
    INSERT INTO messages_fts(rowid, text_readable, sender_name)
    VALUES (new.rowid, new.text_readable, new.sender_name);
END;

CREATE TRIGGER IF NOT EXISTS trg_messages_ad AFTER DELETE ON messages BEGIN
    INSERT INTO messages_fts(messages_fts, rowid, text_readable, sender_name)
    VALUES ('delete', old.rowid, old.text_readable, old.sender_name);
END;

CREATE TRIGGER IF NOT EXISTS trg_messages_au AFTER UPDATE ON messages BEGIN
    INSERT INTO messages_fts(messages_fts, rowid, text_readable, sender_name)
    VALUES ('delete', old.rowid, old.text_readable, old.sender_name);
    INSERT INTO messages_fts(rowid, text_readable, sender_name)
    VALUES (new.rowid, new.text_readable, new.sender_name);
END;

CREATE TABLE IF NOT EXISTS attachments (
    attachment_id TEXT PRIMARY KEY,
    chat_id TEXT NOT NULL,
    message_id TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'file',
    name TEXT NOT NULL DEFAULT '',
    ext TEXT NOT NULL DEFAULT '',
    remote_url TEXT NOT NULL DEFAULT '',
    share_url TEXT NOT NULL DEFAULT '',
    object_url TEXT NOT NULL DEFAULT '',
    base_url TEXT NOT NULL DEFAULT '',
    ams_id TEXT NOT NULL DEFAULT '',
    size_bytes INTEGER NOT NULL DEFAULT 0,
    download_state TEXT NOT NULL DEFAULT 'remote',
    local_path TEXT NOT NULL DEFAULT '',
    sha256 TEXT NOT NULL DEFAULT '',
    downloaded_at TEXT NOT NULL DEFAULT '',
    FOREIGN KEY (chat_id, message_id) REFERENCES messages(chat_id, message_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_attachments_msg ON attachments(chat_id, message_id);
CREATE INDEX IF NOT EXISTS idx_attachments_state ON attachments(download_state);

CREATE TABLE IF NOT EXISTS sync_runs (
    run_id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    finished_at TEXT NOT NULL DEFAULT '',
    mode TEXT NOT NULL DEFAULT 'incremental',
    account_upn TEXT NOT NULL DEFAULT '',
    chats_scanned INTEGER NOT NULL DEFAULT 0,
    chats_updated INTEGER NOT NULL DEFAULT 0,
    messages_upserted INTEGER NOT NULL DEFAULT 0,
    attachments_indexed INTEGER NOT NULL DEFAULT 0,
    api_calls INTEGER NOT NULL DEFAULT 0,
    duration_ms INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'running',
    error TEXT NOT NULL DEFAULT ''
);
"""

VIEWS_SQL = """
DROP VIEW IF EXISTS v_daily_activity;
CREATE VIEW v_daily_activity AS
SELECT
    substr(sent_at, 1, 10) AS day_utc,
    COUNT(*) AS total_messages,
    SUM(CASE WHEN from_me = 1 THEN 1 ELSE 0 END) AS sent_messages,
    SUM(CASE WHEN from_me = 0 THEN 1 ELSE 0 END) AS received_messages,
    COUNT(DISTINCT chat_id) AS active_chats,
    SUM(CASE WHEN mentions_me = 1 THEN 1 ELSE 0 END) AS mentions_received,
    SUM(attachment_count) AS attachments
FROM messages
WHERE deleted = 0 AND sent_at != ''
GROUP BY day_utc
ORDER BY day_utc DESC;

DROP VIEW IF EXISTS v_chat_stats;
CREATE VIEW v_chat_stats AS
SELECT
    c.chat_id,
    c.title,
    c.kind,
    c.folder_name,
    c.is_favorite,
    c.unread,
    COUNT(m.message_id) AS stored_messages,
    SUM(CASE WHEN m.from_me = 1 THEN 1 ELSE 0 END) AS sent_messages,
    SUM(CASE WHEN m.from_me = 0 THEN 1 ELSE 0 END) AS received_messages,
    SUM(m.attachment_count) AS attachment_count,
    MAX(m.sent_at) AS latest_stored_at,
    c.last_message_at
FROM chats c
LEFT JOIN messages m ON m.chat_id = c.chat_id AND m.deleted = 0
GROUP BY c.chat_id
ORDER BY COALESCE(MAX(m.sent_at), c.last_message_at) DESC;

DROP VIEW IF EXISTS v_folder_stats;
CREATE VIEW v_folder_stats AS
SELECT
    COALESCE(NULLIF(c.folder_name, ''), CASE WHEN c.is_favorite = 1 THEN 'Favorites' ELSE '(ungrouped)' END) AS folder_name,
    MAX(c.folder_type) AS folder_type,
    MAX(c.is_favorite) AS is_favorite,
    COUNT(DISTINCT c.chat_id) AS chat_count,
    SUM(CASE WHEN c.unread = 1 THEN 1 ELSE 0 END) AS unread_chats,
    COUNT(m.message_id) AS stored_messages,
    SUM(CASE WHEN m.from_me = 1 THEN 1 ELSE 0 END) AS sent_messages,
    SUM(CASE WHEN m.from_me = 0 THEN 1 ELSE 0 END) AS received_messages,
    SUM(COALESCE(m.attachment_count, 0)) AS attachment_count,
    MAX(COALESCE(m.sent_at, c.last_message_at)) AS last_active_at
FROM chats c
LEFT JOIN messages m ON m.chat_id = c.chat_id AND m.deleted = 0
GROUP BY COALESCE(NULLIF(c.folder_name, ''), CASE WHEN c.is_favorite = 1 THEN 'Favorites' ELSE '(ungrouped)' END)
ORDER BY is_favorite DESC, stored_messages DESC;

DROP VIEW IF EXISTS v_person_interactions;
CREATE VIEW v_person_interactions AS
SELECT
    m.sender_oid,
    COALESCE(NULLIF(p.display_name, ''), m.sender_name) AS name,
    COALESCE(p.email, '') AS email,
    COALESCE(p.dept_tag, '') AS dept_tag,
    COUNT(*) AS message_count,
    COUNT(DISTINCT m.chat_id) AS chat_count,
    SUM(m.attachment_count) AS attachment_count,
    MAX(m.sent_at) AS last_seen_at
FROM messages m
LEFT JOIN people p ON p.oid = m.sender_oid
WHERE m.deleted = 0 AND m.from_me = 0
GROUP BY m.sender_oid, name
ORDER BY message_count DESC;

DROP VIEW IF EXISTS v_unanswered;
CREATE VIEW v_unanswered AS
SELECT
    c.chat_id,
    c.title,
    c.kind,
    c.folder_name,
    c.is_favorite,
    m.message_id,
    m.sender_name,
    m.sent_at,
    m.mentions_me,
    substr(m.text_readable, 1, 180) AS preview
FROM messages m
JOIN chats c ON c.chat_id = m.chat_id
WHERE m.deleted = 0
  AND m.from_me = 0
  AND (m.mentions_me = 1 OR c.kind = '1:1')
  AND NOT EXISTS (
      SELECT 1 FROM messages r
      WHERE r.chat_id = m.chat_id
        AND r.from_me = 1
        AND r.deleted = 0
        AND r.sent_ts_ms > m.sent_ts_ms
  )
ORDER BY m.sent_ts_ms DESC;
"""

VIEWS_HASH = hashlib.sha256(VIEWS_SQL.encode("utf-8")).hexdigest()[:16]


def _migrate_v1_to_v2(con: sqlite3.Connection) -> None:
    """Add sidebar folder & favorites grouping columns to chats."""
    ensure_column(con, "chats", "folder_id", "TEXT NOT NULL DEFAULT ''")
    ensure_column(con, "chats", "folder_name", "TEXT NOT NULL DEFAULT ''")
    ensure_column(con, "chats", "folder_type", "TEXT NOT NULL DEFAULT ''")
    ensure_column(con, "chats", "is_favorite", "INTEGER NOT NULL DEFAULT 0")
    con.execute("CREATE INDEX IF NOT EXISTS idx_chats_folder ON chats(folder_name, is_favorite)")


# Ordered migration registry: target_version -> callable(sqlite3.Connection)
MIGRATIONS: dict[int, Callable[[sqlite3.Connection], None]] = {
    2: _migrate_v1_to_v2,
    3: ledger.install,
}


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def table_columns(con: sqlite3.Connection, table: str) -> set[str]:
    rows = con.execute(f"PRAGMA table_info({table})").fetchall()
    return {r[1] for r in rows}


def ensure_column(con: sqlite3.Connection, table: str, column: str, definition: str) -> bool:
    """Idempotently add a column to an existing table if it is not present yet."""
    if column in table_columns(con, table):
        return False
    con.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
    return True


def read_schema_version(con: sqlite3.Connection) -> int:
    has_meta = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_meta'"
    ).fetchone()
    if not has_meta:
        return 0
    row = con.execute("SELECT value FROM schema_meta WHERE key='schema_version'").fetchone()
    if row and str(row[0]).isdigit():
        return int(row[0])
    return 0


def read_meta(con: sqlite3.Connection, key: str) -> str:
    has_meta = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_meta'"
    ).fetchone()
    if not has_meta:
        return ""
    row = con.execute("SELECT value FROM schema_meta WHERE key=?", (key,)).fetchone()
    return str(row[0]) if row else ""


def backup_sqlite_db(
    con: sqlite3.Connection,
    db_path: str,
    old_version: int,
    backups_dir: str | None = None,
    keep: int = 3,
) -> str:
    """Create a WAL-consistent online SQLite backup before running schema migrations."""
    bdir = backups_dir or os.path.join(os.path.dirname(db_path) or ".", "backups")
    os.makedirs(bdir, mode=0o700, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    dest = os.path.join(bdir, f"sink.v{old_version}.{ts}.db")
    dst = sqlite3.connect(dest)
    try:
        con.backup(dst)
    finally:
        dst.close()
    try:
        os.chmod(dest, 0o600)
    except OSError:
        pass
    # Prune oldest backups beyond `keep`
    entries = sorted(
        (os.path.join(bdir, name) for name in os.listdir(bdir) if name.startswith("sink.v") and name.endswith(".db")),
        key=lambda p: os.path.getmtime(p),
        reverse=True,
    )
    for stale in entries[keep:]:
        try:
            os.remove(stale)
        except OSError:
            pass
    return dest


def refresh_views_if_changed(
    con: sqlite3.Connection,
    views_sql: str = VIEWS_SQL,
    views_hash: str | None = None,
) -> bool:
    expected = views_hash or hashlib.sha256(views_sql.encode("utf-8")).hexdigest()[:16]
    if read_meta(con, "views_hash") == expected:
        return False
    con.executescript(views_sql)
    con.execute("INSERT OR REPLACE INTO schema_meta(key, value) VALUES ('views_hash', ?)", (expected,))
    con.commit()
    return True


def ensure_schema(
    con: sqlite3.Connection,
    db_path: str,
    target_version: int = SCHEMA_VERSION,
    migrations: dict[int, Callable[[sqlite3.Connection], None]] | None = None,
    backups_dir: str | None = None,
    views_sql: str = VIEWS_SQL,
) -> dict:
    """Initialize or migrate `sink.db` safely with backup and downgrade protection."""
    mig_map = MIGRATIONS if migrations is None else migrations
    current = read_schema_version(con)

    if current > target_version:
        raise CliError({
            "error": "schema_too_new",
            "db_version": current,
            "cli_version": target_version,
            "db_path": db_path,
            "message": (
                f"Sink DB schema v{current} is newer than this CLI (supports up to v{target_version}). "
                "Upgrade ms-teams before writing to this database."
            ),
        })

    backup_path = ""
    applied: list[int] = []
    if current == 0:
        con.executescript(TABLES_SQL)
        if target_version >= 3:
            ledger.install(con)
        now = _now_iso()
        con.execute("INSERT OR REPLACE INTO schema_meta(key, value) VALUES ('schema_version', ?)", (str(target_version),))
        con.execute("INSERT OR IGNORE INTO schema_meta(key, value) VALUES ('created_at', ?)", (now,))
        con.commit()
        views_updated = refresh_views_if_changed(con, views_sql=views_sql)
        return {
            "initialized": True,
            "from_version": 0,
            "to_version": target_version,
            "applied": applied,
            "views_updated": views_updated,
            "backup_path": "",
        }

    if current < target_version:
        backup_path = backup_sqlite_db(con, db_path, old_version=current, backups_dir=backups_dir)
        for next_ver in range(current + 1, target_version + 1):
            fn = mig_map.get(next_ver)
            if fn is None:
                raise CliError({
                    "error": "migration_missing",
                    "from_version": next_ver - 1,
                    "to_version": next_ver,
                    "message": f"No migration registered for schema v{next_ver - 1} -> v{next_ver}.",
                })
            try:
                con.execute("BEGIN IMMEDIATE")
                fn(con)
                con.execute("INSERT OR REPLACE INTO schema_meta(key, value) VALUES ('schema_version', ?)", (str(next_ver),))
                con.execute("INSERT OR REPLACE INTO schema_meta(key, value) VALUES ('last_migrated_at', ?)", (_now_iso(),))
                con.commit()
            except Exception as exc:
                con.rollback()
                raise CliError({
                    "error": "migration_failed",
                    "from_version": next_ver - 1,
                    "to_version": next_ver,
                    "backup_path": backup_path,
                    "message": f"Migration to v{next_ver} failed and was rolled back (backup saved at {backup_path}): {exc}",
                }) from exc
            applied.append(next_ver)

    views_updated = refresh_views_if_changed(con, views_sql=views_sql)
    return {
        "initialized": False,
        "from_version": current,
        "to_version": target_version,
        "applied": applied,
        "views_updated": views_updated,
        "backup_path": backup_path,
    }


def run_sink_doctor(db_path: str, blobs_dir: str, rebuild_fts: bool = False) -> dict:
    """Verify SQLite integrity, schema/view versions, FTS5 parity, blobs, and backups."""
    if not os.path.isfile(db_path):
        return {
            "ok": True,
            "exists": False,
            "db_path": db_path,
            "expected_schema_version": SCHEMA_VERSION,
            "message": "Sink DB does not exist yet. Run 'ms-teams sink sync' to initialize.",
        }
    con = sqlite3.connect(db_path, timeout=15.0)
    con.row_factory = sqlite3.Row
    try:
        integrity_rows = [r[0] for r in con.execute("PRAGMA quick_check").fetchall()]
        integrity_ok = integrity_rows == ["ok"]
        db_ver = read_schema_version(con)
        v_hash = read_meta(con, "views_hash")
        msg_count = con.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        fts_rebuilt = False
        if rebuild_fts:
            con.execute("INSERT INTO messages_fts(messages_fts) VALUES('rebuild')")
            con.commit()
            fts_rebuilt = True
        fts_count = con.execute("SELECT COUNT(*) FROM messages_fts").fetchone()[0]
        downloaded_rows = con.execute(
            "SELECT attachment_id, local_path FROM attachments WHERE download_state = 'downloaded'"
        ).fetchall()
    finally:
        con.close()

    tracked_paths = {r["local_path"] for r in downloaded_rows if r["local_path"]}
    missing_blobs = [r["attachment_id"] for r in downloaded_rows if not r["local_path"] or not os.path.isfile(r["local_path"])]
    orphan_blobs = []
    if os.path.isdir(blobs_dir):
        for entry in os.scandir(blobs_dir):
            if entry.is_file() and entry.path not in tracked_paths:
                orphan_blobs.append(entry.name)

    backups_dir = os.path.join(os.path.dirname(db_path) or ".", "backups")
    backups = []
    if os.path.isdir(backups_dir):
        backups = sorted(
            name for name in os.listdir(backups_dir) if name.startswith("sink.v") and name.endswith(".db")
        )

    issues = []
    if not integrity_ok:
        issues.append(f"integrity_check: {integrity_rows}")
    if db_ver != SCHEMA_VERSION:
        issues.append(f"schema_version mismatch (db={db_ver}, cli={SCHEMA_VERSION})")
    if v_hash != VIEWS_HASH:
        issues.append(f"views_hash outdated (db={v_hash or 'none'}, cli={VIEWS_HASH})")
    if msg_count != fts_count:
        issues.append(f"fts5 count mismatch (messages={msg_count}, fts={fts_count}; run with --rebuild-fts)")
    if missing_blobs:
        issues.append(f"{len(missing_blobs)} downloaded attachment(s) missing on disk")

    return {
        "ok": len(issues) == 0,
        "exists": True,
        "operation": "sink-doctor",
        "db_path": db_path,
        "integrity": integrity_rows,
        "schema_version": db_ver,
        "expected_schema_version": SCHEMA_VERSION,
        "views_synced": v_hash == VIEWS_HASH,
        "messages_count": msg_count,
        "fts_count": fts_count,
        "fts_rebuilt": fts_rebuilt,
        "missing_blobs": len(missing_blobs),
        "orphan_blobs": len(orphan_blobs),
        "backups": backups,
        "issues": issues,
    }
