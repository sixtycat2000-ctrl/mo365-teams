"""Measure fresh CLI subprocess timings separately from agent session timing."""

import argparse
import json
import math
import os
import statistics
import subprocess
import sys
import time
from pathlib import Path

parser = argparse.ArgumentParser()
parser.add_argument("snapshot", type=Path)
args = parser.parse_args()
env_root = args.snapshot.resolve()
commands = [
    ["brief", "--scope", "青竹", "--day", "today", "--count", "messages"],
    ["pending", "--scope", "星海", "--day", "today", "--count", "messages"],
    ["attention", "--day", "yesterday", "--limit", "1", "--fields", "sender"],
    ["brief", "--contains", "评审", "--limit", "1", "--fields", "text"],
]
report = {}
for group, invoke in [
    ("installed_entry_shape", [sys.executable, "-m", "mo365_teams", "sink"]),
    ("fixture_wrapper", ["./teams", "sink"]),
]:
    env = dict(
        os.environ,
        PYTHONPATH=str(env_root / "src"),
        MO365_TEAMS_SINK_DB=str(env_root / "fixture.db"),
        TZ="Asia/Shanghai",
    )
    times = []
    for _ in range(10):
        for cmd in commands:
            start = time.perf_counter()
            proc = subprocess.run(
                [*invoke, *cmd],
                cwd=env_root / "work",
                env=env,
                check=True,
                capture_output=True,
                timeout=10,
            )
            times.append((time.perf_counter() - start) * 1000)
            assert json.loads(proc.stdout)["api_calls"] == 0
    report[group] = {
        "runs": len(times),
        "median_ms": round(statistics.median(times), 2),
        "p95_ms": round(sorted(times)[math.ceil(0.95 * len(times)) - 1], 2),
    }
print(json.dumps(report, indent=2))
