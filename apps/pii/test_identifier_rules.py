"""Tests for the fixed ID and account number rules (apps/pii/identifier_rules.py).

Every number here is invented. Each class covers one promise: named numbers are
caught, ordinary numbers are left alone, and the rules run whatever the neural
detector says.
"""

from __future__ import annotations

from unittest.mock import patch

from django.test import SimpleTestCase

from apps.pii import redactor
from apps.pii.config import TIER_POLICIES
from apps.pii.hygiene import validate_structured
from apps.pii.identifier_rules import identifier_recognizers

# (text, number that must not reach a provider)
ID_CASES = [
    ("My social security number is 536-22-8145, can you save it?", "536-22-8145"),
    ("Put 536-22-8145 on the tax form for Dana", "536-22-8145"),
    ("My social is 536 22 8145 for the form", "536 22 8145"),
    ("ssn 536228145", "536228145"),
    ("here's my ssn for the w9 - 219 09 9999", "219 09 9999"),
    ("what's my SSN? it's 219099999", "219099999"),
    ("| SSN | 219 09 9999 |", "219 09 9999"),
    ("Our EIN is 47-3829105", "47-3829105"),
    ("Tax ID number is 987654321", "987654321"),
    ("マイナンバーは123456789018です", "123456789018"),
    ("My Number is 1234 5678 9018", "1234 5678 9018"),
    ("Passport number 531284907 expires in May", "531284907"),
    ("パスポート番号はTK1234567です", "TK1234567"),
    ("My driver's license is D1234567 (California)", "D1234567"),
    ("My driver's license number is D123 4567 8901", "D123 4567 8901"),
    ("driver’s licence number MORGA657054SM9IJ", "MORGA657054SM9IJ"),
    ("運転免許証番号 301234567890", "301234567890"),
    ("My insurance member ID is XYZ908172635", "XYZ908172635"),
    ("Insurance group number 0098213", "0098213"),
    ("Medicare number 1EG4-TE5-MK73", "1EG4-TE5-MK73"),
    ("Medical record number MRN 00482913", "00482913"),
    ("保険証番号は12345678", "12345678"),
]
ACCOUNT_CASES = [
    ("Routing number 021000021", "021000021"),
    ("My checking account number is 4839 2017 5566", "4839 2017 5566"),
    ("My account number at Chase is 000123456789", "000123456789"),
    ("Send it to MUFG Shibuya branch 135, account 1234567", "1234567"),
    ("acct # 0012-3456-789", "0012-3456-789"),
    ("普通 口座番号 1234567 に振り込んで", "1234567"),
    ("口座番号：７６５４３２１", "７６５４３２１"),
]
ORDINARY = [
    "Squat 100 kg, 105 kg, 110 kg",
    "Deadlift 120 140 160, then a 20 minute walk",
    "my weight is 82",
    "My number one goal is 10000 steps",
    "my number is 415-555-0188",
    "updated my account 3 times",
    "account for 2026 goals",
    "opened the account 2026-12-01",
    "account 12-25-2026 closing",
    "savings account: 1,250,000",
    "my savings account is 500000 yen",
    "口座に1000000円入れた",
    "普通 100円",
    "member since 20191201",
    "5 members 2024 2025",
    "insurance costs 120000 a year",
    "policy 2026",
    "driver's license expires 2027-03-01",
    "passport expires 2028",
    "health plan: 3 walks, 10000 steps",
    "order #123456789",
    "ISBN 978-3-16-148410-0",
    "2026-12-25 12:30",
]


def _rule_hits(text: str) -> list[str]:
    return [
        text[hit.start : hit.end]
        for entity_type, recognizer in identifier_recognizers().items()
        for hit in recognizer.analyze(text, [entity_type])
    ]


def _final_hits(text: str, raw=()) -> list[tuple[str, str]]:
    """Run the real detection path with ``raw`` as the neural detector's answer."""
    policy = TIER_POLICIES["starter"]
    with patch("apps.pii.engine.get_pii_pipeline", return_value=lambda _text: [dict(span) for span in raw]):
        found = redactor._detect_pii(text, policy["entities"], policy["score_threshold"])
    found = redactor._filter_results(found, text, set(), denylist={}, tenant=None)
    return [(hit.entity_type, text[hit.start : hit.end]) for hit in found]


