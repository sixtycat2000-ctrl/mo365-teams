"""Local-time polling policy and chronological replay. No I/O."""

from bisect import bisect_right
from datetime import datetime, timedelta
from math import ceil


class _History:
    def __init__(self):
        self.hours = {}
        self.latest = None

    def add(self, timestamp):
        local = datetime.fromtimestamp(timestamp)
        self.hours.setdefault(local.date(), set()).add(local.hour)
        self.latest = timestamp

    def interval(self, now, night_cap=60):
        if self.latest is None or now - self.latest <= 1800:
            return 15
        local = datetime.fromtimestamp(now)
        today = local.date()
        weekend = today.weekday() >= 5
        start = today - timedelta(days=28)
        days = [hours for day, hours in self.hours.items()
                if start <= day < today and (day.weekday() >= 5) == weekend]
        if len(days) < 4:
            return 15
        hits = sum(local.hour in hours for hours in days)
        if hits == 0:
            return night_cap if local.hour < 7 else 60
        return 15 if hits * 3 >= len(days) else 30


def interval_minutes(events, now):
    history = _History()
    for timestamp in events:
        if timestamp <= now:
            history.add(timestamp)
    return history.interval(now)


def replay(events, start, end):
    """Compare (start, end] on aligned ticks. Observe new events only at polls."""
    first = bisect_right(events, start)
    stop = bisect_right(events, end)

    def simulate(night_cap):
        history = _History()
        for ts in events[:first]:
            history.add(ts)
        last = start
        tick = start
        cursor = first
        polls = empty = 0
        delays = []
        while tick < end or cursor < stop:
            tick += 900
            minutes = history.interval(tick, night_cap) if night_cap else 15
            if tick - last < minutes * 60:
                continue
            last = tick
            right = bisect_right(events, tick, cursor, stop)
            if tick <= end:
                polls += 1
                empty += right == cursor
            for ts in events[cursor:right]:
                history.add(ts)
                delays.append((tick - ts) / 60)
            cursor = right
        delays.sort()

        def percentile(p):
            return round(delays[ceil(p * len(delays)) - 1], 2) if delays else None

        return {
            "polls": polls, "empty_polls": empty,
            "p50_min": percentile(.5), "p95_min": percentile(.95),
            "p99_min": percentile(.99), "max_min": percentile(1),
            "within_15_pct": round(100 * bisect_right(delays, 15) / len(delays), 2) if delays else None,
        }

    fixed = simulate(None)
    adaptive = simulate(60)
    return {"messages": stop - first, "fixed": fixed, "adaptive": adaptive,
            "night_120": simulate(120), "comparison": compare(fixed, adaptive)}


def _saved_pct(fixed_val: int | None, adaptive_val: int | None) -> float | None:
    if fixed_val is None or adaptive_val is None or fixed_val == 0:
        return None
    return (fixed_val - adaptive_val) / fixed_val * 100.0


def compare(fixed: dict, adaptive: dict) -> dict:
    raw_polls_saved = _saved_pct(fixed.get("polls"), adaptive.get("polls"))
    raw_empty_saved = _saved_pct(fixed.get("empty_polls"), adaptive.get("empty_polls"))

    fixed_p95 = fixed.get("p95_min")
    adaptive_p95 = adaptive.get("p95_min")
    adaptive_within_15 = adaptive.get("within_15_pct")

    p95_delta_min = (
        round(adaptive_p95 - fixed_p95, 2)
        if fixed_p95 is not None and adaptive_p95 is not None
        else None
    )

    meets_target = (
        raw_polls_saved is not None
        and raw_polls_saved >= 30.0
        and adaptive_within_15 is not None
        and adaptive_within_15 >= 98.0
        and adaptive_p95 is not None
        and adaptive_p95 <= 15.0
    )

    return {
        "polls_saved_pct": round(raw_polls_saved, 2) if raw_polls_saved is not None else None,
        "empty_polls_saved_pct": round(raw_empty_saved, 2) if raw_empty_saved is not None else None,
        "p95_delta_min": p95_delta_min,
        "meets_target": meets_target,
    }
