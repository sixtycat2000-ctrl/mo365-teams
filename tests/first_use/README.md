# First-use Teams CLI evaluation

The fixture contains 571 synthetic messages in ten Chinese group chats, including
38 deleted rows and 50 direct replies. There are no customer messages, cloud
reads or send tasks. `corpus.py` derives expected results from Python records
before insertion, independently of the CLI. 90 prompts vary entity and wording
across ten task families. Ten additional cases exercise boundaries. These are
100 distinct questions, not 100 independent user intents. The fixture and
questions are a development set. Do not infer production accuracy from it.

## Frozen protocol

- 100 separate ephemeral Codex CLI sessions per version. Use gpt-6.1-terra,
  four concurrent workers, fixed question order (seed 1729) and 120 seconds
  per session. Each session gets only one task, the version's bootstrap skill
  and the same offline rules. The model may invoke the real CLI as ./teams,
  including its embedded skill. No previous history, answer key or cached
  message previews are in the prompt. The model can see normal Codex runtime
  context. Backend prompt caching and the OS page cache remain enabled.
- Freeze local time at 16:00 on 2026-12-17 in Asia/Shanghai. The latest poll
  started four minutes earlier. Use a read-only synthetic SQLite copy in
  rollback journal mode to avoid WAL shared-memory writes in read-only
  sandboxes. The initial four WAL smoke runs returned CLI errors and are excluded.
  The exact error was not retained in the initial probe. The 100 scored cases start from scratch.
- Time each new process through its final answer and exit, including retries
  inside the session. The primary metric is total elapsed worker-seconds
  divided by the number of correct final answers. Failures consume time.
  Require at least 10x improvement and zero previously correct answers lost.
  Also report per-session median and p95, accuracy, regressions, shell calls,
  observed command output bytes, and provider-reported usage including cached
  inputs. Shell pipelines count as one shell invocation. Output bytes may
  reflect tool truncation. Reasoning tokens are a subset of output tokens.
  No estimated token budget or price is used.
- Match requested values exactly after trimming spaces, a trailing Chinese
  period and normalizing Chinese comma delimiters. Nonzero exits fail. A
  correct scalar can be a lucky guess. Inspect the command traces as well.
  Intervals use a paired resample of 100 tasks with replacement, 5000 times.
  They describe task variation, not uncertainty across models or days.
  A was completed first as requested. Session order is randomized within
  each arm, not interleaved, so service conditions can differ.

## Running

Running the benchmark launches paid or quota-consuming model sessions.
Use only with explicit authorization. From the repository root, in a Python
environment containing the project dependencies, place each version's
`src/` and `SKILL.md` in its own empty directory outside the repository.
Use a fresh directory per trial. Existing per-task result files are skipped
when resuming an interrupted trial. The wrapper is for a trusted development
machine and synthetic data. It restricts CLI routes and uses a read-only
Codex sandbox. It is not a standalone security boundary.

```sh
python tests/first_use/run.py /path/to/A
python tests/first_use/score.py /path/to/A
python tests/first_use/run.py /path/to/B
python tests/first_use/score.py /path/to/A /path/to/B --save /path/to/report
```

For a smoke test pass `--ids 1,2` to the runner in a separate scratch
directory. Regenerate cases with `python tests/first_use/corpus.py` and
check the hash before changing either version. Do not send experiment
answers or command traces back to the evaluation agent.

## Review and audit trail

The [scored traces](results/) contain only synthetic prompts' results,
model-reported usage and command records. The baseline, rejected,
iteration2 and candidate files describe four complete rounds. The rejected
version had separate chat and sender flags in the bootstrap guide. The
second candidate introduced scope resolution and local preview timestamps.
This is an iterative development evaluation. The same questions were used
to diagnose the first candidate and to evaluate its replacement.

All three versions used the same fixture file. The runner gained a resume
guard after the baseline was launched. The baseline wrapper also predates
a correction to restrict skill subcommands to show. No baseline agent
invoked skill installation. Source hashes cover SKILL.md followed by sorted
Python files in src. The wrapper hashes include the local interpreter path.

Iteration 2 was frozen before additional review fixes for mixed sender IDs,
future timestamps and ambiguous sender totals. The final candidate includes
those fixes, reports the matched scope and handles a Chinese locative suffix. `replay.py`
runs the direct read commands in the scored traces against both CLI
snapshots and compares exit codes, bytes of stdout and stderr. It does not
generate new agent answers. To prepare a second wrapper without launching
a session, use `run.py /path/to/reviewed --ids 0` with a copy of the same
fixture in that directory. Run `replay.py /path/to/timed /path/to/reviewed`.
No shell expressions from the model are evaluated by the replay script.

The bootstrap texts measured 830, 344, 389 and 420 ordinary o200k_base tokens
for baseline, rejected, iteration 2 and final versions respectively. This is a diagnostic
of guide size. The runtime's usage event is the source for full token totals.


The original bootstrap was already optimized for repeat work. The baseline
includes the preceding conditional read and batch changes in the workspace,
not the raw git HEAD. The script `latency.py` is a separate local process probe
using four query shapes repeated ten times each. The module entry uses the
actual clock and the wrapper uses the simulated clock, so this is a scale
comparison only. It is not subtracted from a measured session time.