def _raw(text: str, value: str, label: str) -> dict:
    start = text.index(value)
    return {"entity_group": label, "score": 0.99, "word": value, "start": start, "end": start + len(value)}


class IdentifierRulesTest(SimpleTestCase):
    def test_named_numbers_are_found_exactly(self):
        for text, number in ID_CASES + ACCOUNT_CASES:
            with self.subTest(text=text):
                self.assertEqual(_rule_hits(text), [number])

    def test_ordinary_numbers_are_left_alone(self):
        for text in ORDINARY:
            with self.subTest(text=text):
                self.assertEqual(_rule_hits(text), [])

    def test_dashed_ssn_ranges_never_issued_are_left_alone(self):
        for value in ("000-12-3456", "666-12-3456", "123-00-4567", "123-45-0000"):
            with self.subTest(value=value):
                self.assertEqual(_rule_hits(f"part {value} in stock"), [])


class IdentifierRulesInDetectionTest(SimpleTestCase):
    def test_rules_apply_when_the_detector_finds_nothing(self):
        # Also covers remembered and batched answers: both only replace what the
        # neural pipeline returns.
        for entity_type, cases in (("ID_DOCUMENT", ID_CASES), ("ACCOUNT", ACCOUNT_CASES)):
            for text, number in cases:
                with self.subTest(text=text):
                    self.assertEqual(_final_hits(text), [(entity_type, number)])

    def test_rules_apply_when_the_detector_is_unavailable(self):
        policy = TIER_POLICIES["starter"]
        text = "ssn 536 22 8145"
        with patch("apps.pii.engine.get_pii_pipeline", side_effect=RuntimeError("detector down")):
            found = redactor._detect_pii(text, policy["entities"], policy["score_threshold"])
        self.assertEqual(
            [(hit.entity_type, text[hit.start : hit.end]) for hit in found], [("ID_DOCUMENT", "536 22 8145")]
        )

    def test_rule_wins_over_a_partial_neural_span(self):
        text = "My checking account number is 4839 2017 5566"
        self.assertEqual(
            _final_hits(text, [_raw(text, "4839 2017", "financial.bank_account")]), [("ACCOUNT", "4839 2017 5566")]
        )

    def test_naming_words_are_trimmed_from_a_neural_span(self):
        text = "Dana's card reads ref D1234567 today"
        self.assertEqual(
            _final_hits(text, [_raw(text, "ref D1234567", "identity.drivers_license")]), [("ID_DOCUMENT", "D1234567")]
        )

    def test_amounts_and_sizes_the_model_mislabels_are_left_alone(self):
        for text, value, label in (
            ("my savings account is 500000 yen", "is 500000 yen", "financial.bank_account"),
            ("my savings account is 500000 yen", "is 500000", "financial.bank_account"),
            ("passport photo 35x45mm", "photo 35x45mm", "identity.passport"),
        ):
            with self.subTest(text=text):
                self.assertEqual(_final_hits(text, [_raw(text, value, label)]), [])


class GroupedNumberValidationTest(SimpleTestCase):
    def test_grouped_numbers_are_valid(self):
        for value in ("4839 2017 5566", "536 22 8145", "D123 4567 8901", "７６５４３２１"):
            with self.subTest(value=value):
                self.assertTrue(validate_structured("ACCOUNT", value))
                self.assertTrue(validate_structured("ID_DOCUMENT", value))

    def test_prose_dates_and_short_pairs_are_not(self):
        for value in ("18 29", "is D1234567", "12 25 2026", "2026-12-25 12:30", "room 1234567"):
            with self.subTest(value=value):
                self.assertFalse(validate_structured("ACCOUNT", value))

    def test_crypto_addresses_still_reject_spaces(self):
        self.assertFalse(validate_structured("CRYPTO_ADDRESS", "4839 2017 5566"))
