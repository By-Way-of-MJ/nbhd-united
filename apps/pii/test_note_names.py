"""New people's names in assistant-written notes are hidden for listed tenants only."""

import re
import time
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase, override_settings

from apps.journal.models import Document
from apps.pii import note_names
from apps.pii.authoring import author_text
from apps.pii.redactor import rehydrate_for_tenant
from apps.pii.repair_sweep import repair_tenant
from apps.pii.shared_client import PartialSpans
from apps.tenants.services import create_tenant

NOTE = "# Plan\n\n- Call Kenji about the boat\n- Lunch with Farida\n- Trip to Osaka\n- Olivia rests today"
LABELS = {"Kenji": "FIRSTNAME", "Farida": "FIRSTNAME", "Olivia": "FIRSTNAME", "Mark": "FIRSTNAME", "Osaka": "CITY"}


def _detector(text):
    """Finds every listed word, but in a whole note joins people like the real one can."""
    return [
        {"entity_group": LABELS[match.group()], "score": 0.99, "start": match.start(), "end": match.end()}
        for match in re.finditer("|".join(LABELS), text)
    ]


class PieceTests(SimpleTestCase):
    def test_offsets_point_into_the_text_and_nothing_is_lost(self):
        long_line = "Talked to Kenji about it. " * 30 + "x" * 600
        text = f"# Title\n\n---\n12:30\n{long_line}\n会議は田中さんと。{'次は佐藤さん。' * 60}\nlast"
        found = note_names.pieces(text)
        for offset, piece in found:
            self.assertEqual(text[offset : offset + len(piece)], piece)
            self.assertLessEqual(len(piece), note_names.MAX_PIECE_CHARS)
        joined = "".join(piece for _, piece in found)
        self.assertEqual(joined, text.replace("\n", "").replace("---", "").replace("12:30", ""))
        self.assertEqual(sum(piece.count("Kenji") for _, piece in found), 30)
        self.assertEqual(sum(piece.count("佐藤") for _, piece in found), 60)


