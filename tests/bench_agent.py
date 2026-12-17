from __future__ import annotations

import argparse
import json
import math
import os
import statistics
import subprocess
import sys
import time
from pathlib import Path

RUNS = 20
LIMITS = (20, 100)


def p95(vals: list[float]) -> float:
    ordered = sorted(vals)
    return ordered[math.ceil(0.95 * len(ordered)) - 1]


def decode_compact(data: dict) -> list[dict]:
    cols, rows, chats = data.get("columns"), data.get("rows"), data.get("chats")
    if not (isinstance(cols, list) and isinstance(rows, list) and isinstance(chats, list)):
        raise ValueError("invalid compact structure")
    if "chat_index" not in cols or any(not isinstance(c, list) or len(c) != 2 for c in chats):
        raise ValueError("invalid compact schema")
    out: list[dict] = []
    for row in rows:
        if not isinstance(row, list) or len(row) != len(cols):
            raise ValueError("compact row length mismatch")
        item: dict = {}
        for key, val in zip(cols, row):
            if key == "chat_index":
                if type(val) is not int or not (0 <= val < len(chats)):
                    raise ValueError("invalid chat_index")
                item["chat"], item["chat_title"] = chats[val]
            else:
                item[key] = val
        out.append(item)
    return out


def run_once(root: Path, env: dict[str, str], args: list[str]) -> tuple[dict, bytes, float]:
    t0 = time.perf_counter()
    proc = subprocess.run(
        [sys.executable, "-m", "mo365_teams", *args],
        cwd=root,
        env=env,
        capture_output=True,
        check=False,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    if proc.returncode != 0:
        raise RuntimeError(f"cli exited with status {proc.returncode}")
    try:
        payload = json.loads(proc.stdout.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise RuntimeError("cli emitted invalid json") from None
    api_calls = payload.get("api_calls") if isinstance(payload, dict) else None
    if type(api_calls) is not int or api_calls != 0:
        raise AssertionError("expected zero api_calls")
    return payload, proc.stdout, elapsed_ms


def bench_workload(root: Path, env: dict[str, str], limit: int, tokenizer=None) -> dict:
    base_args = ["sink", "recent", "--since", "7d", "--limit", str(limit), "--chars", "180"]
    comp_args = [*base_args, "--compact"]
    b_bytes, c_bytes, b_ms, c_ms = [], [], [], []
    row_count = 0
    tokens = {}
    for idx in range(RUNS):
        if idx % 2 == 0:
            b_data, bb, bm = run_once(root, env, base_args)
            c_data, cb, cm = run_once(root, env, comp_args)
        else:
            c_data, cb, cm = run_once(root, env, comp_args)
            b_data, bb, bm = run_once(root, env, base_args)
        messages = b_data.get("messages")
        if not isinstance(messages, list) or not messages:
            raise AssertionError("baseline messages must be nonempty")
        if decode_compact(c_data) != messages:
            raise AssertionError("compact decode mismatch")
        row_count = len(messages)
        if idx == 0 and tokenizer:
            before, after = [len(tokenizer.encode_ordinary(raw.decode())) for raw in (bb, cb)]
            tokens = {"o200k_base_tokens": [before, after],
                      "token_savings_pct": round(100*(before-after)/before, 2)}
        b_bytes.append(len(bb))
        c_bytes.append(len(cb))
        b_ms.append(bm)
        c_ms.append(cm)
    b_med_bytes = statistics.median(b_bytes)
    c_med_bytes = statistics.median(c_bytes)
    reduction_pct = ((b_med_bytes - c_med_bytes) / b_med_bytes) * 100.0
    return {
        **tokens,
        "limit": limit,
        "runs": RUNS,
        "returned_rows": row_count,
        "cli_invocations_per_task": 1,
        "api_calls": 0,
        "baseline_median_bytes": b_med_bytes,
        "compact_median_bytes": c_med_bytes,
        "median_bytes_reduction_pct": round(reduction_pct, 2),
        "baseline_ms_median": round(statistics.median(b_ms), 2),
        "baseline_ms_p95": round(p95(b_ms), 2),
        "compact_ms_median": round(statistics.median(c_ms), 2),
        "compact_ms_p95": round(p95(c_ms), 2),
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--tokens", action="store_true", help="Use optional tiktoken (first use downloads encoding)")
    tokenizer = None
    if parser.parse_args().tokens:
        import tiktoken
        tokenizer = tiktoken.get_encoding("o200k_base")
    root = Path(__file__).resolve().parents[1]
    env = dict(os.environ)
    env["PYTHONPATH"] = str(root / "src")
    results = [bench_workload(root, env, limit, tokenizer) for limit in LIMITS]
    print(json.dumps({"workloads": results}, indent=2))


if __name__ == "__main__":
    main()
