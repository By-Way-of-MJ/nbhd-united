"""The USER.md and Siri summaries ask the database everything in a few round trips."""

from unittest import mock

from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext

from apps.orchestrator import workspace_envelope
from apps.orchestrator.envelope_registry import EnvelopeSection
from apps.router.siri_spoken import compose_spoken_status
from apps.tenants.models import Tenant
from apps.tenants.services import create_tenant


@override_settings(ATTENTION_HOLD_TENANT_IDS="*", PROJECTS_V2_TENANT_IDS="*")
class EnvelopeTripsTest(TestCase):
    def setUp(self):
        tenant = create_tenant(display_name="Trips", telegram_chat_id=920100)
        flags = dict.fromkeys(
            [
                "fuel_enabled",
                "core_enabled",
                "finance_enabled",
                "friends_enabled",
                "neighborhood_enabled",
                "mood_context_enabled",
                "situational_context_enabled",
            ],
            True,
        )
        Tenant.objects.filter(pk=tenant.pk).update(**flags)
        self.tenant = Tenant.objects.select_related("user").get(pk=tenant.pk)

    def _trips(self, render):
        with CaptureQueriesContext(connection) as queries:
            render(self.tenant)
        return len(queries)

    def test_every_section_shares_the_same_trips(self):
        # A section that reads on its own adds a trip here: make it a read plan
        # (see apps/common/db_batch.py) instead of raising the number.
        self.assertLessEqual(self._trips(workspace_envelope.render_managed_region), 3)
        self.assertLessEqual(self._trips(workspace_envelope.render_context_digest), 3)
        self.assertEqual(self._trips(compose_spoken_status), 1)

    def test_a_broken_section_is_left_out_and_logged(self):
        def boom(_tenant):
            raise ValueError("boom")

        def section(key, render):
            return EnvelopeSection(key, f"## {key}", render, lambda t: True, (), 1)

        sections = [section("broken", boom), section("fine", lambda t: "still here")]
        with mock.patch.object(workspace_envelope, "all_sections", return_value=sections):
            for render in (workspace_envelope.render_managed_region, workspace_envelope.render_context_digest):
                with self.assertLogs(workspace_envelope.logger, "ERROR") as logs:
                    text = render(self.tenant)
                self.assertIn("still here", text)
                self.assertNotIn("## broken", text)
                self.assertIn("ValueError: boom", logs.output[0])
