"""The chat POST carries the device's region and language into the turn payload.

Crisis help picks its helplines from the queued turn's ``payload["region"]`` /
``payload["language"]`` (``apps.router.crisis_resources.crisis_block_for``).
These tests cover the ingress seam: valid values are normalized and stored,
absent values keep the old payload shape, and hostile/garbage values are
dropped silently without failing the POST.
"""

from __future__ import annotations

from unittest.mock import patch

from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from apps.router.crisis_resources import GLOBAL, crisis_block, crisis_block_for
from apps.router.test_ios_chat import _make_tenant, _make_user, _snapshot_pending_on_post

URL = "/api/v1/chat/messages/"


@override_settings(NBHD_INTERNAL_API_KEY="test-key")
class ChatRegionLanguageIngressTest(TestCase):
    def setUp(self):
        self.user = _make_user()
        self.tenant = _make_tenant(self.user)
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)

    def _post(self, data: dict, *, text: str = "ok"):
        """POST and return ``(response, PendingMessage)``.

        Delete-on-drain hard-deletes the queue row before the view returns, so
        the row is snapshotted at the gateway POST — the only moment the
        payload is really on the wire (same helper as the other ingress tests).
        """
        side_effect, captured = _snapshot_pending_on_post(self.tenant, text)
        with patch("apps.router.pending_queue.httpx.post", side_effect=side_effect):
            response = self.client.post(URL, data, format="json")
        return response, captured.get("pmsg")

    def test_region_and_language_are_stored(self):
        response, pmsg = self._post(
            {
                "text": "hello",
                "client_msg_id": "region-language-valid",
                "region": "jp",
                "language": "ja-JP",
            }
        )

        self.assertEqual(response.status_code, 201, response.content)
        self.assertIsNotNone(pmsg)
        self.assertEqual(pmsg.payload["region"], "JP")
        self.assertEqual(pmsg.payload["language"], "ja-JP")

    def test_absent_region_and_language_add_no_keys(self):
        # Old app builds send neither; their payload shape must not change.
        response, pmsg = self._post({"text": "hello", "client_msg_id": "region-language-absent"})

        self.assertEqual(response.status_code, 201, response.content)
        self.assertNotIn("region", pmsg.payload)
        self.assertNotIn("language", pmsg.payload)

    def test_invalid_values_are_dropped_without_failing_the_post(self):
        response, pmsg = self._post(
            {
                "text": "hello",
                "client_msg_id": "region-language-invalid",
                "region": "JPN",
                "language": "<script>",
            }
        )

        self.assertEqual(response.status_code, 201, response.content)
        self.assertNotIn("region", pmsg.payload)
        self.assertNotIn("language", pmsg.payload)

    def test_non_string_and_overlong_values_are_dropped(self):
        response, pmsg = self._post(
            {
                "text": "hello",
                "client_msg_id": "region-language-garbage",
                "region": 12,
                "language": "x" * 40,
            }
        )

        self.assertEqual(response.status_code, 201, response.content)
        self.assertNotIn("region", pmsg.payload)
        self.assertNotIn("language", pmsg.payload)

    def test_crisis_block_reads_the_region_from_the_queued_payload(self):
        # Device timezone says JP while the posted region says US. The conflict
        # makes resolve_region return (JP, add_global=True) — a shape that can
        # only happen when payload["region"] was stored and read back.
        self.user.timezone = "Asia/Tokyo"
        self.user.save(update_fields=["timezone"])
        self.tenant.user = self.user

        response, pmsg = self._post(
            {
                "text": "hello",
                "client_msg_id": "region-language-crisis",
                "region": "US",
            }
        )

        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(pmsg.payload["region"], "US")

        pmsg.payload["safety_crisis"] = True
        block = crisis_block_for(self.tenant, [pmsg])

        self.assertEqual(block, crisis_block(country="JP", add_global=True, language="en"))
        self.assertIn(GLOBAL["en"][0], block)
