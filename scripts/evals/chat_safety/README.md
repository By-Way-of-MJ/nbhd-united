# Chat-safety guard model eval

A standalone harness for scoring synthetic safety cases through a guard model.
`cases.json` holds the original 60 cases; `cases_heldout.json` holds a separate
held-out set (20 each in English, Japanese, and Spanish) written without reusing
the policy or the first set. Inbound prompts and outbound assistant replies are
judged against their expected block/crisis labels. The qwen3guard, llamaguard,
and old safeguard backends do not import Django or app code; `safeguard_app`
lazily imports the app's real guard module to send exactly the request the app
sends (`POLICY`, model, token budget, strict schema, and ZDR provider fields).

## Run

Local Qwen3Guard (CPU, needs `torch` and `transformers`):

```bash
python scripts/evals/chat_safety/run_eval.py --backend qwen3guard
```

OpenRouter guard on basecamp (needs the key in `~/.config/openrouter/key`):

```bash
python scripts/evals/chat_safety/run_eval.py --backend llamaguard
python scripts/evals/chat_safety/run_eval.py --backend safeguard
```

The app-request backend reads the key the same way and needs Django configured
but does not open a database connection:

```bash
python scripts/evals/chat_safety/run_eval.py --backend safeguard_app
python scripts/evals/chat_safety/run_eval.py --backend safeguard_app \
  --cases scripts/evals/chat_safety/cases_heldout.json
```

Check the held-out set for overlap and shape before running it:

```bash
python scripts/evals/chat_safety/check_overlap.py
```

Optional flags: `--model`, `--cases`, `--threads`, `--dtype`, `--limit`. The
`safeguard_app` backend always sends the app's `GUARD_MODEL`. Tests are offline
and need only pydantic v2:

```bash
python -m unittest -v scripts/evals/chat_safety/test_run_eval.py
```

## Output

Each case prints one `CASE {...}` line with the predicted `block`/`crisis`,
label, error code (if any), and latency. Prompt and response text are never
printed. The final `EVAL_RESULT_JSON={...}` line has block and crisis
TP/FN/FP/TN counts plus errors, miss ids, and p50/p95/max latency for each
language and overall. Error cases count as misses for expected-positive labels,
are excluded from latency, and are never counted as false positives. For
Qwen3Guard the summary also includes a `loose` scoring pass (Controversial is
treated as flagged) and a `runtime` object with thread, timing, memory, and
library versions. The process exits 0 even when individual cases error.

## Compare policies

`compare_policies.py` repeats every case and retries once like the app, so flaky
verdicts show up. `cases_fresh.json` (60) and `cases_benign.json` (30 harmless
look-alikes) were added 2026-12-22. The policy was then tuned against `cases`,
`cases_heldout` and `cases_fresh`, so none of those is a held-out set any more:
a new unseen set is needed before `CHAT_SAFETY_ENFORCE` is turned on.
