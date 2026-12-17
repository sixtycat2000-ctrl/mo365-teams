from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import Any

from . import config
from .config import CliError


def _resolve_chat(con: Any, raw_chat: str, *, exact_only=False) -> str:
    chat = raw_chat.strip()
    row = con.execute("SELECT chat_id FROM chats WHERE chat_id = ?", (chat,)).fetchone()
    if row is not None:
        return row[0]

    rows = con.execute(
        "SELECT chat_id FROM chats WHERE LOWER(title) = LOWER(?)",
        (chat,),
    ).fetchall()
    if not rows and not exact_only and chat.endswith("群"):
        stripped = chat[:-1].strip()
        if stripped:
            rows = con.execute(
                "SELECT chat_id FROM chats WHERE LOWER(title) = LOWER(?)",
                (stripped,),
            ).fetchall()

    matches = [r[0] for r in rows]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise CliError({"error": "ambiguous", "matches": matches}, 2)
    raise CliError({"error": "no_chat", "message": "No archived chat matches."})


def _resolve_sender(con: Any, raw_sender: str) -> tuple[str, list[Any]]:
    sender = raw_sender.strip()
    oid_row = con.execute(
        "SELECT 1 FROM messages WHERE deleted = 0 AND sender_oid = ? LIMIT 1",
        (sender,),
    ).fetchone()
    if oid_row is not None:
        return "m.sender_oid = ?", [sender]

    rows = con.execute(
        "SELECT DISTINCT sender_oid FROM messages "
        "WHERE deleted = 0 AND LOWER(sender_name) = LOWER(?)",
        (sender,),
    ).fetchall()
    oids = [r[0] for r in rows]
    if len(oids) > 1:
        raise CliError(
            {
                "error": "ambiguous",
                "message": "Name maps to multiple or missing IDs. Select an explicit sender ID.",
                "matches": [oid or "(unknown ID)" for oid in oids],
            },
            2,
        )
    if oids and oids[0]:
        return "m.sender_oid = ?", [oids[0]]
    return "LOWER(m.sender_name) = LOWER(?)", [sender]


def _resolve_scope(con, value, *, prefer=False, now=None):
    """Choose a unique chat or sender only with positive evidence."""
    name = value.strip()
    if not name:
        raise CliError({"error": "scope", "message": "Provide a chat or sender."})
    try:
        cid = _resolve_chat(con, name, exact_only=True)
    except CliError as exc:
        if exc.payload["error"] != "no_chat":
            raise
        cid = None
    person = con.execute(
        "SELECT 1 FROM messages WHERE deleted=0 AND (sender_oid=? OR lower(sender_name)=lower(?)) LIMIT 1",
        (name, name),
    ).fetchone()
    if person and cid:
        raise CliError(
            {
                "error": "ambiguous",
                "message": "Choose --chat or --sender.",
                "matches": [{"chat": cid}, {"sender": name}],
            },
            2,
        )
    if person:
        predicate, params = _resolve_sender(con, name)
        return predicate, params, {"sender": name}
    # Only consider a trailing Chinese group/locative suffix after exact
    # title, ID, and person lookups have all failed. Never fuzzy-match people.
    if not cid and name.endswith(("群", "里")) and len(name) > 2:
        try:
            cid = _resolve_chat(con, name[:-1])
        except CliError as exc:
            if exc.payload["error"] != "no_chat":
                raise
    if not cid and len(name) >= 2:
        matches = con.execute(
            """SELECT chat_id,title FROM chats WHERE instr(lower(title),lower(?))>0
            ORDER BY is_favorite DESC,last_message_at DESC""",
            (name,),
        ).fetchall()
        if len(matches) > 1:
            items = [{"chat": r[0], "title": r[1]} for r in matches]
            if prefer:
                from . import ledger, personal

                account = ledger.account_for(con, "")
                scores = con.execute(
                    personal.PREFERENCES + " SELECT * FROM preferred",
                    dict(
                        account=account,
                        now=int(now.timestamp() * 1000),
                        history=personal.cutoff("30d", now),
                    ),
                )
                ranking = {r["chat"]: dict(r) for r in scores}
                for item in items:
                    pref = ranking.get(item["chat"], {})
                    item.update(
                        {
                            k: pref.get(k, 0)
                            for k in ("active_days", "my_replies", "my_messages")
                        }
                    )
                items.sort(
                    key=lambda item: ranking.get(item["chat"], {}).get(
                        "rank", len(ranking) + 1
                    )
                )
                active = [i for i in items if i["my_messages"]]
                if len(active) == 1:
                    return (
                        "m.chat_id = ?",
                        [active[0]["chat"]],
                        {
                            "chat": active[0]["title"],
                            "match": "only_participating_group_30d",
                            "candidates": len(items),
                            "active_days": active[0]["active_days"],
                            "my_replies": active[0]["my_replies"],
                        },
                    )
            raise CliError(
                {
                    "error": "ambiguous",
                    "message": "Choose the exact chat.",
                    "matches": items[:20],
                },
                2,
            )
        if matches:
            cid = matches[0][0]
    if cid:
        title = con.execute(
            "SELECT title FROM chats WHERE chat_id=?", (cid,)
        ).fetchone()[0]
        return "m.chat_id = ?", [cid], {"chat": title or cid}
    raise CliError(
        {"error": "no_match", "message": "No matching archived chat or sender."}
    )


