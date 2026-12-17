"""Read-only fixture CLI. Copied alongside a versioned source directory by run.py."""

import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

root = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(root / "src"))
os.environ["MS_TEAMS_SINK_DB"] = str(root / "fixture.db")
os.environ["TZ"] = "Asia/Shanghai"
time.tzset()
from ms_teams import cli, config, sink


class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        instant = datetime(2026, 12, 17, 8, tzinfo=timezone.utc)
        return (
            instant.astimezone(tz) if tz else instant.astimezone().replace(tzinfo=None)
        )


config.datetime = sink.datetime = Clock
args = sys.argv[1:]
if args:
    parsed = cli.build_parser().parse_args(args)
    if not (
        (
            parsed.cmd == "sink"
            and parsed.sink_cmd
            in {
                "stats",
                "recent",
                "batch",
                "search",
                "query",
                "brief",
                "attention",
                "pending",
                "count",
            }
        )
        or (
            parsed.cmd in {"messages", "mentions", "pending", "search", "stats"}
            and getattr(parsed, "live", None) is False
        )
        or (parsed.cmd == "skill" and parsed.skill_action == "show")
    ):
        sys.exit("Offline benchmark only")
cli.main()
