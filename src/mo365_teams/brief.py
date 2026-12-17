"""Small, scoped archive reads for first-use agents. No live fallback."""

from __future__ import annotations

import json
import os
from contextlib import closing
from datetime import datetime, timezone

from . import agent_read, config
from .brief_filters import build_filters

FIELDS = {
    "id": "m.message_id",
    "chat": "m.chat_id",
    "title": "c.title",
    "at": "m.sent_ts_ms",
    "sender": "m.sender_name",
    "text": "m.text_readable",
    "attachments": "m.attachment_count",
    "mentions": "m.mentions_me",
    "reply_to": "m.reply_to_id",
}
COUNTS = {
    "messages": "count(*)",
    "attachments": "coalesce(sum(m.attachment_count),0)",
    "senders": """count(DISTINCT CASE WHEN m.sender_oid<>'' THEN 'oid:' || lower(m.sender_oid)
        WHEN m.sender_name<>'' THEN 'name:' || lower(m.sender_name) END)""",
}


def register(sub, common, dispatch, positive, nonnegative, page_limit):
    for name, help_text in [
        ("brief", "Offline archive previews and counts, newest first"),
        ("attention", "Archived messages mentioning me"),
        ("pending", "Mentions without my direct quoted reply in the archive"),
    ]:
        p = sub.add_parser(
            name, parents=[common], help=help_text, description=help_text
        )
        p.add_argument(
            "--scope",
            default="",
            help="Resolve a chat or sender name, fail on ambiguity",
        )
        p.add_argument("--chat", default="", help="Exact title or archived chat ID")
        p.add_argument("--sender", default="", help="Sender name or OID")
        p.add_argument("--me", action="store_true", help="Only messages I sent")
        p.add_argument("--mentions", action="store_true")
        p.add_argument(
            "--files", action="store_true", help="Require at least one attachment"
        )
        p.add_argument(
            "--contains", default="", help="Literal substring of readable text"
        )
        p.add_argument(
            "--day",
            default="",
            help="Local today, yesterday, this-week, last-week or YYYY-MM-DD",
        )
        p.add_argument(
            "--since", default="", help="Inclusive ISO time or lookback duration"
        )
        p.add_argument(
            "--until", default="", help="Exclusive ISO time or lookback duration"
        )
        p.add_argument(
            "--count",
            nargs="?",
            const="messages",
            choices=tuple(COUNTS),
            help="Aggregate all matches before pagination",
        )
        p.add_argument("--limit", type=page_limit, default=10)
        p.add_argument(
            "--offset",
            type=nonnegative,
            default=0,
            help="Skip this many newest matches",
        )
        p.add_argument(
            "--fields",
            default="at,title,sender,text",
            help="Comma-separated: " + ",".join(FIELDS),
        )
        p.add_argument(
            "--chars", type=positive, default=240, help="Maximum characters per preview"
        )
        p.add_argument("--max-age-sec", type=nonnegative)
        p.add_argument(
            "--budget",
            type=positive,
            help="Conservative token cap using UTF-8 JSON bytes, default JSON only",
        )
        p.set_defaults(func=dispatch)


def _fit(payload, budget):
    if budget is None:
        return payload

    # A byte-level BPE cannot use more ordinary tokens than UTF-8 bytes.
    # Use the exact compact JSON encoding from formatting.emit, including newline.
    def size(obj):
        return len(json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode())

    if size(payload) + 1 <= budget:
        return payload
    if not payload.get("rows"):
        raise config.CliError(
            {"error": "budget", "message": "Budget too small for metadata."}
        )
    rows = payload["rows"]
    payload["rows"] = []
    payload["has_more"] = True
    used = size(payload) + 1
    for row in rows:
        used += size(row) + bool(payload["rows"])
        if used > budget:
            break
        payload["rows"].append(row)
    if not payload["rows"]:
        raise config.CliError(
            {"error": "budget", "message": "Increase --budget or request fewer fields."}
        )
    return payload


