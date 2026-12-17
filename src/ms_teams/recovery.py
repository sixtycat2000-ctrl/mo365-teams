"""Observe list pagination without skipping pages. Resume interrupted message windows."""

from datetime import datetime, timezone

from . import config


def interrupted(con, account, run_id):
    row = con.execute(
        """SELECT started_at,status FROM sync_runs WHERE mode IN ('incremental','scheduled')
                      AND account_upn=? AND run_id<? ORDER BY run_id DESC LIMIT 1""",
        (account, run_id),
    ).fetchone()
    if not row:
        return False
    then = config.parse_sent_at(row["started_at"])
    # Current polling policy never intentionally waits longer than an hour.
    return (
        row["status"] != "ok"
        or not then
        or (datetime.now(timezone.utc) - then).total_seconds() > 3600 + 900
    )


def observe(summaries, existing, first_ids, changed):
    first = later = 0
    for s in summaries:
        old = existing.get(s["id"])
        different = not old or any(
            str(s.get(k) or "") != str(old[col] or "")
            for k, col in [
                ("last_message_id", "last_message_id"),
                ("at", "last_message_at"),
                ("horizon_read_id", "horizon_read_id"),
                ("topic", "topic"),
            ]
        )
        if different:
            if s["id"] in first_ids:
                first += 1
            else:
                later += 1
    later_pulls = sum(cid not in first_ids for cid, _, _ in changed)
    return first, later, later_pulls


def save_progress(con, account, cid, prior, newest, remaining, hit, previous):
    """Only advance the confirmed high watermark after closing the interval."""
    highest = max(
        int(prior or 0) if prior.isdigit() else 0,
        newest,
        previous["newest"] if previous else 0,
    )
    if prior.isdigit() and remaining and not hit:
        con.execute(
            "INSERT OR REPLACE INTO catchup VALUES (?,?,?,?)",
            (account, cid, remaining, highest),
        )
        return prior, True
    con.execute("DELETE FROM catchup WHERE account_upn=? AND chat_id=?", (account, cid))
    return str(highest) if highest else prior, False
