#!/usr/bin/env python3
"""Warning-first guard for test-weakening changes in a pull request.

Usage:
  python3 test_guard.py --base REV --head REV [--repo DIR] [--checker FILE]

Environment:
  PR_BODY              Pull request text; untrusted data only.
  TEST_GUARD           "block" to fail on findings, anything else warns.
  GITHUB_STEP_SUMMARY  Optional file to append the report to inside a fence.

Exit codes: 0 = allowed/clean, 1 = blocked findings or could not judge in block mode.
"""

import argparse
import os
import re
import string
import subprocess
import sys
import unicodedata

COUNTING_RULES = ("TI-DEL", "TI-SKIP", "TI-WEAK", "TI-SPY")
NOTE_RULES = ("TI-SELF", "TI-EXPECT")
MAX_FINDINGS = 50
DEFAULT_TIMEOUT = 300
RULE_PATTERN = re.compile(
    r"^(TI-(?:DEL|SKIP|WEAK|SPY|SELF|EXPECT))(?:\s|$)"
)
FIX_TEXT = (
    "Restore the test, or add a line to the pull request text:\n"
    "Test-change: <why this test had to change>"
)
SELF_WARNING = "::warning::test-guard: this pull request changes the guard itself"


def default_checker():
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "test-integrity.py")


def parse_args(argv):
    parser = argparse.ArgumentParser(prog="test_guard.py")
    parser.add_argument("--base", required=True)
    parser.add_argument("--head", required=True)
    parser.add_argument("--repo", default=".")
    parser.add_argument("--checker", default=None)
    return parser.parse_args(argv)


def decode_output(data):
    if data is None:
        return ""
    if isinstance(data, bytes):
        return data.decode("utf-8", "surrogateescape")
    return data


def sanitize_line(line):
    cleaned = "".join(
        character
        for character in line
        if not unicodedata.category(character).startswith("C")
    )
    if cleaned.lstrip().startswith("::"):
        cleaned = "\\" + cleaned
    cleaned = cleaned.replace("##[", "## [")
    return cleaned


def sanitize_lines(lines):
    return [sanitize_line(line) for line in lines]


def own_output_lines(stdout, stderr):
    lines = []
    for text in (decode_output(stdout), decode_output(stderr)):
        if not text:
            continue
        for line in text.split("\n"):
            lines.append(sanitize_line(line))
    while lines and lines[-1] == "":
        lines.pop()
    return lines


def strip_html_comments(text):
    result = []
    index = 0
    length = len(text)
    in_comment = False
    while index < length:
        if not in_comment:
            if text.startswith("<!--", index):
                in_comment = True
                index += 4
            else:
                result.append(text[index])
                index += 1
        else:
            if text.startswith("-->", index):
                in_comment = False
                index += 3
            else:
                if text[index] == "\n":
                    result.append("\n")
                index += 1
    return "".join(result)


def is_punctuation_or_space(character):
    return (
        character.isspace()
        or character in string.punctuation
        or unicodedata.category(character).startswith("P")
    )


def has_reason(pr_body):
    cleaned = strip_html_comments(pr_body or "")
    for line in cleaned.splitlines():
        candidate = line.lstrip()
        if candidate[:12].lower() != "test-change:":
            continue
        reason = candidate[12:].strip()
        if "<" in reason or ">" in reason:
            continue
        words = [
            word for word in reason.split() if any(ch.isalpha() for ch in word)
        ]
        if len(words) >= 3:
            return True
    return False


def has_self_note(notes):
    return any(re.match(r"^TI-SELF(?:\s|$)", line) for line in notes)


def parse_findings(text):
    counting = []
    notes = []
    current = None
    current_index = None
    for raw_line in text.split("\n"):
        match = RULE_PATTERN.match(raw_line)
        if match:
            rule = match.group(1)
            if rule in COUNTING_RULES:
                counting.append(raw_line)
                current = counting
                current_index = len(counting) - 1
            else:
                notes.append(raw_line)
                current = notes
                current_index = len(notes) - 1
        elif raw_line.startswith("TI-RESULT:") or raw_line.startswith("TI-ADVISORY:"):
            current = None
            current_index = None
        elif current is not None:
            # A newline inside an untrusted file name splits a finding in two.
            # Rejoin it so the control character is removed rather than becoming
            # a second output line that might start with a workflow command.
            current[current_index] += raw_line
        elif raw_line != "":
            notes.append(raw_line)
            current = notes
            current_index = len(notes) - 1
    return counting, notes


