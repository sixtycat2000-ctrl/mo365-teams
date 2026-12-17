"""Check that reviewed CLI responses match a timed snapshot, without invoking a model."""

import argparse
import json
import shlex
import subprocess
from pathlib import Path


def invoke(root, argv):
    run = subprocess.run(
        ["./teams", *argv],
        cwd=root / "work",
        capture_output=True,
        timeout=10,
        check=False,
        stdin=subprocess.DEVNULL,
    )
    return run.returncode, run.stdout, run.stderr


def replay(timed, reviewed):
    calls, differences, unsupported = 0, [], []
    for path in sorted((timed / "results").glob("*.json")):
        row = json.loads(path.read_text())
        for command, code, length, *_ in row["calls"]:
            parts = shlex.split(command)
            if len(parts) != 3 or parts[1] != "-lc":
                unsupported.append(row["id"])
                continue
            args = shlex.split(parts[2])
            if (
                len(args) < 3
                or args[:2] != ["./teams", "sink"]
                or args[2]
                not in {
                    "brief",
                    "attention",
                    "pending",
                    "recent",
                    "search",
                    "stats",
                }
            ):
                unsupported.append(row["id"])
                continue
            calls += 1
            a, b = (invoke(root, args[1:]) for root in (timed, reviewed))
            if a != b or a[0] != code or len(a[1]) + len(a[2]) != length:
                differences.append(row["id"])
    return {"executed": calls, "differences": differences, "unsupported": unsupported}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("timed", type=Path)
    parser.add_argument("reviewed", type=Path)
    args = parser.parse_args()
    print(json.dumps(replay(args.timed, args.reviewed)))