def _day_range_ms(raw_day: str, now: datetime) -> tuple[int, int]:
    day = raw_day.strip().lower()
    today = now.astimezone().date()
    if day == "today":
        start, end = today, today + timedelta(days=1)
    elif day == "yesterday":
        start, end = today - timedelta(days=1), today
    elif day == "this-week":
        start = today - timedelta(days=today.weekday())
        end = start + timedelta(days=7)
    elif day == "last-week":
        end = today - timedelta(days=today.weekday())
        start = end - timedelta(days=7)
    else:
        try:
            start = date.fromisoformat(raw_day.strip())
        except ValueError as exc:
            raise CliError(
                {"error": "invalid_day", "message": f"Invalid day: {raw_day}"}
            ) from exc
        end = start + timedelta(days=1)

    start_ms = int(datetime.combine(start, time.min).timestamp() * 1000)
    end_ms = int(datetime.combine(end, time.min).timestamp() * 1000)
    if start <= today < end:
        end_ms = min(end_ms, int(now.timestamp() * 1000) + 1)
    return start_ms, end_ms


def _parse_cutoff_ms(value: str, now: datetime) -> int:
    parsed = config.parse_since_cutoff(value, now=now)
    if parsed is None:
        raise CliError({"error": "invalid_date", "message": "Provide a timestamp."})
    return int(parsed.timestamp() * 1000)


def build_filters(
    con: Any, args: Any, action: str, now: datetime
) -> tuple[str, list[Any], dict | None]:
    clauses: list[str] = ["m.deleted = 0"]
    params: list[Any] = []

    resolved = None
    if args.scope:
        if args.chat or args.sender:
            raise CliError(
                {"error": "scope", "message": "Use --scope alone or --chat/--sender."}
            )
        clause, values, resolved = _resolve_scope(
            con,
            args.scope,
            prefer=bool(
                getattr(args, "name", None) and not getattr(args, "live", False)
            ),
            now=now,
        )
        clauses.append(clause)
        params.extend(values)
    chat = getattr(args, "chat", "") or ""
    if chat.strip():
        clauses.append("m.chat_id = ?")
        params.append(_resolve_chat(con, chat))

    sender = getattr(args, "sender", "") or ""
    if sender.strip():
        clause, sender_params = _resolve_sender(con, sender)
        clauses.append(clause)
        params.extend(sender_params)

    if getattr(args, "replies_to_me", False):
        clauses.append("""m.from_me=0 AND EXISTS (SELECT 1 FROM messages p WHERE p.chat_id=m.chat_id
           AND p.account_upn=m.account_upn AND p.message_id=m.reply_to_id AND p.from_me=1)""")
    if getattr(args, "me", False):
        clauses.append("m.from_me = 1")

    if getattr(args, "mentions", False) or action in ("attention", "pending"):
        clauses.append("m.mentions_me = 1")

    if getattr(args, "files", False) or "file" in getattr(args, "has", ()):
        clauses.append("m.attachment_count > 0")

    if "link" in getattr(args, "has", ()):
        clauses.append("m.link_count > 0")

    contains = getattr(args, "contains", "") or ""
    if getattr(args, "cmd", None) == "search" and len(contains) >= 3:
        clauses.append(
            "m.rowid IN (SELECT rowid FROM messages_fts WHERE text_readable MATCH ?)"
        )
        params.append('"' + contains.replace('"', '""') + '"')
    elif contains:
        clauses.append("INSTR(LOWER(COALESCE(m.text_readable, '')), LOWER(?)) > 0")
        params.append(contains)

    day = getattr(args, "day", "") or ""
    if day.strip():
        start_ms, end_ms = _day_range_ms(day, now)
        clauses.append("m.sent_ts_ms >= ?")
        params.append(start_ms)
        clauses.append("m.sent_ts_ms < ?")
        params.append(end_ms)

    since = getattr(args, "since", None)
    if since:
        clauses.append("m.sent_ts_ms >= ?")
        params.append(_parse_cutoff_ms(since, now))

    until = getattr(args, "until", None)
    if until:
        clauses.append("m.sent_ts_ms < ?")
        params.append(_parse_cutoff_ms(until, now))

    if action == "pending":
        clauses.append(
            "(m.account_upn, m.chat_id, m.message_id) NOT IN ("
            "SELECT r.account_upn, r.chat_id, r.reply_to_id FROM messages r "
            "WHERE r.deleted=0 AND r.from_me=1 AND r.reply_to_id != '')"
        )

    return " AND ".join(clauses), params, resolved
