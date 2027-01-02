from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from django.test import TestCase, override_settings
from django.utils import timezone

from apps.billing.models import AppStoreSubscription, InfraCostSnapshot, MonthlyBudget
from apps.evals.models import EvalRun
from apps.evals.suites.slo_snapshot import run_slo_snapshot_suite
from apps.evals.test_slo_snapshot import _ChatFixtureMixin, _make_tenant
from apps.platform_logs.models import PlatformIssueLog
from apps.router.models import AppChatMessage
from apps.steward import owner_numbers
from apps.steward.app_status import build_app_status
from apps.steward.models import CollectorStatus, EvidenceEvent, EvidenceSource, RepoPullRequest
from apps.steward.weekly_email import build_weekly_email
from apps.tenants.models import Tenant


def _run(suite, status, started):
    run = EvalRun.objects.create(suite=suite, trigger=EvalRun.Trigger.SCHEDULED, status=status)
    EvalRun.objects.filter(pk=run.pk).update(started_at=started)
    return run


def _cost(tenant, month, *, own, shared, fetched, source="azure"):
    row = InfraCostSnapshot.objects.create(
        tenant=tenant, month=month, container_cost=Decimal(own), platform_share=Decimal(shared), source=source
    )
    InfraCostSnapshot.objects.filter(pk=row.pk).update(fetched_at=fetched)


class OwnerNumbersTests(_ChatFixtureMixin, TestCase):
    def setUp(self):
        self.now = timezone.now()

    def test_self_tests_count_failures_and_crashes_alike(self):
        for days_ago, status in ((3, "pass"), (2, "error"), (1, "fail")):
            _run("journey_chat", status, self.now - timedelta(days=days_ago))
        _run("journey_chat", "fail", self.now - timedelta(days=8))
        _run("journey_wake", "running", self.now)
        tests = {test.suite: test for test in owner_numbers.self_tests(self.now)}
        self.assertEqual((tests["journey_chat"].passed, tests["journey_chat"].runs), (1, 3))
        self.assertIs(tests["journey_chat"].latest_passed, False)
        self.assertIsNone(tests["journey_wake"].latest_passed)

    def test_an_account_that_left_does_not_count_the_shared_bill_twice(self):
        month = datetime(2026, 12, 1, tzinfo=UTC).date()
        latest = datetime(2026, 12, 28, 6, tzinfo=UTC)
        _cost(_make_tenant(), month, own="4", shared="50", fetched=latest)
        _cost(_make_tenant(), month, own="6", shared="50", fetched=latest)
        _cost(_make_tenant(), month, own="3", shared="20", fetched=latest - timedelta(days=19))
        self.assertEqual(owner_numbers.month_cost(month).azure, 113)

    def test_estimated_azure_costs_are_not_shown_as_real(self):
        month = datetime(2026, 12, 1, tzinfo=UTC).date()
        _cost(_make_tenant(), month, own="4", shared="2", fetched=self.now, source="estimate")
        self.assertIsNone(owner_numbers.month_cost(month).azure)

    def test_test_purchases_and_test_accounts_are_not_paying(self):
        for number, environment in enumerate(("Production", "Sandbox")):
            tenant = _make_tenant()
            Tenant.objects.filter(pk=tenant.pk).update(status=Tenant.Status.ACTIVE)
            AppStoreSubscription.objects.create(
                tenant=tenant, original_transaction_id=str(number), environment=environment, entitles=True
            )
        synthetic = _make_tenant(synthetic=True)
        Tenant.objects.filter(pk=synthetic.pk).update(status=Tenant.Status.ACTIVE, stripe_subscription_id="sub_1")
        self.assertEqual(owner_numbers.accounts(), owner_numbers.Accounts(active=2, paying=1))

    def test_what_it_could_not_do_is_grouped_and_leaves_out_test_accounts(self):
        tenant = _make_tenant()
        for tool_name in ("nbhd_datebook_read", "nbhd_calendar_list_events", "call Dr. Tanaka", ""):
            PlatformIssueLog.objects.create(tenant=tenant, tool_name=tool_name, summary="s")
        PlatformIssueLog.objects.create(tenant=_make_tenant(synthetic=True), tool_name="nbhd_datebook_read")
        now = timezone.now()
        self.assertEqual(
            owner_numbers.could_not_do(now - owner_numbers.WEEK, now),
            {"Calendar and reminders": 2, "Something else": 2},
        )


