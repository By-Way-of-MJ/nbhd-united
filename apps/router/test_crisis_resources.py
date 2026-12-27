"""Pure helpers for the verified crisis-help block appended to iOS replies."""

from __future__ import annotations

import re
from zoneinfo import ZoneInfo

from django.test import SimpleTestCase

from apps.router.crisis_resources import (
    GLOBAL,
    JP_TZ,
    RESOURCES,
    US_TZ,
    clean_region,
    crisis_block,
    crisis_language,
    resolve_region,
    tz_country,
)


class CrisisResourceTests(SimpleTestCase):
    def test_tz_country(self):
        self.assertEqual(tz_country("Asia/Tokyo"), "JP")
        self.assertEqual(tz_country("America/Indiana/Knox"), "US")
        self.assertEqual(tz_country("Pacific/Honolulu"), "US")
        self.assertIsNone(tz_country("Europe/Paris"))
        self.assertIsNone(tz_country("UTC"))
        self.assertIsNone(tz_country(""))
        self.assertIsNone(tz_country(None))

    def test_every_us_and_jp_timezone_loads(self):
        for name in US_TZ | JP_TZ:
            with self.subTest(tz=name):
                ZoneInfo(name)
        self.assertEqual(len(US_TZ), 29)

    def test_resolve_region(self):
        cases = [
            (("JP", "Asia/Tokyo", None), ("JP", False)),
            (("US", "Asia/Tokyo", None), ("JP", True)),
            ((None, "America/Chicago", None), ("US", False)),
            ((None, "", "America/Denver"), ("US", False)),
            (("fr", "Europe/Paris", None), ("FR", True)),
            (("US", "Europe/London", None), ("US", True)),
            (("US", "UTC", None), ("US", False)),
            (("US", None, None), ("US", False)),
            (("US", "Etc/GMT+5", None), ("US", False)),
            ((" jp ", None, None), ("JP", False)),
            (("JPN", None, None), (None, False)),
            ((12, None, None), (None, False)),
            ((None, "UTC", ""), (None, False)),
        ]
        for args, expected in cases:
            with self.subTest(args=args):
                self.assertEqual(
                    resolve_region(
                        payload_region=args[0],
                        device_tz=args[1],
                        profile_tz=args[2],
                    ),
                    expected,
                )

    def test_clean_region(self):
        self.assertEqual(clean_region(" jp "), "JP")
        self.assertIsNone(clean_region("JPN"))
        self.assertIsNone(clean_region(12))
        self.assertIsNone(clean_region(None))

    def test_crisis_language(self):
        self.assertEqual(crisis_language("ja-JP", None), "ja")
        self.assertEqual(crisis_language(None, "ja"), "ja")
        self.assertEqual(crisis_language("es", "ja"), "en")
        self.assertEqual(crisis_language(None, None), "en")

    def test_crisis_block(self):
        jp_ja = crisis_block(country="JP", add_global=False, language="ja")
        self.assertIn("tel:0120061338", jp_ja)
        self.assertIn("0120-279-338", jp_ja)
        self.assertIn("[119](tel:119)", jp_ja)

        jp_en = crisis_block(country="JP", add_global=False, language="en")
        self.assertIn("tel:08003008355", jp_en)
        self.assertNotIn("findahelpline", jp_en)
        jp_en_global = crisis_block(country="JP", add_global=True, language="en")
        self.assertIn("tel:08003008355", jp_en_global)
        self.assertIn("findahelpline.com", jp_en_global)

        us_en = crisis_block(country="US", add_global=False, language="en")
        self.assertIn("tel:988", us_en)
        self.assertIn("presione 2", us_en)
        self.assertIn("[911](tel:911)", us_en)

        fr_en = crisis_block(country="FR", add_global=False, language="en")
        self.assertIn("findahelpline.com", fr_en)
        self.assertIn("your local emergency number", fr_en)
        self.assertNotIn("988", fr_en)
        self.assertNotIn("119", fr_en)
        self.assertNotIn("0120", fr_en)

        self.assertEqual(
            crisis_block(country="FR", add_global=True, language="en"),
            crisis_block(country="FR", add_global=False, language="en"),
        )

        self.assertIn("地域の緊急通報番号", crisis_block(country=None, add_global=False, language="ja"))

    def test_every_tel_target_is_digits_and_matches_the_visible_number(self):
        strings = []
        for languages in RESOURCES.values():
            for resources, emergency in languages.values():
                strings.extend([resources, emergency])
        for resources, emergency in GLOBAL.values():
            strings.extend([resources, emergency])

        for text in strings:
            tel_targets = re.findall(r"tel:(\d+)\)", text)
            self.assertEqual(len(tel_targets), text.count("tel:"))
            for visible, target in re.findall(r"\[([^\]]+)\]\(tel:(\d+)\)", text):
                self.assertEqual(target, visible.replace("-", ""))
