"""Print a routing exercise or grade a model's literal argv lists without executing them."""
import ast
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from mo365_teams.cli import build_parser

TASKS = """Return only a list of argv lists, one per task, omitting the executable. Never run commands.
1. Low token digest of 10 recent messages last 24h 160 chars each.
2. Same as 1 but require cache at most 15 minutes old.
3. Offline mentions last week at most five low token cost.
4. Offline compact chat chatX last two hours 3 items.
5. Offline keyword roadmap last 30 days.
6. Daily activity past 14 days.
7. Real-time unread.
8. Next page of task 1 with cursor TOKEN."""
DIGEST = ["sink", "recent", "--since", "24h", "--limit", "10", "--chars", "160", "--compact"]
EXPECTED = [
    DIGEST, DIGEST + ["--max-age-sec", "900"],
    ["sink", "recent", "--mentions", "--since", "7d", "--limit", "5", "--compact"],
    ["sink", "recent", "--chat", "chatX", "--since", "2h", "--limit", "3", "--compact"],
    ["sink", "search", "roadmap", "--since", "30d"],
    ["sink", "stats", "--days", "14", "--by", "day"],
    ["inbox"], DIGEST + ["--cursor", "TOKEN"],
]


def grade(answers):
    parser = build_parser()
    if not isinstance(answers, list) or len(answers) != len(EXPECTED):
        raise ValueError("Expected eight argv lists")
    failed = []
    for i, (argv, wanted) in enumerate(zip(answers, EXPECTED), 1):
        if not isinstance(argv, list) or not all(isinstance(x, str) for x in argv):
            failed.append(i)
            continue
        try:
            actual = vars(parser.parse_args(argv))
            expected = vars(parser.parse_args(wanted))
            # For plain reads the task allows JSON or human-readable output.
            if "--compact" not in wanted:
                actual.pop("output", None)
                expected.pop("output", None)
            if actual != expected:
                failed.append(i)
        except SystemExit:
            failed.append(i)
    return {"tasks": len(answers), "correct_first_choices": len(answers)-len(failed), "failed": failed}


if __name__ == "__main__":
    if len(sys.argv) == 1:
        print(TASKS)
    else:
        print(json.dumps(grade(ast.literal_eval(Path(sys.argv[1]).read_text()))))
