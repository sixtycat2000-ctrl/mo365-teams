"""Deterministic intent regression. No model calls or natural-language grading."""

import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

from corpus import CHATS, PEOPLE, WORDS, seed

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT / "src"))


def request(case):
    i = (case["id"] - 1) // 10
    group = case["group"]
    chat = CHATS[i]
    routes = {
        "latest": ["messages", "--scope", chat, "--limit", "1"],
        "today": ["messages", "--in", chat, "--today", "--count"],
        "yesterday": ["messages", "--in", chat, "--yesterday", "--count"],
        "mention": ["mentions", "--scope", chat, "--today", "--count"],
        "author": ["messages", "--from", PEOPLE[i], "--today", "--count"],
        "keyword": ["search", WORDS[i], "--limit", "1"],
        "attachment": ["messages", "--in", chat, "--yesterday", "--count", "files"],
        "pending": ["pending", "--in", chat, "--today", "--count"],
        "brief": [
            "messages",
            "--scope",
            chat,
            "--today",
            "--limit",
            str(i % 3 + 1),
            "--fields",
            "text",
        ],
        "attention": [
            "mentions",
            "--in",
            chat,
            "--yesterday",
            "--limit",
            "1",
            "--fields",
            "sender",
        ],
        "empty": ["search", "绝密火星船票", "--count"],
        "missing": ["messages", "--scope", "海底实验室群", "--count"],
        "paging": ["messages", "--offset", "30", "--limit", "1"],
        "self": ["messages", "--from", "me", "--today", "--count"],
        "distinct": ["mentions", "--today", "--count", "senders"],
        "span": [
            "messages",
            "--in",
            "星海",
            "--since",
            "2026-12-16",
            "--has",
            "file",
            "--count",
        ],
    }
    if group == "fresh":
        stale = case["id"] == 82
        return [
            "messages",
            "--in",
            "青竹" if stale else "星海",
            "--max-age",
            "2m" if stale else "10m",
            "--limit",
            "1",
        ]
    return routes[group]


def extract(data, group):
    if data.get("withheld"):
        return "过期"
    if data.get("error") == "no_match":
        return "无"
    if "count" in data:
        return str(data["count"])
    if group == "attention":
        return data["rows"][0]["sender"]
    return ",".join(re.search(r"工单 (\d+)", row["text"])[1] for row in data["rows"])


def main():
    cases = [
        json.loads(line) for line in (HERE / "cases.jsonl").read_text().splitlines()
    ]
    checked = 0
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "src").symlink_to(ROOT / "src")
        (root / "work").mkdir()
        exe = root / "work" / "teams"
        exe.write_bytes((HERE / "entry.py").read_bytes())
        seed(root / "fixture.db")
        for case in cases:
            if case["group"] in {"live", "ambiguous"}:
                continue
            result = subprocess.run(
                [sys.executable, str(exe), *request(case), "--offline"],
                capture_output=True,
                timeout=10,
                check=False,
                env=dict(os.environ, TZ="Asia/Shanghai"),
            )
            if result.returncode != int(case["group"] == "missing"):
                raise RuntimeError(
                    f"Command failed on {case['id']}: {result.stderr[:200]}"
                )
            data = json.loads(result.stdout)
            assert data.get("api_calls", 0) == 0
            assert extract(data, case["group"]) == case["gold"], case["id"]
            checked += 1
    print(
        json.dumps(
            {"verified_cli_cases": checked, "agent_only_cases": len(cases) - checked}
        )
    )


if __name__ == "__main__":
    main()