class NoteNamesTests(TestCase):
    def setUp(self):
        self.tenant = create_tenant(display_name="Olivia Hart", telegram_chat_id=91827)
        self.tenant.layer1_placeholder_writes = True
        self.tenant.status = "active"
        self.tenant.save()
        self.detect = _detector
        patcher = patch("apps.pii.engine.get_pii_pipeline", return_value=lambda text: self.detect(text))
        patcher.start()
        self.addCleanup(patcher.stop)

    def on(self):
        return override_settings(PII_NOTE_NAMES_TENANT_IDS=frozenset({str(self.tenant.pk)}))

    def note(self, markdown=NOTE, **receipt):
        return Document.objects.create(
            tenant=self.tenant,
            kind="memory",
            slug=f"n{Document.objects.count()}",
            title="Notes",
            markdown=markdown,
            pii_receipts={"markdown": {"state": "unconfirmed", **receipt}},
        )

    def sweep(self, row):
        self.tenant.refresh_from_db()
        repair_tenant(self.tenant, alert=False)
        row.refresh_from_db()
        self.tenant.refresh_from_db()
        return row.pii_receipts["markdown"]

    def people(self):
        return sorted(e["name"] for key, e in self.tenant.pii_entity_map.items() if key.startswith("[PERSON_"))

    def test_other_tenants_are_unchanged(self):
        row = self.note()
        receipt = self.sweep(row)
        self.assertEqual(row.markdown, NOTE)
        self.assertEqual(self.tenant.pii_entity_map, {})
        self.assertEqual(receipt["state"], "residual")
        self.assertNotIn("people_checked", receipt)

    def test_hides_new_people_but_not_places_or_the_owner(self):
        row = self.note()
        with self.on():
            receipt = self.sweep(row)
        self.assertEqual(self.people(), ["Farida", "Kenji"])
        self.assertNotIn("Kenji", row.markdown)
        self.assertNotIn("Farida", row.markdown)
        self.assertIn("Osaka", row.markdown)
        self.assertIn("Olivia", row.markdown)
        self.assertEqual(rehydrate_for_tenant(self.tenant, row.markdown), NOTE)
        self.assertEqual(receipt["residual_spans"], {"count": 1, "kinds": {"LOCATION": 1}})
        for entry in self.tenant.pii_entity_map.values():
            self.assertEqual(entry["minted_from"], "note")
            self.assertTrue(entry["minted_at"])

    def test_neighbouring_lines_stay_two_people(self):
        row = self.note("Kenji\nFarida\nMark the task done")
        with self.on():
            self.sweep(row)
        self.assertEqual(self.people(), ["Farida", "Kenji"])
        self.assertTrue(row.markdown.endswith("\nMark the task done"))

    def test_a_name_that_is_also_a_word_is_left_alone_unless_it_is_a_full_name(self):
        text = "Ask Mark today\nWe mark the lawn\nDinner with Mark Farida"
        row = self.note(text)
        with self.on():
            receipt = self.sweep(row)
        self.assertEqual(self.people(), ["Mark Farida"])
        self.assertEqual(rehydrate_for_tenant(self.tenant, row.markdown), text)
        self.assertEqual(receipt["residual_spans"]["kinds"], {"PERSON": 1})
        self.assertTrue(note_names.may_hide("Kenji", "Kenji is here"))
        self.assertFalse(note_names.may_hide("Sora", "Sora saw the sora"))
        self.assertTrue(note_names.may_hide("kenji", "met kenji"))

    def test_name_the_owner_said_is_not_private_stays(self):
        self.tenant.pii_denylist = {"kenji": {"reason": "user"}}
        self.tenant.save()
        row = self.note()
        with self.on():
            self.sweep(row)
        self.assertEqual(self.people(), ["Farida"])
        self.assertIn("Kenji", row.markdown)

    def test_unfinished_reads_are_retried_and_not_recorded_as_checked(self):
        row = self.note()
        self.detect = lambda text: PartialSpans(_detector(text)) if text.startswith("- Lunch") else _detector(text)
        with self.on():
            receipt = self.sweep(row)
            self.assertEqual(receipt["state"], "unconfirmed")
            self.assertNotIn("people_checked", receipt)
            self.detect = _detector
            receipt = self.sweep(row)
        self.assertTrue(receipt["people_checked"])
        self.assertNotIn("Farida", row.markdown)

    def test_time_limit_leaves_the_rest_for_the_next_run(self):
        row = self.note()
        with self.on(), patch.object(note_names, "NOTE_LIMIT_S", -1.0):
            self.assertEqual(self.sweep(row)["state"], "unconfirmed")
        self.assertEqual(row.markdown, NOTE)

    def test_notes_given_up_on_are_reopened_once(self):
        given_up = {"state": "terminal", "terminal_from": "residual", "repair_attempts": 3}
        row = self.note(**given_up)
        self.assertEqual(self.sweep(row)["state"], "terminal")
        self.assertEqual(row.markdown, NOTE)
        with self.on():
            receipt = self.sweep(row)
            self.assertNotIn("Kenji", row.markdown)
            self.assertEqual((receipt["state"], receipt["repair_attempts"]), ("residual", 1))
            self.sweep(row)
            self.assertEqual(self.sweep(row)["state"], "terminal")
            with patch("apps.pii.repair_sweep.author_text") as call:
                self.sweep(row)
            call.assert_not_called()

    def test_a_note_that_does_not_fit_now_waits_for_the_next_run(self):
        row = self.note("Kenji\n" + "long line\n" * 1500)  # 4 parts, read three times: 120 seconds
        with self.on(), override_settings(PII_REPAIR_BUDGET_SECONDS=120):
            self.tenant.refresh_from_db()
            with patch("apps.pii.repair_sweep.author_text") as call:
                repair_tenant(self.tenant, deadline=time.monotonic() + 10, alert=False)
                call.assert_not_called()
            self.assertTrue(self.sweep(row)["people_checked"])

    def test_only_the_sweep_over_notes_hides_people(self):
        with self.on():
            self.assertFalse(note_names.enabled(self.tenant, "fuel.Workout"))
            self.assertFalse(note_names.enabled(self.tenant, "journal.Task"))
            authored = author_text(
                self.tenant, NOTE, seam="t", writer="background", field="markdown", model_label="journal.Document"
            )
        self.assertEqual(authored.text, NOTE)
