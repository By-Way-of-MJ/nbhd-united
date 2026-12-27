"""Fixed rules for ID and account numbers, run beside the neural detector.

The neural model reads context well but is inconsistent on identifiers: it found
"536-22-8145" and missed "536 22 8145". These rules do not guess. A number
matches only when a word naming it sits directly in front ("SSN", "account
number", "マイナンバー"), or when its shape alone is distinctive (a dashed SSN).
Requiring the word is what keeps lift weights, dates, prices, step counts and
order totals out.

The rules see only text, never model output, so they also protect these numbers
while the model is unavailable, and an answer the shared detector remembers
cannot skip them: ``redactor._detect_pii`` runs them on every call.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass

from apps.pii.hygiene import contains_date, validate_structured
from apps.pii.pattern_recognizers import RecognizerResult

_SCORE = 1.0
_FLAGS = re.IGNORECASE

# Words that may sit between the naming word and the number. Every repeat is
# bounded, so a long run of near-matches cannot make matching slow.
_NUMBER_WORD = r"(?:(?:number|num|no|id|code|card|nr)\b\.?|[#＃]|番号)"
_OWNER = r"(?:\s(?:for|at|with|from|in)\s[a-z][a-z0-9&'. ]{0,30}?)?"
_LINK = r"(?:\s{0,3}(?:(?:is|was|are|it['’]?s)\b|[?:：=|\-–はがの]))"
_BRIDGE = rf"(?:\s{{0,3}}{_NUMBER_WORD}){{0,3}}{_OWNER}{_LINK}{{0,3}}\s{{0,3}}"
_BRIDGE_NEEDS_NUMBER_WORD = rf"(?:\s{{0,3}}{_NUMBER_WORD}){{1,3}}{_OWNER}{_LINK}{{0,3}}\s{{0,3}}"

# What follows a number that is really an amount ("250000 yen").
_AMOUNT = (
    r"\s?(?:円|万|%"
    r"|(?:yen|jpy|usd|eur|gbp|dollars?|euros?|pounds?|points?|pts|steps|followers|users|people|kcal)\b)"
)
_AMOUNT_RE = re.compile(_AMOUNT, _FLAGS)

# ASCII-only edges: Japanese has no word break between "1234567" and "です".
_END = rf"(?![A-Za-z0-9]|[.,]\d|{_AMOUNT})"

_GROUPED_DIGITS = r"\d{6,17}|\d{2,5}(?:[ \-]\d{2,5}){1,4}"
_ALNUM_ID = r"[a-z]{0,5}\d[a-z\d]{4,19}|[a-z]{0,3}\d{2,6}(?:\x20[a-z]?\d{2,6}|-[a-z]?\d{1,6}){1,5}"


def is_followed_by_amount_word(text: str, end: int) -> bool:
    return _AMOUNT_RE.match(text, end) is not None


def _digits(value: str) -> str:
    return "".join(ch for ch in value if ch.isdigit())


def _dashed_ssn_ok(value: str, _cue: str) -> bool:
    """Ranges the US never issues. 9xx stays in: those are ITINs."""
    area, group, serial = value.split("-")
    return area not in {"000", "666"} and group != "00" and serial != "0000"


def _account_ok(value: str, cue: str) -> bool:
    # "savings account 500000" is far more likely a balance than a number,
    # unless the text says "number".
    says_number = re.search(_NUMBER_WORD, cue, _FLAGS) is not None
    return 6 <= len(_digits(value)) <= 17 and (says_number or not _digits(value).endswith("000"))


def _six_digits(value: str, _cue: str) -> bool:
    return len(_digits(value)) >= 6


@dataclass(frozen=True)
class _Rule:
    pattern: re.Pattern[str]
    check: Callable[[str, str], bool] | None = None


def _named(cue: str, value: str, *, check=None, needs_number_word: bool = False) -> _Rule:
    bridge = _BRIDGE_NEEDS_NUMBER_WORD if needs_number_word else _BRIDGE
    return _Rule(re.compile(rf"(?P<cue>(?:{cue}){bridge})(?P<value>{value}){_END}", _FLAGS), check)


_ID_RULES = (
    # US Social Security number: by shape when dashed, by name otherwise.
    _Rule(re.compile(r"(?P<cue>)(?<![\w\-])(?P<value>\d{3}-\d{2}-\d{4})(?![\w\-])"), _dashed_ssn_ok),
    _named(r"\b(?:ssn|socials?(?:[ \-]security)?)\b", r"\d{3}[ .\-]?\d{2}[ .\-]?\d{4}"),
    # US tax identifiers (EIN, ITIN, TIN).
    _named(r"\b(?:ein|itin|tin)\b", r"\d{2}-?\d{7}|\d{3}[ \-]?\d{2}[ \-]?\d{4}"),
    _named(
        r"\b(?:tax(?:payer)?|employer)(?:\sidentification)?\b",
        r"\d{2}-?\d{7}|\d{3}[ \-]?\d{2}[ \-]?\d{4}",
        needs_number_word=True,
    ),
    # Japan's My Number.
    _named(r"マイナンバー|個人番号|\bmy\s?number\b|\bindividual\snumber\b", r"\d{4}[ \-]?\d{4}[ \-]?\d{4}"),
    _named(r"\bpassport\b|パスポート|旅券", r"[a-z]{0,2}\d{6,9}"),
    _named(
        r"\bdriver(?:'|’)?s?(?:'|’)?\slicen[cs]e\b|\bdriving\slicen[cs]e\b|運転免許証?|免許証",
        _ALNUM_ID,
        check=_six_digits,
    ),
    _named(r"\blicen[cs]e\b", _ALNUM_ID, check=_six_digits, needs_number_word=True),
    # Health identifiers. A US Medicare number has a fixed shape and few digits.
    _named(r"\bmedicare\b", r"\d[a-z][a-z\d]\d-?[a-z][a-z\d]\d-?[a-z]{2}\d{2}"),
    _named(r"\b(?:mrn|medical\srecord)\b|保険証|被保険者証?|診察券", _ALNUM_ID, check=_six_digits),
    _named(
        r"\b(?:insurance|health\splan|medicare|medicaid|nhs|member(?:ship)?|subscriber|beneficiary|policy|patient)(?:\sgroup)?\b",
        _ALNUM_ID,
        check=_six_digits,
        needs_number_word=True,
    ),
)

_ACCOUNT_RULES = (
    _named(r"\b(?:account|acct|a/c)\b\.?", _GROUPED_DIGITS, check=_account_ok),
    _named(r"\b(?:routing|aba)\b", r"\d{9}"),
    _named(r"口座|普通預金|普通|当座", r"\d{7}"),
)


class IdentifierRecognizer:
    """Same ``analyze`` contract as the other pattern recognizers."""

    def __init__(self, entity_type: str, rules: tuple[_Rule, ...]):
        self.entity_type = entity_type
        self._rules = rules

    def analyze(self, text, entities, nlp_artifacts=None):
        if not any(ch.isdigit() for ch in text):
            return []
        found = {}
        for rule in self._rules:
            for match in rule.pattern.finditer(text):
                value = match["value"]
                if contains_date(value) or not validate_structured(self.entity_type, value):
                    continue
                if rule.check is not None and not rule.check(value, match["cue"]):
                    continue
                span = match.span("value")
                found[span] = RecognizerResult(self.entity_type, *span, _SCORE)
        return [found[span] for span in sorted(found)]


def identifier_recognizers() -> dict[str, IdentifierRecognizer]:
    return {
        "ID_DOCUMENT": IdentifierRecognizer("ID_DOCUMENT", _ID_RULES),
        "ACCOUNT": IdentifierRecognizer("ACCOUNT", _ACCOUNT_RULES),
    }
