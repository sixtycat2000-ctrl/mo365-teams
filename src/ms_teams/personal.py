"""Private activity counts, inferred preferences and an evidence-based daily inbox."""

from __future__ import annotations

import os
from contextlib import closing
from datetime import timezone

from . import agent_read, config, formatting, ledger


def register(sub, common, positive, nonnegative, limit):
    for name, desc in [
        (
            "today",
            "Prioritize mentions, direct replies, private chats and active groups",
        ),
        ("preferences", "Rank groups by my recent participation"),
        ("activity", "Count CLI sends and replies by local agent label"),
        ("watch", "Wait for the next local archive changes"),
        ("events", "Read committed archive changes after a cursor"),
    ]:
        p = sub.add_parser(name, parents=[common], help=desc, description=desc)
        p.add_argument("--account", default="", help="Exact archived account UPN")
        p.set_defaults(func=execute)
        if name == "preferences":
            p.add_argument(
                "name", nargs="?", default="", help="Filter by partial group title"
            )
        if name in ("watch", "events"):
            p.add_argument(
                "--since-cursor",
                help="Copy next_cursor from the prior result, 0 for all available",
            )
            p.add_argument("--in", dest="chat", default="")
            p.add_argument("--mentions", action="store_true")
            p.add_argument("--contains", default="")
            if name == "watch":
                p.add_argument(
                    "--timeout",
                    type=nonnegative,
                    default=25,
                    help="Seconds to wait locally",
                )
            else:
                p.set_defaults(timeout=0)
        if name in ("today", "preferences", "activity"):
            p.add_argument(
                "--since",
                default="today" if name == "today" else "30d",
                help="today, duration or ISO date",
            )
        if name == "activity":
            p.add_argument(
                "--agent",
                nargs="?",
                const="*",
                help="Agent only, optionally a specific label",
            )
            p.add_argument("--replies", action="store_true")
        else:
            p.add_argument(
                "--limit",
                type=limit,
                default=10 if name in ("today", "preferences") else 50,
            )
        if name == "today":
            p.add_argument("--chars", type=positive, default=180)


def attribution(parser):
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--agent", metavar="NAME", help="Record this agent name locally only"
    )
    group.add_argument(
        "--manual",
        action="store_const",
        dest="agent",
        const="",
        help="Override agent environment for this CLI operation",
    )


def cutoff(value, now):
    if value == "today":
        return int(
            now.astimezone()
            .replace(hour=0, minute=0, second=0, microsecond=0)
            .timestamp()
            * 1000
        )
    try:
        dt = config.parse_since_cutoff(value, now=now)
        if dt is not None:
            return int(dt.timestamp() * 1000)
    except (OverflowError, ValueError):
        pass
    raise config.CliError(
        {"error": "since", "message": "Use today, a duration or an ISO date."}
    )


def activity(con, account, start, args):
    filters = ["account_upn=? COLLATE NOCASE", "accepted_ms>=?"]
    params = [account, start]
    if args.agent == "*":
        filters.append("agent<>''")
    elif args.agent:
        filters.append("agent=? COLLATE NOCASE")
        params.append(args.agent)
    if args.replies:
        filters.append("operation='reply'")
    rows = [
        dict(r)
        for r in con.execute(
            f"""SELECT nullif(agent,'') agent, attribution,
              count(*) accepted, sum(operation='reply') replies, sum(operation='send') sends,
              sum(message_id IS NULL) missing_id
              FROM outbound WHERE {" AND ".join(filters)} GROUP BY agent, attribution ORDER BY accepted DESC""",
            params,
        )
    ]
    return {
        "since": args.since,
        "accepted": sum(r["accepted"] for r in rows),
        "agent_replies": sum(r["replies"] for r in rows if r["agent"]),
        "agent_messages": sum(r["accepted"] for r in rows if r["agent"]),
        "rows": rows,
        "coverage": "local CLI receipts since tracking began; no historical inference",
    }


# Rank by distinct participation days first. Explicit quotes break ties, then
# unlabelled outgoing messages, favorites, total traffic and last activity.
PREFERENCES = """WITH participation AS (
SELECT c.chat_id AS chat,c.title,c.is_favorite,
 count(m.message_id) AS messages,
 count(DISTINCT CASE WHEN m.from_me=1 AND o.seq IS NULL THEN date(m.sent_ts_ms/1000,'unixepoch','localtime') END) AS active_days,
 sum(CASE WHEN m.from_me=1 AND o.seq IS NULL THEN 1 ELSE 0 END) AS my_messages,
 sum(CASE WHEN m.from_me=1 AND m.reply_to_id<>'' AND o.seq IS NULL THEN 1 ELSE 0 END) AS my_replies,
 max(m.sent_ts_ms) AS last_at
 FROM chats c LEFT JOIN messages m ON m.chat_id=c.chat_id AND m.account_upn=c.account_upn
    AND m.deleted=0 AND m.sent_ts_ms BETWEEN :history AND :now
 LEFT JOIN outbound o ON o.account_upn=m.account_upn COLLATE NOCASE AND o.chat_id=m.chat_id
    AND o.message_id=m.message_id AND o.agent<>''
 WHERE c.kind='chat' AND c.chat_id NOT LIKE '48:%' AND c.account_upn=:account COLLATE NOCASE
 GROUP BY c.chat_id HAVING my_messages>0 OR c.is_favorite=1),
preferred AS (SELECT *,row_number() OVER(ORDER BY active_days DESC,my_replies DESC,my_messages DESC,
 is_favorite DESC,messages DESC,last_at DESC,chat) AS rank FROM participation)
"""

