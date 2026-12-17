"""Scheduled sync telemetry. Keep counts, never request/response contents."""

import json
import os
import sqlite3
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone

from . import config, http

ENV = "MS_TEAMS_METER_FROM"
SCHEMA = """CREATE TABLE IF NOT EXISTS scheduled_ticks (
    id INTEGER PRIMARY KEY, activated INTEGER NOT NULL, started INTEGER NOT NULL,
    adaptive INTEGER NOT NULL, status TEXT NOT NULL, interval_min INTEGER,
    attempts INTEGER NOT NULL, recorded_calls INTEGER, folder_hits INTEGER NOT NULL,
    profiles_skipped INTEGER NOT NULL
)"""


def measure(sync, path, activated, **kwargs):
    """Wrap one LaunchAgent process, including worker threads and failed attempts."""
    started = int(time.time())
    before = http.api_breakdown()
    result = {}
    status = "error"
    try:
        result = sync(**kwargs)
        status = result["status"]
        return result
    except config.CliError as exc:
        if exc.payload.get("error") == "interactive_login_required":
            status = "auth_required"
        raise
    finally:
        categories = http.api_breakdown() - before
        attempts = sum(categories.values())
        result["attempts_by_purpose"] = dict(categories)
        result["api_attempts"] = attempts
        try:
            con = sqlite3.connect("file:" + path + "?mode=rw", uri=True, timeout=3)
            try:
                con.execute(SCHEMA)
                con.execute(
                    """INSERT INTO scheduled_ticks
                    (activated,started,adaptive,status,interval_min,attempts,
                     recorded_calls,folder_hits,profiles_skipped)
                    VALUES (?,?,?,?,?,?,?,?,?)""",
                    (
                        activated,
                        started,
                        int(kwargs["adaptive"]),
                        status,
                        result.get("cadence", {}).get("interval_min"),
                        attempts,
                        result.get("api_calls"),
                        int(result.get("folder_cache_hit", False)),
                        result.get("profile_lookups_skipped", 0),
                    ),
                )
                con.execute("""CREATE TABLE IF NOT EXISTS tick_costs(
                    tick_id INTEGER PRIMARY KEY, purposes TEXT NOT NULL)""")
                con.execute(
                    "INSERT INTO tick_costs VALUES(last_insert_rowid(),?)",
                    (json.dumps(dict(categories)),),
                )
                con.commit()
            finally:
                con.close()
        except sqlite3.Error:
            # Observability must not turn successful syncs into failures.
            print("Scheduled usage sample could not be recorded.", file=sys.stderr)