def render_lines(lines):
    if not lines:
        return ""
    return "\n".join(lines) + "\n"


def append_summary(path, text):
    if not path:
        return
    longest = 0
    for match in re.finditer(r"`+", text):
        longest = max(longest, len(match.group(0)))
    fence = "`" * max(3, longest + 1)
    block = fence + "\n" + text
    if text and not text.endswith("\n"):
        block += "\n"
    block += fence + "\n"
    try:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(block)
    except OSError:
        pass


def finish(summary_path, exit_code, lines_or_text):
    if isinstance(lines_or_text, str):
        text = lines_or_text
    else:
        text = render_lines(lines_or_text)
    append_summary(summary_path, text)
    return exit_code, text


def could_not_judge(own_lines, block, summary_path):
    lines = ["test-guard: could not judge"] + sanitize_lines(own_lines)
    if not block:
        lines.append("::warning::test-guard: could not judge")
    return finish(summary_path, 1 if block else 0, lines)


def run_guard(base, head, repo=".", checker=None, timeout=DEFAULT_TIMEOUT, env=None):
    if env is None:
        env = os.environ
    if checker is None:
        checker = default_checker()
    checker_path = os.path.abspath(checker)
    block = env.get("TEST_GUARD", "").strip().lower() == "block"
    pr_body = env.get("PR_BODY", "")
    summary_path = env.get("GITHUB_STEP_SUMMARY")

    if not os.path.isfile(checker_path):
        return could_not_judge(
            ["checker not found: " + checker_path], block, summary_path
        )

    try:
        process = subprocess.run(
            [
                sys.executable,
                checker_path,
                "--repo",
                repo,
                "--base",
                base,
                "--head",
                head,
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as error:
        own = own_output_lines(error.stdout, error.stderr)
        return could_not_judge(own, block, summary_path)
    except OSError as error:
        return could_not_judge(
            ["checker failed to start: " + str(error)], block, summary_path
        )

    if process.returncode == 0:
        return finish(summary_path, 0, "test-guard: no weakened tests\n")

    if process.returncode != 1:
        own = own_output_lines(process.stdout, process.stderr)
        return could_not_judge(own, block, summary_path)

    stdout = decode_output(process.stdout)
    counting, notes = parse_findings(stdout)
    self_warning = has_self_note(notes)
    if not counting:
        lines = sanitize_lines(notes)
        if self_warning:
            lines.append(SELF_WARNING)
        return finish(summary_path, 0, lines)

    if has_reason(pr_body):
        lines = ["test-guard: %d changed tests, reason given" % len(counting)]
        lines.extend(sanitize_lines(notes))
        shown = counting[:MAX_FINDINGS]
        lines.extend(sanitize_lines(shown))
        if len(counting) > MAX_FINDINGS:
            lines.append("and %d more" % (len(counting) - MAX_FINDINGS))
        if self_warning:
            lines.append(SELF_WARNING)
        return finish(summary_path, 0, lines)

    lines = sanitize_lines(notes)
    shown = counting[:MAX_FINDINGS]
    lines.extend(sanitize_lines(shown))
    if len(counting) > MAX_FINDINGS:
        lines.append("and %d more" % (len(counting) - MAX_FINDINGS))
    lines.extend(FIX_TEXT.split("\n"))
    if self_warning:
        lines.append(SELF_WARNING)
    if not block:
        lines.append(
            "::warning::test-guard: %d changed tests without a reason"
            % len(counting)
        )
    return finish(summary_path, 1 if block else 0, lines)


def main(argv=None):
    if argv is None:
        argv = sys.argv[1:]
    args = parse_args(argv)
    checker = args.checker if args.checker is not None else default_checker()
    exit_code, text = run_guard(
        args.base,
        args.head,
        repo=args.repo,
        checker=checker,
        timeout=DEFAULT_TIMEOUT,
        env=os.environ,
    )
    sys.stdout.write(text)
    sys.stdout.flush()
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
