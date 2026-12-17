"""Normalize daily read intents, then query one local or bounded live snapshot."""

from __future__ import annotations

import argparse
import re
import sqlite3
from contextlib import closing

from . import config, formatting


def duration(value):
    match = re.fullmatch(r"(\d+)([smhdw])", value, re.I)
    if not match:
        raise argparse.ArgumentTypeError("use a duration such as 30s, 15m, 2h or 7d")
    return (
        int(match[1])
        * {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}[match[2].lower()]
    )


def register_options(p, dates, name, positive):
    if name in ("messages", "mentions", "pending"):
        p.add_argument(
            "name",
            nargs="?",
            help="Chat or person (unique partial chat names accepted)",
        )
    p.add_argument(
        "--replies-to-me",
        action="store_true",
        help="Direct quoted replies to my messages",
    )
    if name == "search":
        p.add_argument(
            "phrase",
            help="Literal text. For legacy live search use search --query TEXT --chat ID",
        )
    for day in ("today", "yesterday", "this-week", "last-week"):
        dates.add_argument(f"--{day}", dest="day", action="store_const", const=day)
    p.add_argument(
        "--has",
        choices=("file", "link"),
        action="append",
        default=[],
        help="Repeat to require both",
    )
    p.add_argument(
        "--by",
        choices=("person", "chat", "day"),
        help="Aggregate by sender, chat or local day",
    )
    p.add_argument(
        "--max-age", type=duration, metavar="15m", help="Withhold stale archive results"
    )
    mode = p.add_mutually_exclusive_group()
    mode.add_argument(
        "--offline", action="store_true", help="Only use local history (default)"
    )
    mode.add_argument(
        "--live", action="store_true", help="Request a bounded sample from Teams"
    )
    p.add_argument("--account", default="", help="Account for --live")
    p.add_argument(
        "--recent-chats", type=positive, help="Live chat sample size, 1–20 (default 5)"
    )
    p.add_argument(
        "--max-pages", type=positive, help="Live pages per chat, 1–20 (default 1)"
    )
    p.add_argument(
        "--output", choices=("json", "pretty", "text"), default=argparse.SUPPRESS
    )


def invalid(message):
    raise config.CliError({"error": "options", "message": message})


def prepare(args):
    from .brief import FIELDS
    from .brief_filters import _day_range_ms

    if getattr(args, "name", None):
        if args.scope:
            invalid("Pass a positional name or --scope, not both.")
        args.scope = args.name
    if args.limit is None:
        args.limit = 100 if args.by else 10
    if args.fields is not None and (args.by or args.count or args.cmd == "stats"):
        invalid("Choose --fields for message previews or an aggregate.")
    if args.fields is None:
        args.fields = "at,title,sender,text"
    if args.scope and (args.chat or args.sender):
        invalid("Choose --scope or combine --from and --in.")
    for value in (
        args.scope,
        args.sender,
        args.chat,
        args.contains,
        args.since,
        args.until,
        args.day,
    ):
        if value and not value.strip():
            invalid("A filter cannot contain only whitespace.")
    if args.sender.casefold() == "me":
        args.me = True
        args.sender = ""
    if args.sender and args.me:
        invalid("Choose --from me or a named sender.")
    if args.cmd == "search":
        if args.contains or not args.phrase.strip():
            invalid("Pass one non-empty search phrase.")
        args.contains = args.phrase.strip()
    if args.count == "files":
        args.count = "attachments"
    if args.max_age is not None:
        if args.max_age_sec is not None:
            invalid("Choose one maximum age.")
        args.max_age_sec = args.max_age
    if args.live and args.max_age_sec is not None:
        invalid("Maximum age applies to the archive only.")
    if not args.live and (args.account or args.max_pages or args.recent_chats):
        invalid("--account, --recent-chats and --max-pages require --live.")
    if (args.max_pages or 1) > 20 or (args.recent_chats or 1) > 20:
        invalid("Live chat and page limits cannot exceed 20.")
    if args.day and (args.since or args.until):
        invalid("Choose one calendar period or a --since/--until range.")
    if args.budget and config.STATE.output_mode != "json":
        invalid("--budget requires JSON.")
    if max(args.offset, args.chars) >= 2**63 - 1:
        invalid("Pagination or preview value out of range.")
    if any(f.strip() not in FIELDS for f in args.fields.split(",")):
        invalid("Fields: " + ", ".join(FIELDS))
    now = config.datetime.now(config.timezone.utc)
    try:
        if args.day:
            _day_range_ms(args.day, now)
        start = config.parse_since_cutoff(args.since, now=now)
        end = config.parse_since_cutoff(args.until, now=now)
        if start and end and start >= end:
            invalid("--since must precede --until.")
    except (ValueError, OverflowError, OSError):
        invalid("Time range out of bounds.")
    return now


