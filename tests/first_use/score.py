"""Score paired new-session runs and keep aggregate metrics separate from CLI traffic."""

import argparse
import hashlib
import json
import math
import random
import statistics
from pathlib import Path

HERE = Path(__file__).resolve().parent
CASES = [json.loads(line) for line in (HERE / "cases.jsonl").read_text().splitlines()]


def load(directory):
    rows = [
        json.loads((directory / "results" / f"{c['id']:03}.json").read_text())
        for c in CASES
    ]
    threads = [r["thread"] for r in rows if r["thread"]]
    if len(threads) != len(rows):
        raise ValueError("Missing session IDs")
    if len(threads) != len(set(threads)):
        raise ValueError("Session was reused")
    for c, r in zip(CASES, rows):
        answer = r["answer"].replace("，", ",").replace(" ", "").rstrip("。")
        assert c["id"] == r["id"]
        assert r["correct"] == (not r["status"] and answer == c["gold"])
    return rows


def metrics(rows):
    elapsed = [r["seconds"] for r in rows]
    correct = sum(r["correct"] for r in rows)

    def usage(key):
        if any(key not in r["usage"] for r in rows):
            return None
        return sum(r["usage"][key] for r in rows)

    return dict(
        tasks=len(rows),
        correct=correct,
        process_errors=sum(bool(r["status"]) for r in rows),
        missing_usage=sum(not r["usage"] for r in rows),
        total_s=round(sum(elapsed), 3),
        seconds_per_correct=round(sum(elapsed) / correct, 3) if correct else None,
        median_s=round(statistics.median(elapsed), 3),
        p95_s=sorted(elapsed)[math.ceil(0.95 * len(rows)) - 1],
        shell_calls=sum(len(r["calls"]) for r in rows),
        tool_bytes=sum(call[2] for r in rows for call in r["calls"]),
        input_tokens=usage("input_tokens"),
        cached_tokens=usage("cached_input_tokens"),
        uncached_tokens=(
            usage("input_tokens") - usage("cached_input_tokens")
            if all(r["usage"] for r in rows)
            else None
        ),
        output_tokens=usage("output_tokens"),
        reasoning_tokens=usage("reasoning_output_tokens"),
        cache_write_tokens=usage("cache_write_input_tokens"),
    )


def compare(a, b):
    if {r["thread"] for r in a if r["thread"]} & {r["thread"] for r in b}:
        raise ValueError("Non-independent sessions")
    pairs = list(zip(a, b))
    regressions = [x["id"] for x, y in pairs if x["correct"] and not y["correct"]]
    gains = [x["id"] for x, y in pairs if not x["correct"] and y["correct"]]

    def ratio(sample):
        old, new = zip(*sample)
        if not any(r["correct"] for r in old):
            return float("inf")
        return (
            sum(r["seconds"] for r in old)
            * sum(r["correct"] for r in new)
            / (sum(r["seconds"] for r in new) * sum(r["correct"] for r in old))
        )

    rng = random.Random(42)
    ratios = []
    deltas = []
    for _ in range(5000):
        sample = rng.choices(pairs, k=len(pairs))
        ratios.append(ratio(sample))
        deltas.append(sum(y["correct"] - x["correct"] for x, y in sample))

    def interval(values):
        return [round(sorted(values)[n], 3) for n in (125, 4874)]

    return dict(
        baseline=metrics(a),
        candidate=metrics(b),
        regressions=regressions,
        gains=gains,
        paired_accuracy_delta_pp_95=interval(deltas),
        raw_elapsed_ratio=round(
            sum(x["seconds"] for x in a) / sum(y["seconds"] for y in b), 3
        ),
        speedup=round(ratio(pairs), 3),
        paired_speedup_95=interval(ratios),
        median_paired_speedup=round(
            statistics.median(x["seconds"] / y["seconds"] for x, y in pairs), 3
        ),
        tenfold_without_regression=ratio(pairs) >= 10 and not regressions,
        groups={
            key: [
                [
                    sum(
                        row["correct"]
                        for c, row in zip(CASES, rows)
                        if c["group"] == key
                    ),
                    sum(c["group"] == key for c in CASES),
                ]
                for rows in (a, b)
            ]
            for key in sorted({c["group"] for c in CASES})
        },
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("baseline", type=Path)
    parser.add_argument("candidate", type=Path, nargs="?")
    parser.add_argument("--save", type=Path)
    options = parser.parse_args()
    a = load(options.baseline)
    b = load(options.candidate) if options.candidate else None
    report = compare(a, b) if b else metrics(a)
    report["case_sha256"] = hashlib.sha256(
        (HERE / "cases.jsonl").read_bytes()
    ).hexdigest()
    print(json.dumps(report, indent=2))
    if options.save:
        options.save.mkdir(parents=True, exist_ok=True)
        (options.save / "metrics.json").write_text(json.dumps(report, indent=2) + "\n")
        for name, rows in (("baseline", a), ("candidate", b)):
            if rows:
                with (options.save / f"{name}.jsonl").open("w") as out:
                    for row in rows:
                        # Ephemeral thread identifiers are not needed to reproduce scores.
                        item = {k: v for k, v in row.items() if k != "thread"}
                        item["calls"] = [call[:3] for call in row["calls"]]
                        print(json.dumps(item, ensure_ascii=False), file=out)