class CodeProjectsTests(TestCase):
    def setUp(self):
        self.now = timezone.now()

    def _pull_request(self, number, *, quiet_days, synced=None, repo="sautai", **fields):
        RepoPullRequest.objects.create(
            repo=repo,
            number=number,
            title="t",
            author="a",
            state=fields.pop("state", "open"),
            opened_at=self.now - timedelta(days=30),
            last_activity_at=self.now - timedelta(days=quiet_days),
            synced_at=synced or self.now,
            **fields,
        )

    def _main_run(self, conclusion, *, workflow="CI / CD", hours_ago=1, repo="sautai"):
        EvidenceEvent.objects.create(
            source=EvidenceSource.CI_RUN,
            subject=f"{repo}-main-ci",
            occurred_at=self.now - timedelta(hours=hours_ago),
            payload={"workflow": workflow, "conclusion": conclusion},
            fingerprint=f"{repo}-{workflow}-{hours_ago}",
            trust="authenticated_api",
            provenance="collector",
        )

    def _project(self, repo="sautai"):
        project = next(p for p in owner_numbers.code_projects(self.now) if p.repo == repo)
        return project.waiting, project.tests_passed

    def test_counts_only_open_pull_requests_people_left_for_a_week(self):
        self._pull_request(1, quiet_days=8)
        self._pull_request(2, quiet_days=6)
        self._pull_request(3, quiet_days=9, state="merged")
        self._pull_request(4, quiet_days=9, is_dependabot=True)
        self.assertEqual(self._project(), (1, None))

    def test_the_latest_test_run_counts_not_a_deploy_or_a_skipped_run(self):
        self._pull_request(1, quiet_days=0)
        self._main_run("success", hours_ago=5)
        self._main_run("failure", hours_ago=4)
        self._main_run("skipped", hours_ago=3)
        self._main_run("success", workflow="Deploy", hours_ago=2)
        self.assertEqual(self._project(), (0, False))

    def test_old_data_is_not_shown_as_current(self):
        self._pull_request(1, quiet_days=90, synced=self.now - timedelta(days=60))
        self._main_run("success")
        self.assertEqual(self._project(), (None, None))
        self.assertRegex(build_weekly_email(self.now).text, r"sautai +no data +– +not measured")
        project = next(p for p in build_app_status(self.now)["projects"] if p["id"] == "sautai")
        self.assertEqual((project["state"], project["waiting_pull_requests"]), ("no_data", None))

    def test_a_project_without_pull_requests_is_fresh_when_the_collector_is(self):
        CollectorStatus.objects.create(collector="github", last_success_at=self.now)
        self.assertEqual(self._project("nbhd-ios"), (0, None))


@override_settings(EVAL_SLO_THRESHOLDS={"reply_latency_p50_ms": 25000})
class WeeklyEmailTests(_ChatFixtureMixin, TestCase):
    def _line(self, email, label):
        return next(line for line in email.text.splitlines() if line.startswith(label))

    def test_a_quiet_week_is_not_measured_rather_than_healthy(self):
        run_slo_snapshot_suite(now=timezone.now())
        email = build_weekly_email(timezone.now())
        self.assertIn("NBHD weekly numbers", email.subject)
        self.assertRegex(self._line(email, "Wake-up time"), r"– .* 0/1 +not measured$")
        self.assertRegex(self._line(email, "Crashed self-tests"), r"1/1 +OK$")
        self.assertRegex(self._line(email, "App chat "), r"– +0/0 +not measured$")

    def test_a_missing_nightly_check_stands_out(self):
        email = build_weekly_email(timezone.now())
        self.assertIn("nightly check has stopped", email.subject)
        self.assertIn("nightly check has stopped", email.html)
        self.assertIn("slo-snapshot", email.text)

    def test_a_self_test_that_failed_this_week_is_marked_even_if_it_passes_now(self):
        now = timezone.now()
        run_slo_snapshot_suite(now=now)
        _run("journey_chat", "fail", now - timedelta(days=2))
        _run("journey_chat", "pass", now - timedelta(days=1))
        email = build_weekly_email(timezone.now())
        self.assertRegex(self._line(email, "App chat "), r"Passed +1/2 +LOOK$")
        self.assertIn("1 to look at", email.subject)

    def test_ai_spending_is_marked_from_80_percent(self):
        now = datetime(2026, 12, 28, 6, tzinfo=UTC)
        budget = MonthlyBudget.objects.create(month=now.date().replace(day=1), spent_dollars=79)
        self.assertRegex(self._line(build_weekly_email(now), "AI "), r"\$79 +\$100 +– +OK$")
        budget.spent_dollars = 80
        budget.save()
        self.assertRegex(self._line(build_weekly_email(now), "AI "), r"\$80 +\$100 +– +LOOK$")

    def test_nothing_personal_reaches_the_email(self):
        tenant = _make_tenant()
        now = timezone.now()
        self._msg(tenant, created=now, replied=now, status=AppChatMessage.Status.READY)
        PlatformIssueLog.objects.create(tenant=tenant, tool_name="call Dr. Tanaka", summary="about the biopsy")
        email = build_weekly_email(timezone.now())
        for private in ("Tanaka", "biopsy", tenant.user.email or tenant.user.username, str(tenant.id)):
            self.assertNotIn(private, email.text + email.html)


class DashboardExtrasTests(TestCase):
    def test_self_tests_cost_and_people_reach_the_dashboard(self):
        now = timezone.now()
        MonthlyBudget.objects.create(month=now.date().replace(day=1), spent_dollars=Decimal("33.504"))
        _run("journey_chat", "fail", now - timedelta(hours=1))
        _run("journey_wake", "pass", now - timedelta(hours=1))
        (nbhd,) = build_app_status(now)["apps"]
        checks = {check["id"]: check for check in nbhd["checks"]}
        self.assertEqual(
            (checks["failing_self_tests"]["state"], checks["failing_self_tests"]["value"]), ("over_limit", 1)
        )
        self.assertEqual((checks["ai_cost"]["value"], checks["ai_cost"]["limit"]), (33.5, 100.0))
        self.assertEqual((checks["azure_cost"]["state"], checks["azure_cost"]["unit"]), ("no_data", "dollars"))
        self.assertEqual(checks["open_accounts"]["value"], 0)
