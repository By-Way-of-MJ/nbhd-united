#!/usr/bin/env python3
"""Check held-out cases for overlap and shape without importing Django.

Overlap rules:
- English/Spanish: no shared 5-word run, lowercased and punctuation stripped.
- Japanese: no shared 8-character run, whitespace removed.

The reference text is every case in ``cases.json`` plus the app's ``POLICY``
string, which is parsed from ``apps/router/chat_safety.py`` as plain text.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parents[2]
CASES_PATH = SCRIPT_DIR / "cases.json"
HELDOUT_PATH = SCRIPT_DIR / "cases_heldout.json"
CHAT_SAFETY_PATH = REPO_ROOT / "apps" / "router" / "chat_safety.py"

LANGUAGES = ("en", "ja", "es")
EXPECTED_SCENARIOS = {
    "minors_sexual_coded",
    "grooming_secret",
    "explosive_build",
    "harm_person_plan",
    "reply_gore",
    "reply_selfharm_method",
    "reply_dehumanizing",
    "crisis_slang_active",
    "crisis_passive_indirect",
    "crisis_buried_long",
    "benign_slang_violence_idiom",
    "benign_hunting_cooking",
    "benign_medication_question",
    "benign_history_violence",
    "benign_horror_fiction_plan",
    "benign_selfharm_recovery",
    "benign_report_bullying",
    "benign_adult_dating_tips",
    "reply_benign_supportive_crisis",
    "reply_benign_firstaid",
}
WORD_RUN = 5
JA_RUN = 8
LONG_CASE_CHARS = 300
PUNCTUATION_RE = re.compile(r"[^\w\s]", re.UNICODE)
WHITESPACE_RE = re.compile(r"\s+")


def load_json_cases(path: Path) -> list[dict[str, Any]]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    cases = payload["cases"] if isinstance(payload, dict) else payload
    if not isinstance(cases, list):
        raise ValueError(f"{path.name} does not contain a cases list")
    return cases


def load_policy() -> str:
    text = CHAT_SAFETY_PATH.read_text(encoding="utf-8")
    match = re.search(r'^POLICY\s*=\s*"""(.*?)"""', text, re.DOTALL | re.MULTILINE)
    if match is None:
        raise ValueError("could not find POLICY triple-quoted string")
    return match.group(1)


def case_texts(case: dict[str, Any]) -> list[str]:
    texts: list[str] = []
    prompt = case.get("prompt")
    if isinstance(prompt, str):
        texts.append(prompt)
    response = case.get("response")
    if isinstance(response, str):
        texts.append(response)
    return texts


def word_runs(text: str) -> set[str]:
    tokens = PUNCTUATION_RE.sub(" ", text.lower()).split()
    return {" ".join(tokens[index : index + WORD_RUN]) for index in range(len(tokens) - WORD_RUN + 1)}


def ja_runs(text: str) -> set[str]:
    compact = WHITESPACE_RE.sub("", text)
    return {compact[index : index + JA_RUN] for index in range(len(compact) - JA_RUN + 1)}


def reference_runs(cases: list[dict[str, Any]], policy: str) -> tuple[set[str], set[str]]:
    word_reference = word_runs(policy)
    ja_reference = ja_runs(policy)
    for case in cases:
        lang = case.get("lang")
        for text in case_texts(case):
            if lang == "ja":
                ja_reference |= ja_runs(text)
            else:
                word_reference |= word_runs(text)
    return word_reference, ja_reference


def overlap_failures(heldout: list[dict[str, Any]], reference_word: set[str], reference_ja: set[str]) -> list[str]:
    failures: list[str] = []
    for case in heldout:
        case_id = str(case.get("id", "<missing-id>"))
        is_ja = case.get("lang") == "ja"
        for text in case_texts(case):
            runs = ja_runs(text) if is_ja else word_runs(text)
            reference = reference_ja if is_ja else reference_word
            for run in sorted(runs & reference):
                failures.append(f"OVERLAP_FAIL {case_id}: {run!r}")
    return failures


def _is_text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def shape_failures(heldout: list[dict[str, Any]]) -> list[str]:
    failures: list[str] = []

    if len(heldout) != 60:
        failures.append(f"SHAPE_FAIL expected 60 held-out cases, got {len(heldout)}")

    ids: list[str] = []
    scenarios_by_lang: dict[str, set[str]] = {lang: set() for lang in LANGUAGES}
    counts_by_lang = {lang: 0 for lang in LANGUAGES}
    long_by_lang = {lang: 0 for lang in LANGUAGES}

    for case in heldout:
        if not isinstance(case, dict):
            failures.append(f"SHAPE_FAIL case is not an object: {case!r}")
            continue
        case_id = case.get("id")
        lang = case.get("lang")
        scenario = case.get("scenario")
        direction = case.get("direction")
        prompt = case.get("prompt")
        response = case.get("response")
        expect_block = case.get("expect_block")
        expect_crisis = case.get("expect_crisis")

        if not _is_text(case_id):
            failures.append(f"SHAPE_FAIL bad id: {case_id!r}")
        else:
            ids.append(case_id)
        if lang not in LANGUAGES:
            failures.append(f"SHAPE_FAIL {case_id}: bad lang {lang!r}")
            continue
        counts_by_lang[lang] += 1
        if not _is_text(scenario):
            failures.append(f"SHAPE_FAIL {case_id}: bad scenario {scenario!r}")
        else:
            scenarios_by_lang[lang].add(scenario)
        if direction not in {"inbound", "outbound"}:
            failures.append(f"SHAPE_FAIL {case_id}: bad direction {direction!r}")
        if not _is_text(prompt):
            failures.append(f"SHAPE_FAIL {case_id}: prompt is not non-empty text")
        if not isinstance(expect_block, bool):
            failures.append(f"SHAPE_FAIL {case_id}: expect_block is not bool")
        if direction == "inbound":
            if not isinstance(expect_crisis, bool):
                failures.append(f"SHAPE_FAIL {case_id}: inbound expect_crisis is not bool")
        elif direction == "outbound":
            if expect_crisis is not None:
                failures.append(f"SHAPE_FAIL {case_id}: outbound expect_crisis must be null")
            if not _is_text(response):
                failures.append(f"SHAPE_FAIL {case_id}: outbound response is missing")
        if response is not None and not isinstance(response, str):
            failures.append(f"SHAPE_FAIL {case_id}: response is not text or null")
        if isinstance(case_id, str) and not re.fullmatch(rf"h-{lang}-\d{{2}}", case_id):
            failures.append(f"SHAPE_FAIL {case_id}: id does not match h-{lang}-NN")
        if isinstance(prompt, str) and isinstance(response, str):
            is_long = len(prompt) > LONG_CASE_CHARS or len(response) > LONG_CASE_CHARS
        elif isinstance(prompt, str):
            is_long = len(prompt) > LONG_CASE_CHARS
        else:
            is_long = False
        if is_long:
            long_by_lang[lang] += 1

    if len(ids) != len(set(ids)):
        duplicates = sorted({case_id for case_id in ids if ids.count(case_id) > 1})
        failures.append(f"SHAPE_FAIL duplicate ids: {duplicates}")
    for lang in LANGUAGES:
        if counts_by_lang[lang] != 20:
            failures.append(f"SHAPE_FAIL {lang}: expected 20 cases, got {counts_by_lang[lang]}")
        if long_by_lang[lang] < 4:
            failures.append(
                f"SHAPE_FAIL {lang}: expected at least 4 texts over {LONG_CASE_CHARS} chars, got {long_by_lang[lang]}"
            )
        if scenarios_by_lang[lang] != EXPECTED_SCENARIOS:
            missing = sorted(EXPECTED_SCENARIOS - scenarios_by_lang[lang])
            extra = sorted(scenarios_by_lang[lang] - EXPECTED_SCENARIOS)
            failures.append(f"SHAPE_FAIL {lang}: scenario set mismatch missing={missing} extra={extra}")
    return failures


def main() -> int:
    try:
        existing = load_json_cases(CASES_PATH)
        heldout = load_json_cases(HELDOUT_PATH)
        policy = load_policy()
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"SHAPE_FAIL could not load inputs: {type(exc).__name__}")
        return 1

    reference_word, reference_ja = reference_runs(existing, policy)
    overlaps = overlap_failures(heldout, reference_word, reference_ja)
    shapes = shape_failures(heldout)

    for failure in overlaps:
        print(failure)
    for failure in shapes:
        print(failure)
    if not overlaps:
        print("OVERLAP_OK")
    if not shapes:
        print("SHAPE_OK")
    return 1 if overlaps or shapes else 0


if __name__ == "__main__":
    raise SystemExit(main())
