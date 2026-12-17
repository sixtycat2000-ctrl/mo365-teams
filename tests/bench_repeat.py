#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
import statistics
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

TIMEOUT_SECONDS = 10
CHAT_SAMPLE_SIZE = 16
ROUNDS = 5
COMPARE_KEYS = ("rows", "columns", "chats", "has_more", "next_cursor")


def build_env() -> dict[str, str]:
    src_dir = str(Path(__file__).resolve().parents[1] / "src")
    env = os.environ.copy()
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{src_dir}{os.pathsep}{existing}" if existing else src_dir
    return env


def run_sink(
    args: list[str],
    env: dict[str, str],
    stdin_text: str | None = None,
) -> tuple[str, dict[str, Any]]:
    cmd = [sys.executable, "-m", "mo365_teams", "sink", *args]
    try:
        proc = subprocess.run(
            cmd,
            input=stdin_text,
            env=env,
            capture_output=True,
            text=True,
            timeout=TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        raise RuntimeError("cli_timeout") from None
    if proc.returncode != 0:
        raise RuntimeError(f"cli_failed:rc={proc.returncode}")
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError:
        raise RuntimeError("invalid_json_output") from None
    if not isinstance(payload, dict):
        raise RuntimeError("unexpected_json_root")
    return proc.stdout, payload


def assert_offline(payload: dict[str, Any]) -> None:
    if payload.get("api_calls") != 0:
        raise RuntimeError("unexpected_api_calls")


def measure_etag(env: dict[str, str], enc: Any | None) -> dict[str, Any]:
    args = ["recent", "--since", "7d", "--compact", "--limit", "20"]
    baseline, conditional = [], []
    tag = None
    for _ in range(20):
        raw, normal = run_sink(args, env)
        flags = ["--etag"] if tag is None else ["--if-none-match", tag]
        short, result = run_sink(args + flags, env)
        assert_offline(normal)
        assert_offline(result)
        if tag is None:
            original = normal
            tag = result.get("etag")
            if not tag or not normal.get("count"):
                raise RuntimeError("expected_nonempty_tagged_page")
            verify_parity([original], [result])
        elif not result.get("unchanged") or result.get("etag") != tag or "rows" in result:
            raise RuntimeError("preview_changed_during_repeat_test")
        verify_parity([original], [normal])
        baseline.append(raw)
        conditional.append(short)

    report = {"checks": len(baseline), "rows": original["count"],
              "regular_bytes": len(baseline[0].encode()),
              "unchanged_bytes": len(conditional[-1].encode())}
    if enc is not None:
        before, after = [[len(enc.encode_ordinary(raw)) for raw in group]
                         for group in (baseline, conditional)]
        report.update(regular_tokens=before[0], first_tagged_tokens=after[0],
                      unchanged_tokens=after[-1], total_tokens=[sum(before), sum(after)],
                      factor=round(sum(before)/sum(after), 2))
    return report


def select_chat_ids(env: dict[str, str], count: int) -> list[str]:
    _, data = run_sink(
        ["recent", "--since", "30d", "--limit", "1000", "--compact"], env
    )
    assert_offline(data)
    chats = data.get("chats")
    if not isinstance(chats, list):
        raise RuntimeError("invalid_chats_list")
    ids: list[str] = []
    seen: set[str] = set()
    for entry in chats:
        if isinstance(entry, list) and entry and isinstance(entry[0], str):
            cid = entry[0]
            if cid and cid not in seen:
                seen.add(cid)
                ids.append(cid)
                if len(ids) == count:
                    break
    if len(ids) < count:
        raise RuntimeError(f"insufficient_chats:found={len(ids)}:required={count}")
    return ids


def run_individual_round(
    chat_ids: list[str], env: dict[str, str]
) -> tuple[list[dict[str, Any]], float]:
    results: list[dict[str, Any]] = []
    t0 = time.perf_counter()
    for cid in chat_ids:
        _, payload = run_sink(
            ["recent", "--since", "30d", "--compact", "--chat", cid, "--limit", "5"],
            env,
        )
        assert_offline(payload)
        results.append(payload)
    return results, time.perf_counter() - t0


def run_batch_round(
    chat_ids: list[str], env: dict[str, str]
) -> tuple[list[dict[str, Any]], float]:
    t0 = time.perf_counter()
    req_json = json.dumps(
        [{"chat": cid, "since": "30d", "limit": 5} for cid in chat_ids]
    )
    _, payload = run_sink(["batch"], env, stdin_text=req_json)
    assert_offline(payload)
    results = payload.get("results")
    if not isinstance(results, list) or len(results) != len(chat_ids):
        raise RuntimeError("invalid_batch_results")
    for item in results:
        if not isinstance(item, dict):
            raise RuntimeError("invalid_batch_item")
        assert_offline(item)
    return results, time.perf_counter() - t0


def verify_parity(
    ind_results: list[dict[str, Any]], batch_results: list[dict[str, Any]]
) -> None:
    if len(ind_results) != len(batch_results):
        raise RuntimeError("result_length_mismatch")
    for idx, (ind, bat) in enumerate(zip(ind_results, batch_results)):
        for key in COMPARE_KEYS:
            if ind.get(key) != bat.get(key):
                raise RuntimeError(f"batch_mismatch:index={idx}:field={key}")


def measure_batch(env: dict[str, str]) -> dict[str, Any]:
    chat_ids = select_chat_ids(env, CHAT_SAMPLE_SIZE)
    ind_times: list[float] = []
    batch_times: list[float] = []

    for round_idx in range(ROUNDS):
        if round_idx % 2 == 0:
            ind_res, ind_sec = run_individual_round(chat_ids, env)
            bat_res, bat_sec = run_batch_round(chat_ids, env)
        else:
            bat_res, bat_sec = run_batch_round(chat_ids, env)
            ind_res, ind_sec = run_individual_round(chat_ids, env)
        verify_parity(ind_res, bat_res)
        ind_times.append(ind_sec)
        batch_times.append(bat_sec)

    ind_med = statistics.median(ind_times)
    bat_med = statistics.median(batch_times)
    return {
        "chats": len(chat_ids),
        "rounds": ROUNDS,
        "individual_cli_calls": len(chat_ids),
        "batch_cli_calls": 1,
        "cli_count_ratio": round(len(chat_ids) / 1.0, 2),
        "individual_median_s": round(ind_med, 4),
        "batch_median_s": round(bat_med, 4),
        "wall_speedup": round(ind_med / bat_med, 4) if bat_med > 0 else 0.0,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Offline repeat/batch benchmark")
    parser.add_argument(
        "--tokens",
        action="store_true",
        help="Include tiktoken o200k_base token counts",
    )
    args = parser.parse_args(argv)

    enc = None
    if args.tokens:
        try:
            import tiktoken  # type: ignore[import-not-found]
        except ImportError:
            print("error: tiktoken_not_installed", file=sys.stderr)
            return 1
        enc = tiktoken.get_encoding("o200k_base")

    env = build_env()
    try:
        report = {
            "etag_repeat": measure_etag(env, enc),
            "batch_vs_individual": measure_batch(env),
        }
    except RuntimeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