def _utc(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _slot(t):
    local = datetime.fromtimestamp(t)
    return local.weekday() >= 5, local.hour


def report(path, days=7, *, activated=None, now=None):
    if not 1 <= days <= 90:
        raise config.CliError({"error": "days", "message": "Choose 1 to 90 days."})
    now = int(time.time()) if now is None else now
    if not os.path.isfile(path):
        raise config.CliError({"error": "no_sink", "message": "No local archive."})
    con = sqlite3.connect("file:" + path + "?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        con.execute("BEGIN")
        tables = {
            r[0]
            for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        costs = Counter()
        measured_ticks = 0
        if "tick_costs" in tables:
            for row in con.execute(
                """SELECT purposes FROM tick_costs c JOIN scheduled_ticks t ON c.tick_id=t.id
                WHERE t.adaptive=1 AND t.started BETWEEN ? AND ?""",
                (now - days * 86400, now),
            ):
                measured_ticks += 1
                costs.update(json.loads(row[0]))
        pages = {}
        if "page_observations" in tables:
            pages = dict(
                con.execute(
                    """SELECT count(*) AS observed_polls, coalesce(sum(pages),0) AS pages,
                coalesce(sum(pages>1 AND first_changed=0),0) AS potential_early_stops,
                coalesce(sum(pages>1 AND first_changed=0 AND later_changed>0),0) AS would_miss_changes,
                coalesce(sum(pages>1 AND first_changed=0 AND later_pulls>0),0) AS would_miss_pulls,
                coalesce(sum(recovery),0) AS recovery_runs,
                coalesce(sum(gaps),0) AS unfinished_chat_windows
                FROM page_observations p JOIN sync_runs r ON p.run_id=r.run_id
                WHERE r.mode='scheduled' AND r.started_at BETWEEN ? AND ?""",
                    (_utc(now - days * 86400), _utc(now)),
                ).fetchone()
            )
        rows = []
        if con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='scheduled_ticks'"
        ).fetchone():
            rows = con.execute(
                "SELECT * FROM scheduled_ticks WHERE adaptive=1 AND started BETWEEN ? AND ? ORDER BY started",
                (now - days * 86400, now),
            ).fetchall()
            first = con.execute(
                "SELECT min(activated) FROM scheduled_ticks WHERE adaptive=1"
            ).fetchone()[0]
            if first is not None:
                activated = min(first, activated) if activated else first
        if not activated:
            return {
                "enabled_from_utc": None,
                "message": "No adaptive measurement window yet.",
            }
        baseline = con.execute(
            """SELECT started_at, api_calls, messages_upserted FROM sync_runs
            WHERE mode='scheduled' AND status='ok' AND started_at>=? AND started_at<?
            ORDER BY started_at""",
            (_utc(activated - 28 * 86400), _utc(activated)),
        ).fetchall()
    finally:
        con.close()

    # Compare like-for-like legacy counters only. Never subtract actual HTTP attempts
    # from the old, approximate sync_runs.api_calls counter.
    slots = defaultdict(list)
    for b in baseline:
        t = config.parse_sent_at(b["started_at"])
        if t:
            slots[_slot(t.timestamp())].append(b["api_calls"])
    expected = actual = matched = eligible = 0
    daily = defaultdict(Counter)
    statuses = Counter()
    for row in rows:
        status = row["status"]
        statuses[status] += 1
        day = daily[datetime.fromtimestamp(row["started"]).date().isoformat()]
        day["ticks"] += 1
        day["quiet_skips"] += int(status == "skipped_quiet")
        day["api_attempts"] += row["attempts"]
        day["issues"] += int(status not in ("ok", "skipped_quiet"))
        if status not in ("ok", "skipped_quiet") or row["recorded_calls"] is None:
            continue
        eligible += 1
        sample = slots.get(_slot(row["started"]))
        if sample:
            matched += 1
            expected += sum(sample) / len(sample)
            actual += row["recorded_calls"]

    return {
        "enabled_from_utc": _utc(activated),
        "days": days,
        "window_start_utc": _utc(max(activated, now - days * 86400)),
        "as_of_utc": _utc(now),
        "measured": {
            "ticks": len(rows),
            "classified_ticks": measured_ticks,
            "api_attempts_by_purpose": dict(costs),
            "unclassified_attempts": sum(r["attempts"] for r in rows)
            - sum(costs.values()),
            "pagination_shadow": pages,
            "statuses": dict(statuses),
            "api_attempts": sum(r["attempts"] for r in rows),
            "quiet_skip_attempts": sum(
                r["attempts"] for r in rows if r["status"] == "skipped_quiet"
            ),
            "quiet_skip_pct": round(100 * statuses["skipped_quiet"] / eligible, 2)
            if eligible
            else None,
            "folder_cache_hits": sum(r["folder_hits"] for r in rows),
            "profile_lookups_skipped": sum(r["profiles_skipped"] for r in rows),
        },
        "baseline": {
            "first_utc": baseline[0]["started_at"] if baseline else None,
            "last_utc": baseline[-1]["started_at"] if baseline else None,
            "successful_polls": len(baseline),
            "recorded_calls": sum(b["api_calls"] for b in baseline),
            "zero_write_polls": sum(b["messages_upserted"] == 0 for b in baseline),
        },
        "estimate": {
            "method": "Pre-switch mean recorded calls by local hour and weekday/weekend; ok and quiet ticks only",
            "matched_ticks": matched,
            "eligible_ticks": eligible,
            "fixed_recorded_calls": round(expected, 2) if matched else None,
            "adaptive_recorded_calls": actual if matched else None,
            "saved_calls": round(expected - actual, 2) if matched else None,
            "saved_pct": round(100 * (expected - actual) / expected, 2)
            if expected
            else None,
        },
        "daily_local": dict(daily),
    }
