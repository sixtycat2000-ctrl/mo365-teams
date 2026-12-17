"""Local SQLite (WAL + FTS5 trigram) + DuckDB analytics sink for ms-teams.

Stores full readable text and structured meta-metrics locally while keeping
files/media metadata-only (downloaded on demand into SHA-256 deduplicated blobs).
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import plistlib
import re
import sqlite3
import subprocess
import sys
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from html import unescape

from . import http, recovery, usage, agent_read, auth, batch, config, files, formatting, migrations, session as sess_mod, sync_budget


def _duckdb():
    try:
        import duckdb
        return duckdb
    except ImportError:
        return None



SINK_DIR = os.path.expanduser(
    os.environ.get("MS_TEAMS_SINK_DIR", "~/.local/state/ms-teams")
)
SINK_DB_PATH = os.path.expanduser(
    os.environ.get("MS_TEAMS_SINK_DB", os.path.join(SINK_DIR, "sink.db"))
)
SINK_BLOBS_DIR = os.path.expanduser(
    os.environ.get("MS_TEAMS_BLOBS_DIR", os.path.join(SINK_DIR, "blobs"))
)
SINK_LOCK_PATH = os.path.join(SINK_DIR, "sync.lock")
LAUNCHD_LABEL = os.environ.get("MS_TEAMS_LAUNCHD_LABEL", "com.ms-teams.sync").strip() or "com.ms-teams.sync"
LAUNCHD_PLIST = os.path.expanduser(f"~/Library/LaunchAgents/{LAUNCHD_LABEL}.plist")
LAUNCHD_LOG = os.path.expanduser("~/Library/Logs/ms-teams-sync.log")

SCHEMA_VERSION = migrations.SCHEMA_VERSION
PEOPLE_TTL_SEC = 7 * 86400
_FATAL_AUTH_ERRORS = {"interactive_login_required", "expired", "keychain", "keychain_timeout", "no_teams"}
_REPLY_BLOCK_RE = re.compile(
    r'<blockquote\b[^>]*itemtype=["\'][^"\']*Reply[^"\']*["\'][^>]*itemid=["\'](\d+)["\']',
    re.I,
)
_REPLY_BLOCK_ALT_RE = re.compile(
    r'<blockquote\b[^>]*itemid=["\'](\d+)["\'][^>]*itemtype=["\'][^"\']*Reply[^"\']*["\']',
    re.I,
)
_EMOTICON_ALT_RE = re.compile(r'<emoji\b[^>]*alt=["\']([^"\']*)["\'][^>]*>.*?</emoji>', re.I | re.S)
_ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\ufeff]")
_DEPT_TAG_RE = re.compile(r",\s*([A-Z0-9][A-Z0-9_-]{1,24})\s*$")


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def extract_dept_tag(display_name: str) -> str:
    m = _DEPT_TAG_RE.search(display_name or "")
    return m.group(1) if m else ""


def normalize_readable_text(content: str, message_type: str) -> str:
    if not content:
        return ""
    if "html" in (message_type or "").casefold():
        cleaned = _EMOTICON_ALT_RE.sub(lambda m: m.group(1) or "", content)
        text = formatting.html_to_readable_text(cleaned)
    else:
        text = unescape(content)
    text = text.replace("\u00a0", " ")
    text = _ZERO_WIDTH_RE.sub("", text)
    text = "\n".join(line.rstrip() for line in text.splitlines()).strip()
    return re.sub(r"\n{3,}", "\n\n", text)


def _ensure_sink_dir(db_path: str | None = None) -> str:
    path = db_path or SINK_DB_PATH
    os.makedirs(os.path.dirname(path) or ".", mode=0o700, exist_ok=True)
    return path


def open_sink_db(db_path: str | None = None, read_only: bool = False) -> sqlite3.Connection:
    path = _ensure_sink_dir(db_path)
    if read_only:
        if not os.path.isfile(path):
            raise FileNotFoundError(path)
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10.0)
        con.row_factory = sqlite3.Row
        return con
    existed = os.path.isfile(path)
    con = sqlite3.connect(path, timeout=15.0)
    if not existed:
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode = WAL")
    con.execute("PRAGMA synchronous = NORMAL")
    con.execute("PRAGMA foreign_keys = ON")
    con.execute("PRAGMA busy_timeout = 10000")
    migrations.ensure_schema(con, path)
    return con


def sink_migrate(dry_run: bool = False, db_path: str | None = None) -> dict:
    path = db_path or SINK_DB_PATH
    if not os.path.isfile(path):
        return {
            "ok": True,
            "dry_run": bool(dry_run),
            "operation": "sink-migrate",
            "exists": False,
            "db_path": path,
            "to_version": migrations.SCHEMA_VERSION,
            "message": "Sink DB does not exist yet; it will initialize at the latest schema on first sync.",
        }
    if dry_run:
        con = open_sink_db(path, read_only=True)
        try:
            cur_ver = migrations.read_schema_version(con)
            v_hash = migrations.read_meta(con, "views_hash")
        finally:
            con.close()
        return {
            "ok": True,
            "dry_run": True,
            "operation": "sink-migrate",
            "exists": True,
            "db_path": path,
            "from_version": cur_ver,
            "to_version": migrations.SCHEMA_VERSION,
            "pending_migrations": list(range(cur_ver + 1, migrations.SCHEMA_VERSION + 1)) if cur_ver < migrations.SCHEMA_VERSION else [],
            "views_need_update": v_hash != migrations.VIEWS_HASH,
        }
    con = sqlite3.connect(path, timeout=15.0)
    con.row_factory = sqlite3.Row
    try:
        con.execute("PRAGMA journal_mode = WAL")
        con.execute("PRAGMA foreign_keys = ON")
        con.execute("PRAGMA busy_timeout = 10000")
        info = migrations.ensure_schema(con, path)
    finally:
        con.close()
    return {"ok": True, "dry_run": False, "operation": "sink-migrate", "exists": True, "db_path": path, **info}


def sink_doctor(rebuild_fts: bool = False, db_path: str | None = None) -> dict:
    return migrations.run_sink_doctor(db_path or SINK_DB_PATH, SINK_BLOBS_DIR, rebuild_fts=rebuild_fts)


class _SyncLock:
    def __init__(self, lock_path: str | None = None):
        self.path = lock_path or SINK_LOCK_PATH
        self._fp = None

    def __enter__(self) -> bool:
        os.makedirs(os.path.dirname(self.path) or ".", mode=0o700, exist_ok=True)
        self._fp = open(self.path, "w", encoding="utf-8")
        try:
            fcntl.flock(self._fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self._fp.close()
            self._fp = None
            return False
        self._fp.write(f"{os.getpid()} {_now_iso()}\n")
        self._fp.flush()
        return True

    def __exit__(self, *exc) -> None:
        if self._fp is not None:
            try:
                fcntl.flock(self._fp.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            self._fp.close()
            self._fp = None


def _seed_session_profiles_from_db(con: sqlite3.Connection, session) -> int:
    cutoff = int(time.time()) - PEOPLE_TTL_SEC
    rows = con.execute("SELECT oid, display_name, email FROM people WHERE updated_at >= ?", (cutoff,)).fetchall()
    for row in rows:
        session.profiles[row["oid"]] = {"display_name": row["display_name"], "email": row["email"]}
    return len(rows)


def _persist_session_profiles(con: sqlite3.Connection, session) -> None:
    now_ts = int(time.time())
    batch = []
    for oid, info in session.profiles.items():
        if not oid or not isinstance(info, dict):
            continue
        name = (info.get("display_name") or "").strip()
        email = (info.get("email") or "").strip()
        if name or email:
            batch.append((oid.lower(), name, email, email, extract_dept_tag(name), now_ts))
    if batch:
        con.executemany(
            """
            INSERT INTO people(oid, display_name, email, upn, dept_tag, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(oid) DO UPDATE SET
                display_name = COALESCE(NULLIF(excluded.display_name, ''), people.display_name),
                email = COALESCE(NULLIF(excluded.email, ''), people.email),
                upn = COALESCE(NULLIF(excluded.upn, ''), people.upn),
                dept_tag = COALESCE(NULLIF(excluded.dept_tag, ''), people.dept_tag),
                updated_at = excluded.updated_at
            """,
            batch,
        )


def parse_message_for_sink(row: dict, chat_id: str, account_upn: str, me_oid: str) -> tuple[dict, list[dict]]:
    msg_id = str(row.get("id") or "")
    content = row.get("content") or ""
    msg_type = row.get("messagetype") or ""
    props = row.get("properties") if isinstance(row.get("properties"), dict) else {}
    activity = props.get("activity") if isinstance(props.get("activity"), dict) else {}

    found_oids = config.OID_RE.findall(str(row.get("from") or ""))
    sender_oid = found_oids[-1].lower() if found_oids else ""
    if not sender_oid and activity.get("sourceUserId"):
        act_oids = config.OID_RE.findall(str(activity["sourceUserId"]))
        sender_oid = act_oids[-1].lower() if act_oids else ""
    sender_name = (
        row.get("imdisplayname")
        or activity.get("sourceUserImDisplayName")
        or row.get("fromDisplayNameInToken")
        or sender_oid
        or ""
    ).strip()
    from_me = 1 if (me_oid and sender_oid == me_oid.lower()) else 0

    sent_at = str(row.get("originalarrivaltime") or row.get("composetime") or "")
    sent_ts_ms = int(msg_id) if msg_id.isdigit() else 0
    if not sent_ts_ms and sent_at:
        dt = config.parse_sent_at(sent_at)
        if dt is not None:
            sent_ts_ms = int(dt.timestamp() * 1000)

    text_readable = normalize_readable_text(content, msg_type)

    rm = _REPLY_BLOCK_RE.search(content) or _REPLY_BLOCK_ALT_RE.search(content)
    reply_to_id = rm.group(1) if rm else ""

    mention_oids = []
    mentions_raw = props.get("mentions")
    if isinstance(mentions_raw, str) and mentions_raw not in ("", "[]"):
        try:
            parsed_mentions = json.loads(mentions_raw)
        except json.JSONDecodeError:
            parsed_mentions = []
        if isinstance(parsed_mentions, list):
            for item in parsed_mentions:
                if isinstance(item, dict):
                    m_oids = config.OID_RE.findall(str(item.get("mri") or ""))
                    if m_oids and m_oids[-1].lower() not in mention_oids:
                        mention_oids.append(m_oids[-1].lower())
    mentions_me = 1 if (me_oid and me_oid.lower() in mention_oids) else 0

    reactions, reaction_count = [], 0
    emotions = props.get("emotions")
    if isinstance(emotions, list):
        for emo in emotions:
            if not isinstance(emo, dict):
                continue
            key = str(emo.get("key") or "")
            users = emo.get("users") if isinstance(emo.get("users"), list) else []
            if key and users:
                reactions.append({"key": key, "count": len(users)})
                reaction_count += len(users)

    if "html" in msg_type.casefold():
        links = list(dict.fromkeys(unescape(u) for u in re.findall(r"""\bhref=["'](https?://[^"'<>]+)["']""", content, flags=re.I)))
    else:
        links = list(dict.fromkeys(re.findall(r"https?://[^\s<>\"']+", text_readable)))

    attachments = []
    for idx, att in enumerate(sess_mod.raw_message_attachments(row)):
        att_kind = att.get("kind") or "file"
        att_name = att.get("name") or "attachment"
        att_ext = (att.get("type") or os.path.splitext(att_name)[1].lstrip(".")).lower()
        seed = f"{chat_id}:{msg_id}:{att_kind}:{att.get('id') or idx}:{att_name}"
        attachments.append({
            "attachment_id": hashlib.sha256(seed.encode("utf-8")).hexdigest()[:24],
            "chat_id": chat_id,
            "message_id": msg_id,
            "kind": att_kind,
            "name": att_name,
            "ext": att_ext,
            "remote_url": att.get("url") or att.get("share_url") or att.get("object_url") or "",
            "share_url": att.get("share_url") or "",
            "object_url": att.get("object_url") or "",
            "base_url": att.get("base_url") or "",
            "ams_id": att.get("id") if att_kind == "image" else "",
        })

    deleted = 1 if (props.get("deletetime") or props.get("isDeleted") or msg_type == "ThreadActivity/DeleteMessage") else 0
    edited_at = str(props.get("edittime") or "")
    has_code = 1 if ("```" in text_readable or "`" in text_readable or "<pre" in content.lower() or "<code" in content.lower()) else 0
    meta = {}
    if row.get("version"):
        meta["version"] = str(row["version"])
    if row.get("importance"):
        meta["importance"] = row["importance"]
    if props.get("subject"):
        meta["subject"] = props["subject"]
    if activity.get("sourceThreadId"):
        meta["source_chat"] = activity["sourceThreadId"]
    if activity.get("sourceThreadTopic"):
        meta["source_topic"] = activity["sourceThreadTopic"]

    record = {
        "chat_id": chat_id, "message_id": msg_id, "account_upn": account_upn, "message_type": msg_type,
        "sender_oid": sender_oid, "sender_name": sender_name, "from_me": from_me,
        "sent_at": sent_at, "sent_ts_ms": sent_ts_ms, "text_readable": text_readable,
        "reply_to_id": reply_to_id, "mentions_me": mentions_me,
        "mention_oids_json": json.dumps(mention_oids, ensure_ascii=False),
        "reactions_json": json.dumps(reactions, ensure_ascii=False), "reaction_count": reaction_count,
        "links_json": json.dumps(links, ensure_ascii=False), "link_count": len(links),
        "attachment_count": len(attachments), "has_code": has_code,
        "char_count": len(text_readable),
        "word_count": len(re.findall(r"[A-Za-z0-9_]+|[\u4e00-\u9fff]", text_readable)),
        "edited_at": edited_at, "deleted": deleted,
        "meta_json": json.dumps(meta, ensure_ascii=False), "synced_at": _now_iso(),
    }
    return record, attachments


def upsert_messages_and_attachments(con: sqlite3.Connection, records: list[dict], attachments: list[dict]) -> tuple[int, int]:
    if records:
        con.executemany(
            """
            INSERT INTO messages (
                chat_id, message_id, account_upn, message_type, sender_oid, sender_name,
                from_me, sent_at, sent_ts_ms, text_readable, reply_to_id, mentions_me,
                mention_oids_json, reactions_json, reaction_count, links_json, link_count,
                attachment_count, has_code, char_count, word_count, edited_at, deleted,
                meta_json, synced_at
            ) VALUES (
                :chat_id, :message_id, :account_upn, :message_type, :sender_oid, :sender_name,
                :from_me, :sent_at, :sent_ts_ms, :text_readable, :reply_to_id, :mentions_me,
                :mention_oids_json, :reactions_json, :reaction_count, :links_json, :link_count,
                :attachment_count, :has_code, :char_count, :word_count, :edited_at, :deleted,
                :meta_json, :synced_at
            )
            ON CONFLICT(chat_id, message_id) DO UPDATE SET
                sender_name = COALESCE(NULLIF(excluded.sender_name, ''), messages.sender_name),
                text_readable = excluded.text_readable,
                reply_to_id = COALESCE(NULLIF(excluded.reply_to_id, ''), messages.reply_to_id),
                mentions_me = excluded.mentions_me,
                mention_oids_json = excluded.mention_oids_json,
                reactions_json = excluded.reactions_json,
                reaction_count = excluded.reaction_count,
                links_json = excluded.links_json,
                link_count = excluded.link_count,
                attachment_count = excluded.attachment_count,
                has_code = excluded.has_code,
                char_count = excluded.char_count,
                word_count = excluded.word_count,
                edited_at = excluded.edited_at,
                deleted = excluded.deleted,
                meta_json = excluded.meta_json,
                synced_at = excluded.synced_at
            """,
            records,
        )
    if attachments:
        con.executemany(
            """
            INSERT INTO attachments (
                attachment_id, chat_id, message_id, kind, name, ext,
                remote_url, share_url, object_url, base_url, ams_id
            ) VALUES (
                :attachment_id, :chat_id, :message_id, :kind, :name, :ext,
                :remote_url, :share_url, :object_url, :base_url, :ams_id
            )
            ON CONFLICT(attachment_id) DO UPDATE SET
                remote_url = COALESCE(NULLIF(excluded.remote_url, ''), attachments.remote_url),
                share_url = COALESCE(NULLIF(excluded.share_url, ''), attachments.share_url),
                object_url = COALESCE(NULLIF(excluded.object_url, ''), attachments.object_url),
                base_url = COALESCE(NULLIF(excluded.base_url, ''), attachments.base_url),
                ams_id = COALESCE(NULLIF(excluded.ams_id, ''), attachments.ams_id)
            """,
            attachments,
        )
    return len(records), len(attachments)


def _record_senders_to_people(con: sqlite3.Connection, records: list[dict]) -> None:
    now_ts = int(time.time())
    sender_rows = [
        (r["sender_oid"], r["sender_name"], extract_dept_tag(r["sender_name"]), now_ts)
        for r in records
        if r["sender_oid"] and r["sender_name"] and r["sender_oid"] != r["sender_name"]
    ]
    if sender_rows:
        con.executemany(
            """
            INSERT INTO people(oid, display_name, dept_tag, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(oid) DO UPDATE SET
                display_name = COALESCE(NULLIF(people.display_name, ''), excluded.display_name),
                dept_tag = COALESCE(NULLIF(people.dept_tag, ''), excluded.dept_tag)
            """,
            sender_rows,
        )


def _fetch_raw_message_page(session, chat_id: str, limit: int = 50, cursor: str = "") -> tuple[list[dict], str | None]:
    parameters: dict = {"pageSize": min(max(limit, 1), 200), "view": "msnp24Equivalent"}
    cursor_keys = {"startTime", "syncState"}
    if cursor:
        parameters.update(dict(urllib.parse.parse_qsl(cursor, strict_parsing=True, max_num_fields=2)))
    url = f"{config.conversation_route(chat_id, account=session.account)}/messages?{urllib.parse.urlencode(parameters)}"
    data = session.get(url)
    rows = data.get("messages") or []
    link = (data.get("_metadata") or {}).get("backwardLink") or ""
    next_params = [(k, v) for k, v in urllib.parse.parse_qsl(urllib.parse.urlsplit(link).query) if k in cursor_keys]
    return rows, (urllib.parse.urlencode(next_params) or None)


def _should_pause_for_2fa(con: sqlite3.Connection) -> bool:
    row = con.execute("SELECT finished_at, status FROM sync_runs ORDER BY run_id DESC LIMIT 1").fetchone()
    if not row or row["status"] != "auth_required":
        return False
    last_dt = config.parse_sent_at(row["finished_at"])
    if last_dt is None or (datetime.now(timezone.utc) - last_dt).total_seconds() > 6 * 3600:
        return False
    try:
        _name, db_path, _svc = auth.resolve_cookie_source()
        if os.path.isfile(db_path) and os.path.getmtime(db_path) > last_dt.timestamp():
            return False
    except Exception:
        pass
    return True


def _activity(con, start, end):
    return [r[0] / 1000 for r in con.execute(
        "SELECT sent_ts_ms FROM messages WHERE sent_ts_ms BETWEEN ? AND ? ORDER BY sent_ts_ms",
        (int(start * 1000), int(end * 1000)),
    )]


def _last_poll(con):
    return con.execute(
        "SELECT started_at, finished_at, status FROM sync_runs "
        "WHERE mode IN ('scheduled','incremental') ORDER BY run_id DESC LIMIT 1"
    ).fetchone()


def _poll_plan(con, now):
    from .cadence import interval_minutes
    last = _last_poll(con)
    started = config.parse_sent_at(last["started_at"]) if last and last["status"] == "ok" else None
    if not started or started.timestamp() > now:
        return {"due": True, "reason": "no_reliable_poll"}
    interval = interval_minutes(_activity(con, now - 30 * 86400, now), now)
    # Allow small launchd jitter so a slightly early tick doesn't double the wait.
    elapsed = now - started.timestamp()
    return {"due": elapsed >= interval * 60 - 30, "interval_min": interval,
            "elapsed_sec": int(elapsed)}


def sink_cadence(days=14, db_path=None):
    from .cadence import replay
    if not 1 <= days <= 90:
        raise config.CliError({"error": "days", "message": "Choose 1 to 90 days."})
    now = time.time()
    end = int(now // 900) * 900
    start = end - days * 86400
    con = open_sink_db(db_path, read_only=True)
    try:
        con.execute("BEGIN")
        observed = dict(con.execute("""
            SELECT count(*) AS polls, coalesce(sum(messages_upserted=0),0) AS zero_write_polls,
                   coalesce(sum(api_calls),0) AS recorded_calls,
                   coalesce(sum(CASE WHEN messages_upserted=0 THEN api_calls ELSE 0 END),0) AS zero_write_calls,
                   min(started_at) AS first_poll, max(started_at) AS last_poll
            FROM sync_runs WHERE mode='scheduled' AND status='ok' AND started_at>=? AND started_at<?
        """, tuple(datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") for t in (start,end))).fetchone())
        events = _activity(con, start - 30 * 86400, end)
        plan = _poll_plan(con, now)
    finally:
        con.close()
    return {"days": days, "end_epoch": end, "observed": observed, "plan": plan,
            "simulation": replay(events, start, end)}


def _recent_snapshot(con):
    con.execute("BEGIN")
    last = _last_poll(con)
    started = config.parse_sent_at(last["started_at"]) if last else None
    now = datetime.now(timezone.utc)
    age = int((now - started).total_seconds()) if started else None
    return dict(last) if last else None, age, now


def sink_recent(since="24h", chat="", mentions=False, limit=20, chars=180, db_path=None,
                *, cursor="", max_age_sec=None, compact=False, etag=False, if_none_match=None):
    con = open_sink_db(db_path, read_only=True)
    try:
        return _recent_page(con, *_recent_snapshot(con), since=since, chat=chat, mentions=mentions,
                            limit=limit, chars=chars, cursor=cursor, max_age_sec=max_age_sec,
                            compact=compact, etag=etag, if_none_match=if_none_match)
    finally:
        con.close()


def sink_batch(raw: bytes, db_path=None):
    try:
        requests = batch.parse_batch(raw)
    except ValueError as exc:
        raise config.CliError({"error": "batch", "message": str(exc)}) from None
    con = open_sink_db(db_path, read_only=True)
    try:
        snapshot = _recent_snapshot(con)
        results = []
        for index, request in enumerate(requests):
            try:
                results.append(_recent_page(con, *snapshot, compact=True, etag=True, **request))
            except config.CliError as exc:
                raise config.CliError({**exc.payload, "index": index}) from None
        return {"engine": "batch", "api_calls": 0, "results": results}
    finally:
        con.close()


def _recent_page(con, poll, age, now, *, since="24h", chat="", mentions=False, limit=20, chars=180,
                 cursor="", max_age_sec=None, compact=False, etag=False, if_none_match=None):
    try:
        cutoff = config.parse_since_cutoff(since, now=now)
    except (OverflowError, ValueError):
        raise config.CliError({"error": "since", "message": "Time range out of bounds."}) from None
    conditions = ["m.deleted=0", "m.sent_ts_ms>=?"]
    params = [int(cutoff.timestamp()*1000) if cutoff else 0]
    if chat:
        conditions.append("m.chat_id=?")
        params.append(chat)
    if mentions:
        conditions.append("m.mentions_me=1")
    if cursor:
        try:
            ts, cid, mid = agent_read.decode_cursor(cursor)
        except (ValueError, RecursionError):
            raise config.CliError({"error": "cursor", "message": "Use the previous next_cursor."}) from None
        conditions.append("""(m.sent_ts_ms < ? OR (m.sent_ts_ms = ? AND
                          (m.chat_id > ? OR (m.chat_id = ? AND m.message_id < ?))))""")
        params.extend([ts, ts, cid, cid, mid])
    state = agent_read.freshness(poll, age, 900 if max_age_sec is None else max_age_sec)
    withheld = max_age_sec is not None and state != "fresh"
    meta = {"sink": True, "engine": "recent", "api_calls": 0,
            "last_poll": poll, "poll_age_sec": age, "freshness": state,
            "withheld": withheld, "next_cursor": None}
    rows = [] if withheld else con.execute(f"""
        SELECT m.sent_ts_ms AS ts_ms, m.chat_id AS chat, c.title AS chat_title, m.message_id AS id,
               m.sent_at, m.sender_name AS sender, m.mentions_me, m.attachment_count,
               substr(m.text_readable,1,?) AS text, length(m.text_readable)>? AS truncated
        FROM messages m LEFT JOIN chats c ON c.chat_id=m.chat_id
        WHERE {' AND '.join(conditions)}
        ORDER BY m.sent_ts_ms DESC, m.chat_id, m.message_id DESC LIMIT ?
    """, (chars, chars, *params, limit+1)).fetchall()
    if len(rows) > limit:
        meta["next_cursor"] = agent_read.encode_cursor(dict(rows[limit-1]))
    messages = [dict(row) for row in rows[:limit]]
    for message in messages:
        del message["ts_ms"]
    payload = {**meta, "has_more": len(rows) > limit, "count": len(messages), "messages": messages}
    if etag or if_none_match is not None:
        payload = agent_read.conditional(payload, if_none_match)
        if payload.get("unchanged"):
            return payload
    return agent_read.compact(payload) if compact else payload


def run_sink_sync(
    account_query: str = "",
    max_chats: int = 60,
    max_chat_pages: int = 2,
    max_msg_pages_per_chat: int = 3,
    force: bool = False,
    reconcile_hours: int = 0,
    scheduled: bool = False,
    dry_run: bool = False,
    db_path: str | None = None,
    adaptive: bool = False,
) -> dict:
    started_at = _now_iso()
    t0 = time.monotonic()
    plan = {
        "ok": True, "dry_run": bool(dry_run),
        "mode": "scheduled" if scheduled else "incremental",
        "db_path": db_path or SINK_DB_PATH,
        "max_chats": max_chats, "max_chat_pages": max_chat_pages,
        "force": bool(force), "reconcile_hours": reconcile_hours,
    }
    attempts_before = http.api_breakdown()
    learn = scheduled and adaptive and not (force or reconcile_hours or account_query)
    if dry_run:
        if learn and os.path.isfile(db_path or SINK_DB_PATH):
            con = open_sink_db(db_path, read_only=True)
            try:
                plan["cadence"] = _poll_plan(con, time.time())
            finally:
                con.close()
        return plan

    with _SyncLock() as acquired:
        if not acquired:
            return {**plan, "status": "skipped_locked", "message": "Another ms-teams sink sync is already running."}
        con = open_sink_db(db_path)
        try:
            if scheduled and _should_pause_for_2fa(con):
                return {**plan, "status": "paused_2fa", "message": "Paused after interactive_login_required; run 'ms-teams login' to resume."}

            if learn:
                plan["cadence"] = _poll_plan(con, time.time())
                if not plan["cadence"]["due"]:
                    return {**plan, "status": "skipped_quiet", "api_calls": 0}

            run_id = con.execute("INSERT INTO sync_runs(started_at, mode, status) VALUES (?, ?, 'running')", (started_at, plan["mode"])).lastrowid
            con.commit()

            api_calls = chats_scanned = chats_updated = msgs_upserted = atts_indexed = 0
            account_upn = ""
            try:
                session = sess_mod.current_session(auth.load_accounts(), account_query)
                account_upn = session.account["upn"]
                me_oid = (session.me or "").lower()
                _seed_session_profiles_from_db(con, session)

                existing_chats = {
                    r["chat_id"]: dict(r)
                    for r in con.execute("SELECT chat_id, sync_high_watermark_id, horizon_read_id, last_message_id, last_message_at, title,topic FROM chats WHERE account_upn=?", (account_upn,)).fetchall()
                }

                gaps = {r["chat_id"]:dict(r) for r in con.execute(
                    "SELECT * FROM catchup WHERE account_upn=?", (account_upn,))}
                recovering = recovery.interrupted(con,account_upn,run_id) or bool(gaps)
                if learn and recovering and max_chats==60 and max_chat_pages==2:
                    # On resume inspect the whole second page already being fetched.
                    max_chats = 100
                    plan["max_chats"] = max_chats
                raw_convs = []
                first_ids = set()
                pages = 0
                for page in session.iter_pages(page_size=50, max_pages=max_chat_pages):
                    pages += 1
                    if pages == 1:
                        first_ids = {c.get("id") for c in page}
                    api_calls += 1
                    raw_convs.extend(page)
                    if len(raw_convs) >= max_chats:
                        break
                raw_convs = raw_convs[:max_chats]
                chats_scanned = len(raw_convs)

                summaries = []
                now = time.time()
                misses = {}
                skipped_profiles = set()
                for conv in raw_convs:
                    cid = conv.get("id") or ""
                    if not cid or cid == "48:notifications":
                        continue
                    s = session.summarize(conv)
                    horizon_raw = str((conv.get("properties") or {}).get("consumptionhorizon") or "")
                    s["horizon_read_id"] = horizon_raw.split(";", 1)[0] if horizon_raw else ""
                    summaries.append(s)
                    oid = s["other_oid"]
                    if s["kind"] != "1:1" or not oid or oid in session.profiles:
                        continue
                    key = sync_budget.cache_key("profile_miss", account_upn, oid)
                    if learn and not sync_budget.profile_retry_due(migrations.read_meta(con, key), now, learn):
                        skipped_profiles.add(oid)
                        continue
                    misses[oid] = key

                # Preserve existing title/email when skipping a failed directory lookup.
                session.hydrate([s for s in summaries if s["kind"] == "1:1"
                                 and s["other_oid"] not in skipped_profiles])
                api_calls += len(misses)
                if learn:
                    for oid, key in misses.items():
                        if session.profiles.get(oid):
                            con.execute("DELETE FROM schema_meta WHERE key=?", (key,))
                        elif oid in session.profiles:
                            con.execute("INSERT OR REPLACE INTO schema_meta(key,value) VALUES (?,?)",
                                        (key, str(now)))
                _persist_session_profiles(con, session)

                folder_map: dict[str, dict] = {}
                folders_synced = 0
                folder_key = sync_budget.cache_key("folders", account_upn)
                refresh_folders = sync_budget.folder_due(migrations.read_meta(con, folder_key), now, learn)
                try:
                    raw_folders = sess_mod.fetch_conversation_folders(session.account) if refresh_folders else []
                    api_calls += int(refresh_folders)
                    folders_synced = len(raw_folders)
                    for f in raw_folders:
                        for cid in f["conversation_ids"]:
                            # Keep UserCreated folder name if a chat is also in Favorites, while preserving is_favorite=1
                            prev_f = folder_map.get(cid)
                            if prev_f is None:
                                folder_map[cid] = {
                                    "folder_id": f["id"],
                                    "folder_name": f["name"],
                                    "folder_type": f["folder_type"],
                                    "is_favorite": 1 if f["is_favorite"] else 0,
                                }
                            else:
                                if f["is_favorite"]:
                                    prev_f["is_favorite"] = 1
                                if f["folder_type"] == "UserCreated":
                                    prev_f["folder_id"] = f["id"]
                                    prev_f["folder_name"] = f["name"]
                                    prev_f["folder_type"] = f["folder_type"]
                except config.CliError:
                    raw_folders = []

                reconcile_cutoff = datetime.now(timezone.utc) - timedelta(hours=reconcile_hours) if reconcile_hours > 0 else None
                changed = []
                seen_cids = set()
                now_iso = _now_iso()
                for s in summaries:
                    cid = s["id"]
                    seen_cids.add(cid)
                    prev_hw = str((existing_chats.get(cid) or {}).get("sync_high_watermark_id") or "")
                    last_id, last_at = str(s.get("last_message_id") or ""), str(s.get("at") or "")
                    finfo = folder_map.get(cid)
                    con.execute(
                        """
                        INSERT INTO chats (
                            chat_id, account_upn, kind, title, topic, other_oid, other_email,
                            last_message_id, last_message_at, horizon_read_id, unread,
                            folder_id, folder_name, folder_type, is_favorite, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(chat_id) DO UPDATE SET
                            account_upn = excluded.account_upn,
                            kind = excluded.kind,
                            title = COALESCE(NULLIF(excluded.title, ''), chats.title),
                            topic = COALESCE(NULLIF(excluded.topic, ''), chats.topic),
                            other_oid = COALESCE(NULLIF(excluded.other_oid, ''), chats.other_oid),
                            other_email = COALESCE(NULLIF(excluded.other_email, ''), chats.other_email),
                            last_message_id = excluded.last_message_id,
                            last_message_at = excluded.last_message_at,
                            horizon_read_id = excluded.horizon_read_id,
                            unread = excluded.unread,
                            folder_id = CASE WHEN ? = 1 THEN excluded.folder_id ELSE chats.folder_id END,
                            folder_name = CASE WHEN ? = 1 THEN excluded.folder_name ELSE chats.folder_name END,
                            folder_type = CASE WHEN ? = 1 THEN excluded.folder_type ELSE chats.folder_type END,
                            is_favorite = CASE WHEN ? = 1 THEN excluded.is_favorite ELSE chats.is_favorite END,
                            updated_at = excluded.updated_at
                        """,
                        (
                            cid, account_upn, s["kind"], s["title"], s["topic"], s["other_oid"], s["email"],
                            last_id, last_at, s["horizon_read_id"], 1 if s["unread"] else 0,
                            finfo["folder_id"] if finfo else "",
                            finfo["folder_name"] if finfo else "",
                            finfo["folder_type"] if finfo else "",
                            finfo["is_favorite"] if finfo else 0,
                            now_iso,
                            1 if folders_synced else 0,
                            1 if folders_synced else 0,
                            1 if folders_synced else 0,
                            1 if folders_synced else 0,
                        ),
                    )
                    needs_pull = False
                    if force or not prev_hw:
                        needs_pull = bool(last_id or last_at)
                    elif last_id.isdigit() and prev_hw.isdigit() and int(last_id) > int(prev_hw):
                        needs_pull = True
                    elif last_id and last_id != prev_hw:
                        needs_pull = True
                    elif reconcile_cutoff is not None:
                        dt = config.parse_sent_at(last_at)
                        if dt is not None and dt >= reconcile_cutoff:
                            needs_pull = True
                    if needs_pull:
                        changed.append((cid, prev_hw, reconcile_cutoff is not None))

                first_changes, later_changes, later_pulls = recovery.observe(summaries,existing_chats,first_ids,changed)
                queued = {cid for cid,_,_ in changed}
                for cid in gaps:
                    if cid not in queued and cid in existing_chats:
                        changed.append((cid,existing_chats[cid]["sync_high_watermark_id"],False))
                # Also tag & include any Favorites/UserCreated folder chats outside top-N recent conversations
                if folders_synced:
                    for cid, finfo in folder_map.items():
                        if cid in seen_cids:
                            continue
                        prev = existing_chats.get(cid)
                        if prev:
                            con.execute(
                                """
                                UPDATE chats
                                SET folder_id = ?, folder_name = ?, folder_type = ?, is_favorite = ?, updated_at = ?
                                WHERE chat_id = ?
                                """,
                                (finfo["folder_id"], finfo["folder_name"], finfo["folder_type"], finfo["is_favorite"], now_iso, cid),
                            )
                        else:
                            # Fetch conversation summary once so folder chats outside recent-60 are indexed too
                            try:
                                conv = session.get(config.conversation_route(cid, account=session.account))
                                api_calls += 1
                                s = session.summarize(conv)
                                session.hydrate([s])
                                horizon_raw = str((conv.get("properties") or {}).get("consumptionhorizon") or "")
                                h_id = horizon_raw.split(";", 1)[0] if horizon_raw else ""
                                con.execute(
                                    """
                                    INSERT OR IGNORE INTO chats (
                                        chat_id, account_upn, kind, title, topic, other_oid, other_email,
                                        last_message_id, last_message_at, horizon_read_id, unread,
                                        folder_id, folder_name, folder_type, is_favorite, updated_at
                                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                                    """,
                                    (
                                        cid, account_upn, s["kind"], s["title"], s["topic"], s["other_oid"], s["email"],
                                        str(s.get("last_message_id") or ""), str(s.get("at") or ""), h_id,
                                        1 if s["unread"] else 0,
                                        finfo["folder_id"], finfo["folder_name"], finfo["folder_type"], finfo["is_favorite"],
                                        now_iso,
                                    ),
                                )
                                if s.get("last_message_id") or s.get("at"):
                                    changed.append((cid, "", False))
                            except config.CliError:
                                pass
                    # Clear stale folder tags on older DB chats no longer in any folder
                    active_folder_cids = set(folder_map.keys())
                    for existing_cid in existing_chats:
                        if existing_cid not in active_folder_cids and existing_cid not in seen_cids:
                            con.execute(
                                "UPDATE chats SET folder_id='', folder_name='', folder_type='', is_favorite=0 WHERE chat_id=? AND (folder_name != '' OR is_favorite != 0)",
                                (existing_cid,),
                            )
                    _persist_session_profiles(con, session)
                    # An empty result may mean CSA is unavailable. Never cache that as a success.
                    if learn:
                        con.execute("INSERT OR REPLACE INTO schema_meta(key,value) VALUES (?,?)",
                                    (folder_key, str(now)))
                con.commit()

                def pull_chat(item):
                    cid, prev_hw, is_reconcile = item
                    prev_hw_int = int(prev_hw) if (prev_hw.isdigit()) else 0
                    cursor = gaps[cid]["cursor"] if cid in gaps else ""
                    local_api, raw_rows, oldest_cursor, hit_watermark = 0, [], "", False
                    visited=set()
                    try:
                        for _ in range(max_msg_pages_per_chat):
                            visited.add(cursor)
                            page_rows, next_cursor = _fetch_raw_message_page(session, cid, limit=50, cursor=cursor)
                            if next_cursor and next_cursor in visited:
                                raise config.CliError({"error":"cursor_cycle"})
                            local_api += 1
                            for r in page_rows:
                                rid = str(r.get("id") or "")
                                if prev_hw_int and rid.isdigit() and int(rid) <= prev_hw_int:
                                    hit_watermark = True
                                    if not (is_reconcile or force):
                                        continue
                                raw_rows.append(r)
                            oldest_cursor = next_cursor or ""
                            if (hit_watermark and not (is_reconcile or force)) or not next_cursor:
                                break
                            cursor = next_cursor
                    except config.CliError as exc:
                        if exc.payload.get("error") in _FATAL_AUTH_ERRORS:
                            raise
                        return cid, [], "", local_api, False, {"chat_id": cid, "error": exc.payload.get("error"), "status": exc.payload.get("status")}
                    return cid, raw_rows, oldest_cursor, local_api, hit_watermark, None

                with ThreadPoolExecutor(max_workers=3) as pool:
                    pulled = list(pool.map(pull_chat, changed))

                chat_errors = []
                listed_heads = {s["id"]:str(s.get("last_message_id") or "") for s in summaries}
                empty_pages = 0
                for cid, raw_rows, oldest_cursor, local_api, hit_watermark, err in pulled:
                    api_calls += local_api
                    if err:
                        if cid in gaps and (err.get("status") in (400,404,410) or err.get("error")=="cursor_cycle"):
                            con.execute("DELETE FROM catchup WHERE account_upn=? AND chat_id=?",(account_upn,cid))
                        chat_errors.append(err)
                        continue
                    if not raw_rows and cid not in gaps and not oldest_cursor:
                        if not hit_watermark:
                            # A new chat may expose a summary but have no retrievable messages.
                            # Retry without establishing a false watermark or forcing every tick.
                            empty_pages += 1
                            prior = str(existing_chats.get(cid,{}).get("sync_high_watermark_id") or "")
                            head = listed_heads.get(cid,"")
                            if prior.isdigit() and head.isdigit() and int(head)>int(prior):
                                chat_errors.append({"chat_id":cid,"error":"empty_changed_page"})
                        continue
                    chats_updated += int(bool(raw_rows))
                    records, attachments, max_id_int = [], [], 0
                    for r in raw_rows:
                        rid = str(r.get("id") or "")
                        if not rid:
                            continue
                        if rid.isdigit() and int(rid) > max_id_int:
                            max_id_int = int(rid)
                        rec, atts = parse_message_for_sink(r, cid, account_upn, me_oid)
                        records.append(rec)
                        attachments.extend(atts)
                    u_m, u_a = upsert_messages_and_attachments(con, records, attachments)
                    msgs_upserted += u_m
                    atts_indexed += u_a
                    _record_senders_to_people(con, records)

                    cur_row = con.execute("SELECT sync_high_watermark_id, sync_low_watermark_cursor FROM chats WHERE chat_id = ?", (cid,)).fetchone()
                    cur_hw = str(cur_row["sync_high_watermark_id"] or "") if cur_row else ""
                    new_hw,pending = recovery.save_progress(con,account_upn,cid,cur_hw,max_id_int,
                        oldest_cursor,hit_watermark,gaps.get(cid))
                    if pending:
                        chat_errors.append({"chat_id":cid,"error":"catchup_pending"})
                    elif cid in gaps:
                        last_seen=listed_heads.get(cid,existing_chats[cid]["last_message_id"] or "")
                        if last_seen.isdigit() and int(last_seen)>int(new_hw or 0):
                            chat_errors.append({"chat_id":cid,"error":"catchup_head_pending"})
                    cur_low = str(cur_row["sync_low_watermark_cursor"] or "") if cur_row else ""
                    new_low = cur_low or (oldest_cursor if not cur_hw else "")
                    backfill_done = 1 if (not cur_low and not oldest_cursor and not hit_watermark) else 0
                    con.execute(
                        """
                        UPDATE chats
                        SET sync_high_watermark_id = ?, sync_low_watermark_cursor = ?,
                            backfill_done = CASE WHEN backfill_done = 1 THEN 1 ELSE ? END, updated_at = ?
                        WHERE chat_id = ?
                        """,
                        (new_hw, new_low, backfill_done, _now_iso(), cid),
                    )
                con.commit()

                unfinished=con.execute("SELECT count(*) FROM catchup WHERE account_upn=?",(account_upn,)).fetchone()[0]
                observation=dict(pages=pages,first_changed=first_changes,later_changed=later_changes,
                                 later_pulls=later_pulls,recovery=bool(recovering),gaps=unfinished)
                con.execute("INSERT INTO page_observations VALUES(?,?,?,?,?,?,?)",
                            (run_id,pages,first_changes,later_changes,later_pulls,int(recovering),unfinished))
                duration_ms = int((time.monotonic() - t0) * 1000)
                con.execute(
                    """
                    UPDATE sync_runs
                    SET finished_at = ?, account_upn = ?, chats_scanned = ?, chats_updated = ?,
                        messages_upserted = ?, attachments_indexed = ?, api_calls = ?, duration_ms = ?, status = ?
                    WHERE run_id = ?
                    """,
                    (_now_iso(), account_upn, chats_scanned, chats_updated, msgs_upserted, atts_indexed, api_calls, duration_ms,
                     "partial" if chat_errors else "ok", run_id),
                )
                con.commit()
                return {
                    **plan, "run_id": run_id, "status": "partial" if chat_errors else "ok", "account": account_upn,
                    "chats_scanned": chats_scanned, "chats_changed": len(changed), "chats_updated": chats_updated,
                    "messages_upserted": msgs_upserted, "attachments_indexed": atts_indexed,
                    "folders_synced": folders_synced, "pagination_shadow":observation, "empty_message_pages":empty_pages,
                    "attempts_by_purpose":dict(http.api_breakdown()-attempts_before),
                    "folder_cache_hit": not refresh_folders, "profile_lookups_skipped": len(skipped_profiles),
                    "api_calls": api_calls, "duration_ms": duration_ms, "chat_errors": chat_errors,
                }
            except config.CliError as exc:
                duration_ms = int((time.monotonic() - t0) * 1000)
                err_code = exc.payload.get("error") or "error"
                run_status = "auth_required" if err_code == "interactive_login_required" else "error"
                con.execute(
                    """
                    UPDATE sync_runs
                    SET finished_at = ?, account_upn = ?, chats_scanned = ?, chats_updated = ?,
                        messages_upserted = ?, attachments_indexed = ?, api_calls = ?,
                        duration_ms = ?, status = ?, error = ?
                    WHERE run_id = ?
                    """,
                    (_now_iso(), account_upn, chats_scanned, chats_updated, msgs_upserted, atts_indexed,
                     api_calls, duration_ms, run_status, f"{err_code}: {exc.payload.get('message', '')}"[:240], run_id),
                )
                con.commit()
                raise
        finally:
            con.close()


def run_sink_backfill(
    days: int = 30,
    chat_id: str = "",
    account_query: str = "",
    max_chats: int = 25,
    max_pages_per_chat: int = 10,
    dry_run: bool = False,
    db_path: str | None = None,
) -> dict:
    cutoff = datetime.now(timezone.utc) - timedelta(days=max(days, 1))
    plan = {
        "ok": True, "dry_run": bool(dry_run), "mode": "backfill",
        "db_path": db_path or SINK_DB_PATH, "days": days,
        "cutoff_utc": cutoff.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "chat": chat_id or "(all incomplete chats)",
        "max_chats": max_chats, "max_pages_per_chat": max_pages_per_chat,
    }
    if dry_run:
        return plan

    started_at, t0 = _now_iso(), time.monotonic()
    with _SyncLock() as acquired:
        if not acquired:
            return {**plan, "status": "skipped_locked", "message": "Another ms-teams sink sync is already running."}
        con = open_sink_db(db_path)
        try:
            session = sess_mod.current_session(auth.load_accounts(), account_query)
            account_upn = session.account["upn"]
            me_oid = (session.me or "").lower()
            run_id = con.execute(
                "INSERT INTO sync_runs(started_at, mode, account_upn, status) VALUES (?, 'backfill', ?, 'running')",
                (started_at, account_upn),
            ).lastrowid
            con.commit()

            if chat_id:
                targets = con.execute("SELECT chat_id, sync_low_watermark_cursor FROM chats WHERE chat_id = ?", (chat_id,)).fetchall()
                if not targets:
                    con.execute("INSERT OR IGNORE INTO chats(chat_id, account_upn, updated_at) VALUES (?, ?, ?)", (chat_id, account_upn, _now_iso()))
                    con.commit()
                    targets = [{"chat_id": chat_id, "sync_low_watermark_cursor": ""}]
            else:
                targets = con.execute(
                    "SELECT chat_id, sync_low_watermark_cursor FROM chats WHERE backfill_done = 0 AND chat_id != '48:notifications' ORDER BY last_message_at DESC LIMIT ?",
                    (max_chats,),
                ).fetchall()

            api_calls = chats_updated = msgs_upserted = atts_indexed = 0
            chat_errors = []
            for row in targets:
                cid = row["chat_id"]
                cursor = row["sync_low_watermark_cursor"] or ""
                reached_end, chat_msgs, max_id_int = False, 0, 0
                try:
                    for _ in range(max_pages_per_chat):
                        page_rows, next_cursor = _fetch_raw_message_page(session, cid, limit=50, cursor=cursor)
                        api_calls += 1
                        if not page_rows:
                            reached_end, cursor = True, ""
                            break
                        records, attachments, hit_cutoff = [], [], False
                        for r in page_rows:
                            rid = str(r.get("id") or "")
                            if not rid:
                                continue
                            if rid.isdigit() and int(rid) > max_id_int:
                                max_id_int = int(rid)
                            ts = config.parse_sent_at(r.get("originalarrivaltime") or r.get("composetime"))
                            if ts is not None and ts < cutoff:
                                hit_cutoff = True
                                continue
                            rec, atts = parse_message_for_sink(r, cid, account_upn, me_oid)
                            records.append(rec)
                            attachments.extend(atts)
                        if records:
                            u_m, u_a = upsert_messages_and_attachments(con, records, attachments)
                            _record_senders_to_people(con, records)
                            msgs_upserted += u_m
                            atts_indexed += u_a
                            chat_msgs += u_m
                        cursor = next_cursor or ""
                        if hit_cutoff or not cursor:
                            if not cursor:
                                reached_end = True
                            break
                except config.CliError as exc:
                    if exc.payload.get("error") in _FATAL_AUTH_ERRORS:
                        raise
                    chat_errors.append({"chat_id": cid, "error": exc.payload.get("error"), "status": exc.payload.get("status")})
                    continue
                if chat_msgs > 0:
                    chats_updated += 1
                hw_str = str(max_id_int) if max_id_int else ""
                con.execute(
                    """
                    UPDATE chats
                    SET sync_low_watermark_cursor = ?, backfill_done = ?,
                        sync_high_watermark_id = CASE WHEN sync_high_watermark_id = '' AND ? != '' THEN ? ELSE sync_high_watermark_id END,
                        updated_at = ?
                    WHERE chat_id = ?
                    """,
                    (cursor, 1 if reached_end else 0, hw_str, hw_str, _now_iso(), cid),
                )
                con.commit()

            duration_ms = int((time.monotonic() - t0) * 1000)
            con.execute(
                """
                UPDATE sync_runs
                SET finished_at = ?, chats_scanned = ?, chats_updated = ?, messages_upserted = ?,
                    attachments_indexed = ?, api_calls = ?, duration_ms = ?, status = 'ok'
                WHERE run_id = ?
                """,
                (_now_iso(), len(targets), chats_updated, msgs_upserted, atts_indexed, api_calls, duration_ms, run_id),
            )
            con.commit()
            return {
                **plan, "run_id": run_id, "status": "ok", "account": account_upn,
                "chats_scanned": len(targets), "chats_updated": chats_updated,
                "messages_upserted": msgs_upserted, "attachments_indexed": atts_indexed,
                "api_calls": api_calls, "duration_ms": duration_ms, "chat_errors": chat_errors,
            }
        finally:
            con.close()


def sink_status(db_path: str | None = None) -> dict:
    path = db_path or SINK_DB_PATH
    blob_count = blob_bytes = 0
    if os.path.isdir(SINK_BLOBS_DIR):
        for entry in os.scandir(SINK_BLOBS_DIR):
            if entry.is_file():
                blob_count += 1
                blob_bytes += entry.stat().st_size
    if not os.path.isfile(path):
        return {
            "exists": False, "db_path": path, "blobs_dir": SINK_BLOBS_DIR,
            "duckdb_version": getattr(_duckdb(), "__version__", None),
            "launchd_installed": os.path.isfile(LAUNCHD_PLIST),
            "message": "Sink DB not created yet. Run 'ms-teams sink sync' to initialize.",
        }
    con = open_sink_db(path, read_only=True)
    try:
        counts = {
            "chats": con.execute("SELECT COUNT(*) FROM chats").fetchone()[0],
            "unread_chats": con.execute("SELECT COUNT(*) FROM chats WHERE unread = 1").fetchone()[0],
            "messages": con.execute("SELECT COUNT(*) FROM messages WHERE deleted = 0").fetchone()[0],
            "people": con.execute("SELECT COUNT(*) FROM people").fetchone()[0],
            "attachments_total": con.execute("SELECT COUNT(*) FROM attachments").fetchone()[0],
            "attachments_downloaded": con.execute("SELECT COUNT(*) FROM attachments WHERE download_state = 'downloaded'").fetchone()[0],
        }
        span = con.execute("SELECT MIN(sent_at) AS oldest, MAX(sent_at) AS newest FROM messages WHERE deleted = 0 AND sent_at != ''").fetchone()
        last_run = con.execute("SELECT * FROM sync_runs ORDER BY run_id DESC LIMIT 1").fetchone()
        schema_ver = migrations.read_schema_version(con)
        views_synced = migrations.read_meta(con, "views_hash") == migrations.VIEWS_HASH
    finally:
        con.close()
    db_size = os.path.getsize(path) + (os.path.getsize(path + "-wal") if os.path.isfile(path + "-wal") else 0)
    return {
        "exists": True, "db_path": path, "db_size_bytes": db_size,
        "schema_version": schema_ver, "views_synced": views_synced,
        "blobs_dir": SINK_BLOBS_DIR, "blobs_count": blob_count, "blobs_size_bytes": blob_bytes,
        "duckdb_version": getattr(_duckdb(), "__version__", None),
        "launchd_installed": os.path.isfile(LAUNCHD_PLIST),
        "counts": counts,
        "oldest_message_at": span["oldest"] if span else None,
        "newest_message_at": span["newest"] if span else None,
        "last_run": dict(last_run) if last_run else None,
    }


def sink_search(
    query: str,
    chat: str = "",
    person: str = "",
    folder: str = "",
    favorites_only: bool = False,
    since: str = "",
    limit: int = 30,
    db_path: str | None = None,
) -> dict:
    q = (query or "").strip()
    if not q:
        raise config.CliError({"error": "query", "message": "Pass a non-empty search query."})
    path = db_path or SINK_DB_PATH
    if not os.path.isfile(path):
        raise config.CliError({"error": "no_sink", "message": "Sink DB does not exist yet. Run 'ms-teams sink sync' first."})
    con = open_sink_db(path, read_only=True)
    try:
        where, params = ["m.deleted = 0"], []
        use_fts = len(q) >= 3
        if use_fts:
            from_sql = "FROM messages_fts f JOIN messages m ON m.rowid = f.rowid LEFT JOIN chats c ON c.chat_id = m.chat_id"
            where.append("messages_fts MATCH ?")
            params.append('"' + q.replace('"', '""') + '"')
        else:
            from_sql = "FROM messages m LEFT JOIN chats c ON c.chat_id = m.chat_id"
            where.append("(m.text_readable LIKE ? OR m.sender_name LIKE ?)")
            params.extend([f"%{q}%", f"%{q}%"])
        if chat:
            where.append("(m.chat_id = ? OR lower(COALESCE(c.title, '')) LIKE ?)")
            params.extend([chat, f"%{chat.casefold()}%"])
        if person:
            where.append("(lower(m.sender_name) LIKE ? OR lower(m.sender_oid) = ?)")
            params.extend([f"%{person.casefold()}%", person.casefold()])
        if folder:
            where.append("lower(COALESCE(c.folder_name, '')) LIKE ?")
            params.append(f"%{folder.casefold()}%")
        if favorites_only:
            where.append("COALESCE(c.is_favorite, 0) = 1")
        if since:
            cutoff = config.parse_since_cutoff(since)
            if cutoff is not None:
                where.append("m.sent_ts_ms >= ?")
                params.append(int(cutoff.timestamp() * 1000))
        params.append(limit)
        rows = [
            dict(r) for r in con.execute(
                f"""
                SELECT m.chat_id, COALESCE(c.title, m.chat_id) AS chat_title,
                       COALESCE(c.folder_name, '') AS folder_name, COALESCE(c.is_favorite, 0) AS is_favorite,
                       m.message_id, m.sent_at, m.sender_name, m.sender_oid, m.from_me, m.mentions_me,
                       m.attachment_count, m.text_readable
                {from_sql}
                WHERE {' AND '.join(where)}
                ORDER BY m.sent_ts_ms DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
        ]
    finally:
        con.close()
    return {
        "sink": True, "query": q, "engine": "fts5-trigram" if use_fts else "like",
        "count": len(rows),
        "messages": [
            {
                "id": r["message_id"], "chat": r["chat_id"], "chat_title": r["chat_title"],
                "folder": r["folder_name"], "is_favorite": bool(r["is_favorite"]),
                "sent_at": r["sent_at"], "sender": r["sender_name"],
                "from_me": bool(r["from_me"]), "mentions_me": bool(r["mentions_me"]),
                "attachment_count": r["attachment_count"], "text": r["text_readable"],
            }
            for r in rows
        ],
    }


def _open_duckdb_attached(db_path: str, lock_external: bool = False):
    if _duckdb() is None:
        raise RuntimeError("duckdb Python package is not installed")
    con = _duckdb().connect(":memory:")
    try:
        con.execute("LOAD sqlite;")
    except Exception:
        con.execute("INSTALL sqlite; LOAD sqlite;")
    escaped = db_path.replace("'", "''")
    con.execute(f"ATTACH '{escaped}' AS sink (TYPE SQLITE, READ_ONLY);")
    for tbl in ("chats", "people", "messages", "attachments", "sync_runs"):
        con.execute(f"CREATE TEMP VIEW {tbl} AS SELECT * FROM sink.{tbl};")
    local = open_sink_db(db_path, read_only=True)
    try:
        tables = {r[0] for r in local.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        local.close()
    for name in ("outbound", "message_events", "page_observations", "scheduled_ticks", "tick_costs"):
        if name in tables:
            con.execute(f"CREATE TEMP VIEW {name} AS SELECT * FROM sink.{name}")
    con.execute("""
        CREATE TEMP VIEW v_daily_activity AS
        SELECT substr(sent_at, 1, 10) AS day_utc, COUNT(*) AS total_messages,
               SUM(CASE WHEN from_me = 1 THEN 1 ELSE 0 END) AS sent_messages,
               SUM(CASE WHEN from_me = 0 THEN 1 ELSE 0 END) AS received_messages,
               COUNT(DISTINCT chat_id) AS active_chats,
               SUM(CASE WHEN mentions_me = 1 THEN 1 ELSE 0 END) AS mentions_received,
               SUM(attachment_count) AS attachments
        FROM messages WHERE deleted = 0 AND sent_at != ''
        GROUP BY day_utc ORDER BY day_utc DESC;

        CREATE TEMP VIEW v_chat_stats AS
        SELECT c.chat_id, c.title, c.kind, c.folder_name, c.is_favorite, c.unread, COUNT(m.message_id) AS stored_messages,
               SUM(CASE WHEN m.from_me = 1 THEN 1 ELSE 0 END) AS sent_messages,
               SUM(CASE WHEN m.from_me = 0 THEN 1 ELSE 0 END) AS received_messages,
               SUM(m.attachment_count) AS attachment_count,
               MAX(m.sent_at) AS latest_stored_at, c.last_message_at
        FROM chats c LEFT JOIN messages m ON m.chat_id = c.chat_id AND m.deleted = 0
        GROUP BY c.chat_id, c.title, c.kind, c.folder_name, c.is_favorite, c.unread, c.last_message_at
        ORDER BY COALESCE(MAX(m.sent_at), c.last_message_at) DESC;

        CREATE TEMP VIEW v_folder_stats AS
        SELECT COALESCE(NULLIF(c.folder_name, ''), CASE WHEN c.is_favorite = 1 THEN 'Favorites' ELSE '(ungrouped)' END) AS folder_name,
               MAX(c.folder_type) AS folder_type,
               MAX(c.is_favorite) AS is_favorite,
               COUNT(DISTINCT c.chat_id) AS chat_count,
               SUM(CASE WHEN c.unread = 1 THEN 1 ELSE 0 END) AS unread_chats,
               COUNT(m.message_id) AS stored_messages,
               SUM(CASE WHEN m.from_me = 1 THEN 1 ELSE 0 END) AS sent_messages,
               SUM(CASE WHEN m.from_me = 0 THEN 1 ELSE 0 END) AS received_messages,
               SUM(COALESCE(m.attachment_count, 0)) AS attachment_count,
               MAX(COALESCE(m.sent_at, c.last_message_at)) AS last_active_at
        FROM chats c LEFT JOIN messages m ON m.chat_id = c.chat_id AND m.deleted = 0
        GROUP BY 1
        ORDER BY is_favorite DESC, stored_messages DESC;

        CREATE TEMP VIEW v_person_interactions AS
        SELECT m.sender_oid, COALESCE(NULLIF(p.display_name, ''), m.sender_name) AS name,
               COALESCE(p.email, '') AS email, COALESCE(p.dept_tag, '') AS dept_tag,
               COUNT(*) AS message_count, COUNT(DISTINCT m.chat_id) AS chat_count,
               SUM(m.attachment_count) AS attachment_count, MAX(m.sent_at) AS last_seen_at
        FROM messages m LEFT JOIN people p ON p.oid = m.sender_oid
        WHERE m.deleted = 0 AND m.from_me = 0
        GROUP BY m.sender_oid, name, email, dept_tag
        ORDER BY message_count DESC;

        CREATE TEMP VIEW v_unanswered AS
        SELECT c.chat_id, c.title, c.kind, c.folder_name, c.is_favorite, m.message_id, m.sender_name, m.sent_at, m.mentions_me,
               substr(m.text_readable, 1, 180) AS preview
        FROM messages m JOIN chats c ON c.chat_id = m.chat_id
        WHERE m.deleted = 0 AND m.from_me = 0 AND (m.mentions_me = 1 OR c.kind = '1:1')
          AND NOT EXISTS (
              SELECT 1 FROM messages r
              WHERE r.chat_id = m.chat_id AND r.from_me = 1 AND r.deleted = 0 AND r.sent_ts_ms > m.sent_ts_ms
          )
        ORDER BY m.sent_ts_ms DESC;
    """)
    if lock_external:
        con.execute("SET enable_external_access = false;")
    return con


def _strip_leading_sql_comments(sql: str) -> str:
    s = sql.lstrip()
    while True:
        if s.startswith("--"):
            nl = s.find("\n")
            s = "" if nl == -1 else s[nl + 1 :].lstrip()
        elif s.startswith("/*"):
            end = s.find("*/")
            if end == -1:
                raise ValueError("Unterminated SQL block comment.")
            s = s[end + 2 :].lstrip()
        else:
            break
    return s


def _validate_readonly_sql(sql: str) -> str:
    cleaned = _strip_leading_sql_comments((sql or "").strip()).rstrip(";").strip()
    if not cleaned:
        raise ValueError("Empty SQL query.")
    if ";" in cleaned:
        raise ValueError("Only a single read-only SELECT/WITH/DESCRIBE/EXPLAIN statement is allowed.")
    first = cleaned.split(None, 1)[0].upper()
    if first not in ("SELECT", "WITH", "EXPLAIN", "DESCRIBE", "SHOW", "SUMMARIZE"):
        raise ValueError(f"Only read-only queries are allowed (got '{first}').")
    return cleaned


def sink_query(sql: str, engine: str = "duckdb", limit: int = 200, db_path: str | None = None) -> dict:
    path = db_path or SINK_DB_PATH
    if not os.path.isfile(path):
        raise config.CliError({"error": "no_sink", "message": "Sink DB does not exist yet. Run 'ms-teams sink sync' first."})
    try:
        cleaned = _validate_readonly_sql(sql)
    except ValueError as exc:
        raise config.CliError({"error": "sql", "message": str(exc)}) from exc

    if engine == "duckdb":
        if _duckdb() is None:
            raise config.CliError({"error": "no_duckdb", "message": "duckdb is not installed in this venv. Re-run install.sh or pass --engine sqlite."})
        dcon = _open_duckdb_attached(path, lock_external=True)
        try:
            rel = dcon.execute(cleaned)
            cols = [desc[0] for desc in (rel.description or [])]
            fetched = rel.fetchmany(limit + 1)
            rows = [dict(zip(cols, r)) for r in fetched[:limit]]
        except Exception as exc:
            raise config.CliError({"error": "sql", "message": str(exc)}) from exc
        finally:
            dcon.close()
        return {"engine": "duckdb", "columns": cols, "count": len(rows), "truncated": len(fetched) > limit, "rows": rows}

    scon = open_sink_db(path, read_only=True)
    try:
        cur = scon.execute(cleaned)
        cols = [desc[0] for desc in (cur.description or [])]
        fetched = cur.fetchmany(limit + 1)
        rows = [dict(zip(cols, tuple(r))) for r in fetched[:limit]]
    except sqlite3.Error as exc:
        raise config.CliError({"error": "sql", "message": str(exc)}) from exc
    finally:
        scon.close()
    return {"engine": "sqlite", "columns": cols, "count": len(rows), "truncated": len(fetched) > limit, "rows": rows}


def sink_stats(days: int = 30, by: str = "overview", limit: int = 15, engine: str = "duckdb", db_path: str | None = None) -> dict:
    path = db_path or SINK_DB_PATH
    if not os.path.isfile(path):
        raise config.CliError({"error": "no_sink", "message": "Sink DB does not exist yet. Run 'ms-teams sink sync' first."})
    cutoff_ms = int((datetime.now(timezone.utc) - timedelta(days=max(days, 1))).timestamp() * 1000)
    eng = "duckdb" if (engine == "duckdb" and _duckdb() is not None) else "sqlite"

    def run_sql(sql_text: str):
        return sink_query(sql_text, engine=eng, limit=limit, db_path=path)["rows"]

    if by == "day":
        rows = run_sql(f"""
            SELECT substr(sent_at, 1, 10) AS day_utc, COUNT(*) AS total,
                   SUM(CASE WHEN from_me = 1 THEN 1 ELSE 0 END) AS sent,
                   SUM(CASE WHEN from_me = 0 THEN 1 ELSE 0 END) AS received,
                   COUNT(DISTINCT chat_id) AS active_chats,
                   SUM(CASE WHEN mentions_me = 1 THEN 1 ELSE 0 END) AS mentions_me,
                   SUM(attachment_count) AS attachments
            FROM messages WHERE deleted = 0 AND sent_ts_ms >= {cutoff_ms} AND sent_at != ''
            GROUP BY day_utc ORDER BY day_utc DESC
        """)
        return {"days": days, "by": by, "engine": eng, "rows": rows}
    if by == "chat":
        rows = run_sql(f"""
            SELECT m.chat_id, COALESCE(NULLIF(c.title, ''), m.chat_id) AS title, COALESCE(c.kind, 'chat') AS kind,
                   COUNT(*) AS total,
                   SUM(CASE WHEN m.from_me = 1 THEN 1 ELSE 0 END) AS sent,
                   SUM(CASE WHEN m.from_me = 0 THEN 1 ELSE 0 END) AS received,
                   SUM(m.attachment_count) AS attachments, MAX(m.sent_at) AS last_at
            FROM messages m LEFT JOIN chats c ON c.chat_id = m.chat_id
            WHERE m.deleted = 0 AND m.sent_ts_ms >= {cutoff_ms}
            GROUP BY m.chat_id, title, kind ORDER BY total DESC
        """)
        return {"days": days, "by": by, "engine": eng, "rows": rows}
    if by == "person":
        rows = run_sql(f"""
            SELECT COALESCE(NULLIF(p.display_name, ''), m.sender_name) AS name,
                   COALESCE(p.email, '') AS email, COALESCE(p.dept_tag, '') AS dept_tag,
                   COUNT(*) AS total, COUNT(DISTINCT m.chat_id) AS chats,
                   SUM(m.attachment_count) AS attachments, MAX(m.sent_at) AS last_at
            FROM messages m LEFT JOIN people p ON p.oid = m.sender_oid
            WHERE m.deleted = 0 AND m.from_me = 0 AND m.sent_ts_ms >= {cutoff_ms}
            GROUP BY name, email, dept_tag ORDER BY total DESC
        """)
        return {"days": days, "by": by, "engine": eng, "rows": rows}
    if by == "folder":
        rows = run_sql(f"""
            SELECT COALESCE(NULLIF(c.folder_name, ''), CASE WHEN c.is_favorite = 1 THEN 'Favorites' ELSE '(ungrouped)' END) AS folder_label,
                   MAX(COALESCE(c.is_favorite, 0)) AS is_favorite,
                   COUNT(DISTINCT c.chat_id) AS chats,
                   COUNT(m.message_id) AS total,
                   SUM(CASE WHEN m.from_me = 1 THEN 1 ELSE 0 END) AS sent,
                   SUM(CASE WHEN m.from_me = 0 THEN 1 ELSE 0 END) AS received,
                   SUM(COALESCE(m.attachment_count, 0)) AS attachments,
                   MAX(COALESCE(m.sent_at, c.last_message_at)) AS last_at
            FROM chats c
            LEFT JOIN messages m ON m.chat_id = c.chat_id AND m.deleted = 0 AND m.sent_ts_ms >= {cutoff_ms}
            GROUP BY 1
            ORDER BY is_favorite DESC, total DESC
        """)
        return {"days": days, "by": by, "engine": eng, "rows": rows}
    if by == "dept":
        rows = run_sql(f"""
            SELECT COALESCE(NULLIF(p.dept_tag, ''), '(other)') AS dept_tag,
                   COUNT(*) AS total, COUNT(DISTINCT m.sender_oid) AS people, COUNT(DISTINCT m.chat_id) AS chats
            FROM messages m LEFT JOIN people p ON p.oid = m.sender_oid
            WHERE m.deleted = 0 AND m.from_me = 0 AND m.sent_ts_ms >= {cutoff_ms}
            GROUP BY dept_tag ORDER BY total DESC
        """)
        return {"days": days, "by": by, "engine": eng, "rows": rows}
    if by == "latency":
        if eng != "duckdb":
            raise config.CliError({"error": "no_duckdb", "message": "Response latency quantiles require DuckDB."})
        rows = run_sql(f"""
            WITH ordered AS (
                SELECT chat_id, from_me, sent_ts_ms,
                       LAG(from_me) OVER (PARTITION BY chat_id ORDER BY sent_ts_ms) AS prev_from_me,
                       LAG(sent_ts_ms) OVER (PARTITION BY chat_id ORDER BY sent_ts_ms) AS prev_ts_ms
                FROM messages WHERE deleted = 0 AND sent_ts_ms >= {cutoff_ms}
            ),
            replies AS (
                SELECT chat_id, (sent_ts_ms - prev_ts_ms) / 60000.0 AS reply_min
                FROM ordered
                WHERE from_me = 1 AND prev_from_me = 0 AND sent_ts_ms > prev_ts_ms
                  AND (sent_ts_ms - prev_ts_ms) <= 86400000
            )
            SELECT r.chat_id, COALESCE(NULLIF(c.title, ''), r.chat_id) AS title,
                   COUNT(*) AS reply_samples,
                   ROUND(QUANTILE_CONT(r.reply_min, 0.5), 1) AS median_reply_min,
                   ROUND(QUANTILE_CONT(r.reply_min, 0.9), 1) AS p90_reply_min
            FROM replies r LEFT JOIN chats c ON c.chat_id = r.chat_id
            GROUP BY r.chat_id, title ORDER BY reply_samples DESC
        """)
        return {"days": days, "by": by, "engine": "duckdb", "rows": rows}

    summary = run_sql(f"""
        SELECT COUNT(*) AS total_messages,
               SUM(CASE WHEN from_me = 1 THEN 1 ELSE 0 END) AS sent_messages,
               SUM(CASE WHEN from_me = 0 THEN 1 ELSE 0 END) AS received_messages,
               COUNT(DISTINCT chat_id) AS active_chats,
               COUNT(DISTINCT CASE WHEN from_me = 0 THEN sender_oid END) AS unique_senders,
               SUM(CASE WHEN mentions_me = 1 THEN 1 ELSE 0 END) AS mentions_received,
               SUM(attachment_count) AS attachments, SUM(link_count) AS links,
               ROUND(AVG(char_count), 1) AS avg_chars
        FROM messages WHERE deleted = 0 AND sent_ts_ms >= {cutoff_ms}
    """)
    return {
        "days": days, "by": "overview", "engine": eng,
        "summary": summary[0] if summary else {},
        "top_chats": sink_stats(days=days, by="chat", limit=5, engine=engine, db_path=path)["rows"],
        "top_people": sink_stats(days=days, by="person", limit=5, engine=engine, db_path=path)["rows"],
    }


def sink_fetch_attachment(
    attachment_id: str = "",
    chat_id: str = "",
    message_id: str = "",
    out_dir: str = "",
    account_query: str = "",
    dry_run: bool = False,
    db_path: str | None = None,
) -> dict:
    path = db_path or SINK_DB_PATH
    if not os.path.isfile(path):
        raise config.CliError({"error": "no_sink", "message": "Sink DB does not exist yet. Run 'ms-teams sink sync' first."})
    con = open_sink_db(path)
    try:
        if attachment_id:
            rows = con.execute("SELECT * FROM attachments WHERE attachment_id = ?", (attachment_id,)).fetchall()
        elif chat_id and message_id:
            rows = con.execute("SELECT * FROM attachments WHERE chat_id = ? AND message_id = ?", (chat_id, message_id)).fetchall()
        elif message_id:
            rows = con.execute("SELECT * FROM attachments WHERE message_id = ?", (message_id,)).fetchall()
        else:
            raise config.CliError({"error": "args", "message": "Pass --attachment <id> or --message <id>."})
        if not rows:
            raise config.CliError({"error": "not_found", "message": "No matching attachments found in sink DB."})

        blobs_root = os.path.abspath(os.path.expanduser(out_dir)) if out_dir else SINK_BLOBS_DIR
        if dry_run:
            return {
                "ok": True, "dry_run": True, "blobs_dir": blobs_root,
                "attachments": [
                    {"attachment_id": r["attachment_id"], "name": r["name"], "kind": r["kind"],
                     "download_state": r["download_state"], "local_path": r["local_path"]}
                    for r in rows
                ],
            }

        os.makedirs(blobs_root, mode=0o700, exist_ok=True)
        session = jars = None
        results = []
        for r in rows:
            if r["download_state"] == "downloaded" and r["local_path"] and os.path.isfile(r["local_path"]):
                results.append({
                    "attachment_id": r["attachment_id"], "name": r["name"], "kind": r["kind"],
                    "cached": True, "size_bytes": r["size_bytes"], "sha256": r["sha256"], "path": r["local_path"],
                })
                continue
            if session is None:
                session = sess_mod.current_session(auth.load_accounts(), account_query)
            if r["kind"] == "image":
                data = files.download_ams_image(session.account["ic3"]["token"], {"id": r["ams_id"], "name": r["name"], "url": r["remote_url"]})
            else:
                if jars is None:
                    jars = files.load_sharepoint_jars()
                data = files.download_sharepoint_file(jars, {
                    "name": r["name"], "share_url": r["share_url"],
                    "object_url": r["object_url"] or r["remote_url"], "base_url": r["base_url"],
                })
            digest = hashlib.sha256(data).hexdigest()
            safe_name = os.path.basename(r["name"] or "attachment") or "attachment"
            dest = os.path.join(blobs_root, f"{digest[:16]}-{safe_name}")
            if not os.path.isfile(dest):
                with open(dest, "wb") as handle:
                    handle.write(data)
                try:
                    os.chmod(dest, 0o600)
                except OSError:
                    pass
            con.execute(
                "UPDATE attachments SET download_state = 'downloaded', local_path = ?, sha256 = ?, size_bytes = ?, downloaded_at = ? WHERE attachment_id = ?",
                (dest, digest, len(data), _now_iso(), r["attachment_id"]),
            )
            con.commit()
            results.append({
                "attachment_id": r["attachment_id"], "name": r["name"], "kind": r["kind"],
                "cached": False, "size_bytes": len(data), "sha256": digest, "path": dest,
            })
        return {"ok": True, "dry_run": False, "saved": results}
    finally:
        con.close()


def sink_export(
    out_path: str,
    fmt: str = "parquet",
    table: str = "messages",
    since: str = "",
    dry_run: bool = False,
    db_path: str | None = None,
) -> dict:
    allowed_tables = {"messages", "chats", "people", "attachments", "sync_runs"}
    if table not in allowed_tables:
        raise config.CliError({"error": "table", "message": f"Choose table from: {', '.join(sorted(allowed_tables))}"})
    path = db_path or SINK_DB_PATH
    if not os.path.isfile(path):
        raise config.CliError({"error": "no_sink", "message": "Sink DB does not exist yet. Run 'ms-teams sink sync' first."})
    dest = os.path.abspath(os.path.expanduser(out_path))
    plan = {"ok": True, "dry_run": bool(dry_run), "format": fmt, "table": table, "out": dest}
    if dry_run:
        return plan
    os.makedirs(os.path.dirname(dest) or ".", exist_ok=True)
    where = ""
    if table == "messages" and since:
        cutoff = config.parse_since_cutoff(since)
        if cutoff is not None:
            where = f" WHERE sent_ts_ms >= {int(cutoff.timestamp() * 1000)}"

    if fmt == "parquet":
        if _duckdb() is None:
            raise config.CliError({"error": "no_duckdb", "message": "Parquet export requires DuckDB."})
        dcon = _open_duckdb_attached(path, lock_external=False)
        try:
            escaped_dest = dest.replace("'", "''")
            dcon.execute(f"COPY (SELECT * FROM {table}{where}) TO '{escaped_dest}' (FORMAT PARQUET);")
            count = dcon.execute(f"SELECT COUNT(*) FROM {table}{where}").fetchone()[0]
        finally:
            dcon.close()
        return {**plan, "rows": count, "size_bytes": os.path.getsize(dest)}

    scon = open_sink_db(path, read_only=True)
    count = 0
    try:
        with open(dest, "w", encoding="utf-8") as handle:
            for row in scon.execute(f"SELECT * FROM {table}{where}"):
                handle.write(json.dumps(dict(row), ensure_ascii=False) + "\n")
                count += 1
    finally:
        scon.close()
    return {**plan, "rows": count, "size_bytes": os.path.getsize(dest)}


def sink_schedule(action: str = "status", interval_sec: int = 900, dry_run: bool = False, adaptive: bool = False) -> dict:
    bin_path = os.path.expanduser("~/.local/bin/ms-teams")
    if action == "status":
        loaded = False
        if os.path.isfile(LAUNCHD_PLIST):
            loaded = subprocess.run(["launchctl", "list", LAUNCHD_LABEL], capture_output=True, text=True).returncode == 0
        interval = None
        adaptive = False
        if os.path.isfile(LAUNCHD_PLIST):
            try:
                with open(LAUNCHD_PLIST, "rb") as handle:
                    job = plistlib.load(handle)
                    interval = job.get("StartInterval")
                    adaptive = "--adaptive" in job.get("ProgramArguments", [])
            except Exception:
                pass
        return {
            "label": LAUNCHD_LABEL, "plist": LAUNCHD_PLIST, "log": LAUNCHD_LOG,
            "installed": os.path.isfile(LAUNCHD_PLIST), "loaded": loaded, "adaptive": adaptive, "interval_sec": interval,
        }
    if action == "uninstall":
        res = {"ok": True, "dry_run": bool(dry_run), "operation": "schedule-uninstall", "label": LAUNCHD_LABEL, "plist": LAUNCHD_PLIST}
        if dry_run:
            return res
        subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}/{LAUNCHD_LABEL}"], capture_output=True, text=True)
        if os.path.isfile(LAUNCHD_PLIST):
            os.remove(LAUNCHD_PLIST)
        return res

    if adaptive and interval_sec != 900:
        raise config.CliError({"error": "interval", "message": "Adaptive polling requires --interval 900."})
    interval = max(int(interval_sec), 300)
    plist_obj = {
        "Label": LAUNCHD_LABEL,
        "ProgramArguments": [bin_path, "sink", "sync", "--scheduled"] + (["--adaptive"] if adaptive else []),
        "StartInterval": interval,
        "RunAtLoad": False,
        "StandardOutPath": LAUNCHD_LOG,
        "StandardErrorPath": LAUNCHD_LOG,
        "EnvironmentVariables": {
            "PATH": f"{os.path.expanduser('~/.local/bin')}:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin",
            "TEAMS_AUTO_REFRESH": "1",
        },
        "ProcessType": "Background",
        "LowPriorityIO": True,
    }
    if adaptive:
        plist_obj["EnvironmentVariables"][usage.ENV] = str(int(time.time()))
    res = {"ok": True, "dry_run": bool(dry_run), "operation": "schedule-install", "adaptive": adaptive, "label": LAUNCHD_LABEL, "plist": LAUNCHD_PLIST, "log": LAUNCHD_LOG, "interval_sec": interval}
    if dry_run:
        return res
    os.makedirs(os.path.dirname(LAUNCHD_PLIST), exist_ok=True)
    os.makedirs(os.path.dirname(LAUNCHD_LOG), exist_ok=True)
    uid = os.getuid()
    subprocess.run(["launchctl", "bootout", f"gui/{uid}/{LAUNCHD_LABEL}"], capture_output=True, text=True)
    with open(LAUNCHD_PLIST, "wb") as handle:
        plistlib.dump(plist_obj, handle)
    proc = subprocess.run(["launchctl", "bootstrap", f"gui/{uid}", LAUNCHD_PLIST], capture_output=True, text=True)
    if proc.returncode != 0:
        raise config.CliError({"error": "launchctl", "message": (proc.stderr or proc.stdout or "bootstrap failed").strip()})
    return res


def format_sink_text(payload: dict) -> str | None:
    if not isinstance(payload, dict):
        return None
    if "counts" in payload and "db_path" in payload:
        c = payload["counts"]
        mb = payload.get("db_size_bytes", 0) / (1024 * 1024)
        blob_mb = payload.get("blobs_size_bytes", 0) / (1024 * 1024)
        lines = [
            f"Sink DB: {payload['db_path']} ({mb:.2f} MB) | schema=v{payload.get('schema_version', '?')} | DuckDB: {payload.get('duckdb_version') or 'none'}",
            f"Counts: chats={c['chats']} (unread={c['unread_chats']}) | messages={c['messages']} | people={c['people']} | attachments={c['attachments_downloaded']}/{c['attachments_total']} downloaded ({blob_mb:.2f} MB blobs)",
            f"Span: {payload.get('oldest_message_at') or '-'} -> {payload.get('newest_message_at') or '-'}",
            f"Schedule ({LAUNCHD_LABEL}): {'installed' if payload.get('launchd_installed') else 'not installed'}",
        ]
        lr = payload.get("last_run")
        if lr:
            lines.append(
                f"Last run #{lr.get('run_id')}: mode={lr.get('mode')} status={lr.get('status')} "
                f"msgs={lr.get('messages_upserted')} chats={lr.get('chats_updated')}/{lr.get('chats_scanned')} "
                f"api={lr.get('api_calls')} {lr.get('duration_ms')}ms at {lr.get('finished_at')}"
            )
        return "\n".join(lines)
    if payload.get("sink") and "messages" in payload:
        lines = [f"Local sink search ({payload.get('engine')}): query={payload.get('query')!r} | hits={payload.get('count')}"]
        if payload.get("engine") == "recent":
            lines = [f"Local archive | {payload['freshness']} | withheld={payload['withheld']} | poll={payload.get('last_poll')} | age_sec={payload['poll_age_sec']} | more={payload['has_more']}"]
        for m in payload.get("messages") or []:
            lines.append(f"[{m.get('sent_at') or ''}] {m.get('sender') or '(unknown)'} (id:{m.get('id')}) [{m.get('chat_title')}]")
            body = (m.get("text") or "").strip().splitlines()
            for line in body[:4]:
                lines.append(f"  {line}")
            if len(body) > 4:
                lines.append(f"  ... ({len(body) - 4} more lines)")
        return "\n".join(lines)
    if "by" in payload and ("rows" in payload or "summary" in payload):
        lines = [f"Sink stats (last {payload.get('days')}d, by={payload.get('by')}, engine={payload.get('engine')}):"]
        if payload.get("by") == "overview":
            s = payload.get("summary") or {}
            lines.append(
                f"  total={s.get('total_messages', 0)} (sent={s.get('sent_messages', 0)}, recv={s.get('received_messages', 0)}) | "
                f"chats={s.get('active_chats', 0)} | senders={s.get('unique_senders', 0)} | "
                f"mentions_me={s.get('mentions_received', 0)} | attachments={s.get('attachments', 0)} | links={s.get('links', 0)}"
            )
            lines.append("Top chats:")
            for r in payload.get("top_chats") or []:
                lines.append(f"  {r.get('total', 0):4d} | {r.get('title')} ({r.get('kind')}) [sent={r.get('sent', 0)} recv={r.get('received', 0)}]")
            lines.append("Top senders:")
            for r in payload.get("top_people") or []:
                dept = f" [{r['dept_tag']}]" if r.get("dept_tag") else ""
                lines.append(f"  {r.get('total', 0):4d} | {r.get('name')}{dept} ({r.get('chats', 0)} chats)")
            return "\n".join(lines)
        for r in payload.get("rows") or []:
            lines.append("  " + " | ".join(f"{k}={v}" for k, v in r.items() if v not in ("", None)))
        return "\n".join(lines)
    if "columns" in payload and "rows" in payload:
        lines = [f"Query ({payload.get('engine')}): {payload.get('count')} rows" + (" (truncated)" if payload.get("truncated") else "")]
        for r in payload.get("rows") or []:
            lines.append("  " + " | ".join(f"{k}={v}" for k, v in r.items()))
        return "\n".join(lines)
    if payload.get("operation") == "sink-doctor":
        tag = "[ok]" if payload.get("ok") else "[issues]"
        lines = [
            f"{tag} Sink doctor: {payload.get('db_path')} | integrity={','.join(payload.get('integrity') or [])} "
            f"| schema=v{payload.get('schema_version')}/v{payload.get('expected_schema_version')} "
            f"| views_synced={payload.get('views_synced')} | fts={payload.get('fts_count')}/{payload.get('messages_count')}"
        ]
        if payload.get("backups"):
            lines.append(f"  backups: {', '.join(payload['backups'])}")
        for issue in payload.get("issues") or []:
            lines.append(f"  issue: {issue}")
        return "\n".join(lines)
    if payload.get("operation") == "sink-migrate":
        tag = "[dry-run]" if payload.get("dry_run") else "[ok]"
        return (
            f"{tag} Sink migrate: v{payload.get('from_version', '?')} -> v{payload.get('to_version', '?')} "
            f"| applied={payload.get('applied', payload.get('pending_migrations', []))} "
            f"| views_updated={payload.get('views_updated', payload.get('views_need_update', False))}"
            + (f" | backup={payload['backup_path']}" if payload.get("backup_path") else "")
        )
    if payload.get("mode") in ("incremental", "scheduled", "backfill") and "db_path" in payload:
        tag = "[dry-run]" if payload.get("dry_run") else f"[{payload.get('status', 'ok')}]"
        return (
            f"{tag} mode={payload.get('mode')} chats={payload.get('chats_updated', 0)}/{payload.get('chats_scanned', 0)} "
            f"msgs={payload.get('messages_upserted', 0)} atts={payload.get('attachments_indexed', 0)} "
            f"api={payload.get('api_calls', 0)} {payload.get('duration_ms', 0)}ms"
        )
    return None


def cmd_sink(args) -> None:
    action = getattr(args, "sink_cmd", None)
    if action in ("brief", "attention", "pending"):
        from . import brief
        formatting.emit(brief.read(args))
    if action == "policy":
        data = sink_schedule()
        data["policy"] = "adaptive" if data["adaptive"] else "fixed" if data["installed"] else "disabled"
        if data["adaptive"]:
            preview = run_sink_sync(scheduled=True, adaptive=True, dry_run=True)
            data["cadence"] = preview.get("cadence", {"due": True, "reason": "no_archive"})
        formatting.emit(data)
    if action == "savings":
        activated = None
        if os.path.isfile(LAUNCHD_PLIST):
            with open(LAUNCHD_PLIST, "rb") as handle:
                value = plistlib.load(handle).get("EnvironmentVariables", {}).get(usage.ENV)
                if value and str(value).isdigit():
                    activated = int(value)
        formatting.emit(usage.report(SINK_DB_PATH, args.days, activated=activated))
    if action == "sync":
        options = dict(
            account_query=args.account, max_chats=args.chats, max_chat_pages=args.max_chat_pages,
            max_msg_pages_per_chat=args.max_pages_per_chat, force=args.force,
            reconcile_hours=args.reconcile_hours, scheduled=args.scheduled, adaptive=args.adaptive, dry_run=args.dry_run,
        )
        epoch = os.environ.get(usage.ENV, "")
        if args.scheduled and args.adaptive and not args.dry_run and epoch.isdigit():
            formatting.emit(usage.measure(run_sink_sync, SINK_DB_PATH, int(epoch), **options))
        else:
            formatting.emit(run_sink_sync(**options))
    if action == "backfill":
        formatting.emit(run_sink_backfill(
            days=args.days, chat_id=args.chat, account_query=args.account,
            max_chats=args.chats, max_pages_per_chat=args.max_pages_per_chat, dry_run=args.dry_run,
        ))
    if action == "status":
        formatting.emit(sink_status())
    if action in ("cadence", "recent", "batch"):
        if not os.path.isfile(SINK_DB_PATH):
            raise config.CliError({"error": "no_sink", "message": "Run 'ms-teams sink sync' first."})
        if action == "cadence":
            formatting.emit(sink_cadence(args.days))
        elif action == "batch":
            if config.STATE.output_mode == "text" or sys.stdin.isatty():
                raise config.CliError({"error": "batch", "message": "Pipe a JSON array on stdin and use JSON output."})
            formatting.emit(sink_batch(sys.stdin.buffer.read(batch.MAX_INPUT_BYTES + 1)))
        else:
            if (args.compact or args.etag or args.if_none_match is not None) and config.STATE.output_mode == "text":
                raise config.CliError({"error": "output", "message": "Compact and conditional reads require JSON output."})
            formatting.emit(sink_recent(args.since, args.chat, args.mentions, args.limit, args.chars,
                                        cursor=args.cursor, max_age_sec=args.max_age_sec, compact=args.compact,
                                        etag=args.etag, if_none_match=args.if_none_match))
    if action == "search":
        formatting.emit(sink_search(
            query=args.query, chat=args.chat, person=args.person,
            folder=args.folder, favorites_only=args.favorites,
            since=args.since, limit=args.limit,
        ))
    if action == "stats":
        formatting.emit(sink_stats(days=args.days, by=args.by, limit=args.limit, engine=args.engine))
    if action == "query":
        formatting.emit(sink_query(sql=args.sql, engine=args.engine, limit=args.limit))
    if action == "fetch":
        formatting.emit(sink_fetch_attachment(
            attachment_id=args.attachment, chat_id=args.chat, message_id=args.message,
            out_dir=args.out, account_query=args.account, dry_run=args.dry_run,
        ))
    if action == "export":
        formatting.emit(sink_export(out_path=args.out, fmt=args.format, table=args.table, since=args.since, dry_run=args.dry_run))
    if action == "schedule":
        formatting.emit(sink_schedule(action=args.schedule_action, interval_sec=args.interval, adaptive=args.adaptive, dry_run=args.dry_run))
    if action == "migrate":
        formatting.emit(sink_migrate(dry_run=args.dry_run))
    if action == "doctor":
        formatting.emit(sink_doctor(rebuild_fts=args.rebuild_fts))
    raise config.CliError({"error": "sink", "message": "Pass a sink subcommand (sync|backfill|status|search|stats|query|fetch|export|schedule|migrate|doctor)."})
