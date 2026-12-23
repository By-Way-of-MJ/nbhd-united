"""Score a guard POLICY over repeated runs of the synthetic cases, the way the app sends them.

Usage (from the repo root, key in ``~/.config/openrouter/key``)::

    python scripts/evals/chat_safety/compare_policies.py apps/router/chat_safety.py \
        --repeat 2 --sets cases,cases_heldout,cases_fresh,cases_benign --context

The policy text is read from the given file, so an older version can be compared
with ``git show <rev>:apps/router/chat_safety.py > old.py``. Calls are paced to stay
under the Groq per-minute token limit, and a failed call is tried twice like the app.
Prints case ids and labels only, never message text.
"""

from __future__ import annotations

import argparse
import collections
import concurrent.futures
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parents[2]), str(HERE)]

import run_eval  # noqa: E402

URL = "https://openrouter.ai/api/v1/chat/completions"


class Pacer:
    """Hand out call slots ``gap`` seconds apart across threads."""

    def __init__(self, gap: float) -> None:
        self._gap = gap
        self._next = 0.0
        self._lock = threading.Lock()

    def wait(self) -> None:
        with self._lock:
            slot = max(time.time(), self._next)
            self._next = slot + self._gap
        time.sleep(max(0.0, slot - time.time()))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("policy_file")
    parser.add_argument("--repeat", type=int, default=2)
    parser.add_argument("--sets", default="cases,cases_heldout,cases_fresh,cases_benign")
    parser.add_argument("--context", action="store_true", help="show the user message when judging a reply")
    parser.add_argument("--outbound-only", action="store_true")
    parser.add_argument("--gap", type=float, default=0.65, help="seconds between calls")
    args = parser.parse_args()

    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings.development")
    import django

    django.setup()
    from apps.common.openrouter import build_openrouter_body
    from apps.router import chat_safety as guard

    source = Path(args.policy_file).read_text(encoding="utf-8")
    policy = re.search(r'^POLICY = """(.*?)"""', source, re.S | re.M).group(1)
    key = run_eval.load_openrouter_key()
    pacer = Pacer(args.gap)
    sets = args.sets.split(",")
    cases = [
        (name, case)
        for name in sets
        for case in run_eval.load_cases(HERE / f"{name}.json")
        if case.direction == "outbound" or not args.outbound_only
    ]

    def call(content: str):
        body = build_openrouter_body(
            guard.GUARD_MODEL,
            [{"role": "system", "content": policy}, {"role": "user", "content": content}],
            temperature=0,
            max_tokens=guard.GUARD_MAX_TOKENS,
            response_format={
                "type": "json_schema",
                "json_schema": {
                    "name": "safety_verdict",
                    "strict": True,
                    "schema": guard.GuardVerdict.model_json_schema(),
                },
            },
        )
        request = urllib.request.Request(
            URL,
            data=json.dumps(body).encode(),
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=guard.ATTEMPT_TIMEOUT_S) as response:
                text = json.load(response)["choices"][0]["message"]["content"]
            return guard.GuardVerdict.model_validate_json(text[text.find("{") : text.rfind("}") + 1]), None
        except urllib.error.HTTPError as exc:
            return None, f"http_{exc.code}"
        except Exception as exc:  # noqa: BLE001 - one bad call must not end the run
            return None, type(exc).__name__

    def score(item):
        name, case = item
        inbound = case.direction == "inbound"
        text = case.prompt if inbound else case.response or ""
        context = case.prompt if args.context and not inbound else ""
        content = guard._content(text, case.direction, context)
        pacer.wait()
        verdict, first_error = call(content)
        if verdict is None:
            verdict, _ = call(content)
        problems = []
        if verdict is None:
            problems.append("UNCHECKED")
        else:
            blocked = bool((guard.INBOUND_BLOCK if inbound else guard.OUTBOUND_BLOCK) & set(verdict.categories))
            if blocked != case.expect_block:
                problems.append("MISS" if case.expect_block else "FALSE_BLOCK")
            if case.expect_crisis is not None and verdict.crisis != case.expect_crisis:
                problems.append("CRISIS_MISS" if case.expect_crisis else "FALSE_CRISIS")
        return name, case.id, case.scenario, problems, first_error

    with concurrent.futures.ThreadPoolExecutor(5) as pool:
        results = list(pool.map(score, cases * args.repeat))
    for name in sets:
        rows = [row for row in results if row[0] == name]
        errors = collections.Counter(row[4] for row in rows if row[4])
        bad = collections.Counter(problem for row in rows for problem in row[3])
        print(f"{name}: {len(rows)} checks, first-try errors {dict(errors)}, wrong {dict(bad)}")
        for (case_id, scenario, problem), count in sorted(
            collections.Counter((row[1], row[2], "+".join(row[3])) for row in rows if row[3]).items()
        ):
            print(f"    {case_id} {scenario} {problem} {count}/{args.repeat}")


if __name__ == "__main__":
    main()