def read(args, db_path=None, now=None):
    from . import sink

    path = db_path or sink.SINK_DB_PATH
    if not os.path.isfile(path):
        raise config.CliError({"error": "no_sink", "message": "No local archive."})
    if args.budget and config.STATE.output_mode != "json":
        raise config.CliError(
            {"error": "output", "message": "Use default JSON for --budget."}
        )
    if args.day and (args.since or args.until):
        raise config.CliError(
            {"error": "day", "message": "Choose --day or --since/--until."}
        )
    if max(args.chars, args.offset) >= 2**63 - 1:
        raise config.CliError({"error": "range", "message": "Argument out of range."})
    now = now or config.datetime.now(timezone.utc)
    with closing(sink.open_sink_db(path, read_only=True)) as con:
        con.execute("BEGIN")
        last = sink._last_poll(con)
        started = config.parse_sent_at(last["started_at"]) if last else None
        age = int((now - started).total_seconds()) if started else None
        state = agent_read.freshness(
            dict(last) if last else None,
            age,
            900 if args.max_age_sec is None else args.max_age_sec,
        )
        meta = {
            "engine": "brief",
            "api_calls": 0,
            "freshness": state,
            "poll_age_sec": age,
            "withheld": args.max_age_sec is not None and state != "fresh",
        }
        if meta["withheld"]:
            return _fit(meta, args.budget)
        try:
            predicate, params, resolved = build_filters(con, args, args.sink_cmd, now)
        except (ValueError, OverflowError, OSError):
            raise config.CliError(
                {"error": "range", "message": "Invalid time range."}
            ) from None
        if resolved:
            meta["scope"] = resolved
        source = (
            "FROM messages m LEFT JOIN chats c ON c.chat_id=m.chat_id WHERE "
            + predicate
        )
        if args.count:
            if args.count == "senders":
                # A display name with both known and missing IDs does not define
                # an exact person count. Refuse a misleading scalar.
                mixed = con.execute(
                    "SELECT 1 " + source + " GROUP BY lower(m.sender_name) "
                    "HAVING (min(m.sender_oid)='' AND max(m.sender_oid)<>'') "
                    "OR (min(m.sender_name)='' AND min(m.sender_oid)='') LIMIT 1",
                    params,
                ).fetchone()
                if mixed:
                    raise config.CliError(
                        {
                            "error": "identity_incomplete",
                            "message": "Sender identity is incomplete. Inspect sender rows before counting people.",
                        }
                    )
            value = con.execute(
                f"SELECT {COUNTS[args.count]} {source}", params
            ).fetchone()[0]
            return _fit({**meta, "unit": args.count, "count": value}, args.budget)
        fields = list(dict.fromkeys(name.strip() for name in args.fields.split(",")))
        if any(name not in FIELDS for name in fields):
            raise config.CliError({"error": "fields", "allowed": list(FIELDS)})
        columns = [f"{FIELDS[name]} AS {name}" for name in fields if name != "text"]
        if "text" in fields:
            columns += [
                "substr(m.text_readable,1,?) AS text",
                "length(m.text_readable)>? AS truncated",
            ]
            params = [args.chars, args.chars, *params]
        sql = f"""SELECT {",".join(columns)} {source}
                  ORDER BY m.sent_ts_ms DESC,m.chat_id,m.message_id DESC LIMIT ? OFFSET ?"""
        rows = con.execute(sql, (*params, args.limit + 1, args.offset)).fetchall()
        preview = [dict(r) for r in rows[: args.limit]]
        if "at" in fields:
            for row in preview:
                row["at"] = (
                    datetime.fromtimestamp(row["at"] / 1000, timezone.utc)
                    .astimezone()
                    .isoformat()
                )
        return _fit(
            {
                **meta,
                "has_more": len(rows) > args.limit,
                "rows": preview,
            },
            args.budget,
        )
