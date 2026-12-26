"""Features the iOS app shows to everyone must be on for every account.

App Review Guideline 2.5.19 forbids hidden features. Calendar sync, the
assistant's sharing suggestions, meal plans and walk cards were once on for one
or two hand-picked accounts only.
"""

from importlib import import_module

from django.apps import apps
from django.test import TestCase

from apps.orchestrator.config_generator import generate_openclaw_config
from apps.orchestrator.personas import render_workspace_files
from apps.tenants.models import Tenant
from apps.tenants.services import create_tenant

SHARING_FLAGS = ("datebook_enabled", "friends_enabled", "friends_agent_propose_enabled")
GUIDE_FLAGS = ("sautai_enabled", "tour_guide_enabled")
BACKFILLS = (
    ("0200_backfill_calendar_and_sharing_for_everyone", SHARING_FLAGS),
    ("0202_backfill_meals_and_walks_for_everyone", GUIDE_FLAGS),
)
FRIENDS_PATH = "/opt/nbhd/plugins/nbhd-friends-tools"


class OpenToEveryoneTest(TestCase):
    def setUp(self):
        self.tenant = create_tenant(display_name="Open", telegram_chat_id=960001)

    def _paths(self):
        return generate_openclaw_config(self.tenant).get("plugins", {}).get("load", {}).get("paths", [])

    def _agents_md(self):
        return render_workspace_files("neighbor", tenant=self.tenant)["NBHD_AGENTS_MD"]

    def test_new_accounts_have_every_feature_the_app_shows(self):
        for flag in SHARING_FLAGS + GUIDE_FLAGS:
            self.assertTrue(getattr(self.tenant, flag), flag)
        self.assertEqual(self.tenant.tour_guide_mode, Tenant.TourGuideMode.CARDS)

    def test_backfills_cover_existing_accounts_and_refresh_only_the_changed(self):
        off = create_tenant(display_name="Was off", telegram_chat_id=960002)
        suspended = create_tenant(display_name="Suspended", telegram_chat_id=960003)
        deleted = create_tenant(display_name="Deleted", telegram_chat_id=960004)
        already_on = self.tenant.pending_config_version

        for migration, flags in BACKFILLS:
            with self.subTest(migration=migration):
                dark = dict.fromkeys(flags, False)
                Tenant.objects.filter(id=off.id).update(**dark, pending_config_version=4)
                Tenant.objects.filter(id=suspended.id).update(**dark, status=Tenant.Status.SUSPENDED)
                Tenant.objects.filter(id=deleted.id).update(**dark, status=Tenant.Status.DELETED)

                import_module(f"apps.tenants.migrations.{migration}").open_for_everyone(apps, None)

                for tenant in (off, suspended, deleted, self.tenant):
                    tenant.refresh_from_db()
                for flag in flags:
                    self.assertTrue(getattr(off, flag), flag)
                    self.assertTrue(getattr(suspended, flag), flag)
                    self.assertFalse(getattr(deleted, flag), flag)
                self.assertEqual(off.pending_config_version, 5)
                self.assertEqual(self.tenant.pending_config_version, already_on)

    def test_backfill_moves_link_only_accounts_to_walk_cards(self):
        Tenant.objects.filter(id=self.tenant.id).update(tour_guide_mode="links")

        import_module("apps.tenants.migrations.0202_backfill_meals_and_walks_for_everyone").open_for_everyone(
            apps, None
        )

        self.tenant.refresh_from_db()
        self.assertEqual(self.tenant.tour_guide_mode, "cards")

    def test_neighborhood_plugin_waits_for_the_image_to_report_it(self):
        """Older images lack the plugin dir and would never start with it configured."""
        self.assertNotIn(FRIENDS_PATH, self._paths())
        self.assertNotIn("nbhd_propose_lesson_share", self._agents_md())

        self.tenant.image_plugin_ids = ["nbhd-friends-tools"]
        self.assertIn(FRIENDS_PATH, self._paths())
        self.assertIn("nbhd_propose_lesson_share", self._agents_md())