def execute(args):
    from . import brief

    now = prepare(args)
    if args.live:
        with closing(sqlite3.connect(":memory:")) as con:
            meta = fetch_sample(con, args)
            payload = brief.query(con, args, meta, now)
    else:
        payload = brief.read(args, now=now)
    formatting.emit(payload)


def fetch_sample(con, args):
    """Use the same message parser and SQL as sync, without touching sink.db."""
    from . import auth, http, migrations, session, sink

    before = http.api_attempts()
    client = session.current_session(auth.load_accounts(), args.account)
    con.row_factory = sqlite3.Row
    con.executescript(migrations.TABLES_SQL)
    chat = args.chat.strip()
    if args.scope.startswith(("19:", "48:")):
        chat = args.scope
    if chat.startswith(("19:", "48:")):
        targets = [{"id": chat, "title": chat}]
    else:
        conversations = next(client.iter_pages(page_size=50, max_pages=1), [])
        recent = [
            client.summarize(c)
            for c in conversations
            if c.get("id") and c["id"] != "48:notifications"
        ]
        recent.sort(key=lambda row: row.get("at") or "", reverse=True)
        if chat:
            exact = [
                r
                for r in recent
                if r["id"] == chat or r["title"].casefold() == chat.casefold()
            ]
            if not exact and chat.endswith("群"):
                exact = [
                    r for r in recent if r["title"].casefold() == chat[:-1].casefold()
                ]
            if not exact:
                raise config.CliError(
                    {
                        "error": "no_chat",
                        "message": "No exact title on the first live chat page. Use --in ID.",
                    }
                )
            if len(exact) > 1:
                raise config.CliError(
                    {"error": "ambiguous", "matches": [r["id"] for r in exact]}, 2
                )
            targets = exact
        else:
            targets = recent[: args.recent_chats or 5]
            if args.scope:
                named = [
                    r
                    for r in recent
                    if r["title"].casefold() == args.scope.strip().casefold()
                ]
                if len(named) > 1:
                    raise config.CliError(
                        {"error": "ambiguous", "matches": [r["id"] for r in named]}, 2
                    )
                if named:
                    targets = named
    pages = 0
    more = False
    for target in targets:
        cid = target["id"]
        con.execute(
            "INSERT INTO chats(chat_id,title) VALUES (?,?)", (cid, target["title"])
        )
        cursor = ""
        for _ in range(args.max_pages or 1):
            raw, cursor = sink._fetch_raw_message_page(
                client, cid, limit=50, cursor=cursor
            )
            pages += 1
            records = [
                sink.parse_message_for_sink(r, cid, client.account["upn"], client.me)[0]
                for r in raw
                if r.get("id")
            ]
            sink.upsert_messages_and_attachments(con, records, [])
            if not cursor or not raw:
                break
        more |= bool(cursor)
    return {
        "engine": "brief",
        "source": "live",
        "freshness": "live",
        "withheld": False,
        "api_calls": http.api_attempts() - before,
        "coverage": "sample",
        "chats_scanned": len(targets),
        "pages_scanned": pages,
        "more_history": more,
    }