FOCUS = (
    PREFERENCES
    + """, candidates AS (
SELECT m.chat_id AS chat,c.title,m.sender_name AS sender,m.message_id AS id,m.sent_at,
       substr(m.text_readable,1,:chars) AS text,length(m.text_readable)>:chars AS truncated,
       m.mentions_me AS mention,coalesce(parent.from_me,0) AS reply_to_me,c.kind='1:1' AS direct,
       p.rank AS preference_rank,p.active_days,p.my_replies,
       EXISTS(SELECT 1 FROM messages r WHERE r.account_upn=m.account_upn AND r.chat_id=m.chat_id
       AND r.reply_to_id=m.message_id AND r.from_me=1 AND r.deleted=0) AS quoted_reply_found,
       m.sent_ts_ms
 FROM messages m JOIN chats c ON m.chat_id=c.chat_id AND m.account_upn=c.account_upn
 LEFT JOIN messages parent ON parent.chat_id=m.chat_id AND parent.account_upn=m.account_upn AND parent.message_id=m.reply_to_id
 LEFT JOIN preferred p ON p.chat=m.chat_id
 WHERE m.deleted=0 AND m.from_me=0 AND m.account_upn=:account COLLATE NOCASE
 AND m.sent_ts_ms BETWEEN :start AND :now
 AND (m.mentions_me=1 OR parent.from_me=1 OR c.kind='1:1' OR p.rank IS NOT NULL)),
ranked AS (SELECT *, row_number() OVER(PARTITION BY chat ORDER BY quoted_reply_found,mention DESC,reply_to_me DESC,sent_ts_ms DESC) AS position
 FROM candidates)
SELECT * FROM ranked WHERE mention OR reply_to_me OR position=1
ORDER BY quoted_reply_found,mention DESC,reply_to_me DESC,direct DESC,preference_rank,sent_ts_ms DESC,chat,id LIMIT :limit"""
)


def execute(args):
    from . import sink

    if not os.path.isfile(sink.SINK_DB_PATH):
        raise config.CliError(
            {"error": "no_sink", "message": "Run ms-teams sync first."}
        )
    with closing(sink.open_sink_db(read_only=True)) as con:
        if args.cmd in ("watch", "events"):
            formatting.emit(ledger.events(con, args))
        con.execute("BEGIN")
        account = ledger.account_for(con, args.account)
        now = config.datetime.now(timezone.utc)
        start = cutoff(args.since, now)
        if args.cmd == "activity":
            formatting.emit(
                {
                    "source": "local_receipts",
                    "api_calls": 0,
                    **activity(con, account, start, args),
                }
            )
        params = dict(
            account=account,
            name=getattr(args, "name", ""),
            history=start if args.cmd == "preferences" else cutoff("30d", now),
            now=int(now.timestamp() * 1000),
            start=start,
            limit=args.limit + 1,
            chars=getattr(args, "chars", 180),
        )
        sql = (
            FOCUS
            if args.cmd == "today"
            else PREFERENCES
            + "SELECT * FROM preferred WHERE instr(lower(title),lower(:name))>0 ORDER BY rank LIMIT :limit"
        )
        rows = [dict(r) for r in con.execute(sql, params)]
        for row in rows:
            if args.cmd == "today":
                row["reasons"] = [
                    k
                    for k in ("mention", "reply_to_me", "direct", "preference_rank")
                    if row[k]
                ]
                del row["position"], row["sent_ts_ms"]
        last = sink._last_poll(con)
        started = config.parse_sent_at(last["started_at"]) if last else None
        age = int((now - started).total_seconds()) if started else None
        formatting.emit(
            {
                "source": "archive",
                "api_calls": 0,
                "since": args.since,
                "last_poll": dict(last) if last else None,
                "poll_age_sec": age,
                "freshness": agent_read.freshness(
                    dict(last) if last else None, age, 900
                ),
                "has_more": len(rows) > args.limit,
                "rows": rows[: args.limit],
            }
        )
