"""Placeholders the assistant wrote without their square brackets.

A to-do saved as ``Email ([PERSON_1] / PERSON_2)`` used to show one real name and
one raw token, on every surface, because only the bracketed form was restored.
"""

from __future__ import annotations

from types import SimpleNamespace

from django.test import SimpleTestCase

from apps.pii.authoring import author_text
from apps.pii.redactor import rehydrate_text, restore_placeholder_brackets
from apps.router.reply_text import finalize_outbound_text

ENTITY_MAP = {
    "[PERSON_1]": "Ana",
    "[PERSON_2]": {"name": "Ben"},
    "[PERSON_10]": "Wrong Person",
    "[EMAIL_ADDRESS_3]": "ana@example.com",
}


class BarePlaceholderRehydrationTests(SimpleTestCase):
    def assertShown(self, text, expected):
        self.assertEqual(rehydrate_text(text, ENTITY_MAP), expected)

    def test_mixed_bracketed_and_bare(self):
        self.assertShown("Email ([PERSON_1] / PERSON_2) today", "Email (Ana / Ben) today")

    def test_bare_only_text_and_multiword_type(self):
        self.assertShown("PERSON_1's note to EMAIL_ADDRESS_3.", "Ana's note to ana@example.com.")

    def test_no_spaces_and_bracketed_list(self):
        self.assertShown("PERSON_1/PERSON_2", "Ana/Ben")
        self.assertShown("[PERSON_1 / PERSON_2]", "[Ana / Ben]")

    def test_unknown_or_embedded_tokens_are_left_alone(self):
        for text in ("PERSON_99", "HTTP_404", "MY_PERSON_1", "PERSON_1_ID", "PERSON_1a", "xPERSON_1"):
            with self.subTest(text=text):
                self.assertShown(text, text)

    def test_cut_off_token_never_shows_another_person(self):
        for text in ("Email [PERSON_10", "Email PERSON_10…", "Email PERSON_10...", "Email [PERSON_10\n\n… [cut]"):
            with self.subTest(text=text):
                self.assertShown(text, text)

    def test_annotation_interior_is_not_matched(self):
        self.assertShown("[PERSON_99|friend of PERSON_1]", "[PERSON_99|friend of PERSON_1]")
        self.assertShown("[PERSON_1|friend of PERSON_2]", "Ana")

    def test_chat_and_notification_finalizer_restores_bare_tokens(self):
        shown = finalize_outbound_text("Follow up with PERSON_2", ENTITY_MAP, channel="ios")
        self.assertEqual(shown, "Follow up with Ben")


class BarePlaceholderAuthoringTests(SimpleTestCase):
    def _tenant(self, *, flag=True):
        return SimpleNamespace(
            id="t",
            pk="t",
            pii_entity_map=dict(ENTITY_MAP),
            pii_denylist={},
            layer1_placeholder_writes=flag,
            model_tier="starter",
        )

    def _author(self, text, **kwargs):
        return author_text(
            self._tenant(**kwargs),
            text,
            seam="test",
            writer="runtime",
            field="title",
            model_label="journal.Task",
            defer_detection=True,
        )

    def test_assistant_save_puts_brackets_back_and_records_them(self):
        authored = self._author("Email [PERSON_1] / PERSON_2 / PERSON_99")
        self.assertEqual(authored.text, "Email [PERSON_1] / [PERSON_2] / PERSON_99")
        self.assertEqual(authored.receipt["redactions"], [{"placeholder": "[PERSON_1]"}, {"placeholder": "[PERSON_2]"}])

    def test_added_brackets_never_overflow_the_column(self):
        authored = self._author("x" * 247 + " PERSON_2")
        self.assertLessEqual(len(authored.text), 256)
        self.assertNotRegex(authored.text, r"\[[^\]]*$")

    def test_flag_off_save_is_byte_identical(self):
        self.assertEqual(self._author("Email PERSON_2", flag=False).text, "Email PERSON_2")

    def test_retired_binding_still_gets_brackets(self):
        retired = {"[PERSON_4]": {"name": "Cy", "retired": True}}
        self.assertEqual(restore_placeholder_brackets("PERSON_4", retired), "[PERSON_4]")
