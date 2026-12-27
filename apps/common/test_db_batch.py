"""fetch_together: same rows as ordinary Django, one round trip, no leaked RLS context."""

from uuid import uuid4

from django.db import DatabaseError, connection, transaction
from django.db.models import Count
from django.test import TestCase, TransactionTestCase, override_settings

from apps.common.db_batch import (
    AsService,
    RowCount,
    as_service,
    fetch_together,
    first_of,
    first_row,
    plan_of,
    planned,
    run_together,
    side_by_side,
)
from apps.friends.models import Friendship, SkyMembership
from apps.insights.models import AssistantInsight, TopicRegistry
from apps.journal.models import Document, Goal, Task
from apps.tenants.middleware import reset_rls_context, set_rls_context
from apps.tenants.models import Tenant, User


def _tenant(name):
    user = User.objects.create_user(username=name, password="pass", display_name=name.title())
    return Tenant.objects.create(user=user, status="active", friends_enabled=True)


def _guc(name):
    with connection.cursor() as cursor:
        cursor.execute("SELECT current_setting(%s, true)", [name])
        return cursor.fetchone()[0] or ""


class FetchTogetherTests(TestCase):
    def setUp(self):
        self.tenant = _tenant("batch")
        self.goal = Goal.objects.create(tenant=self.tenant, title="100% %s; done", pii_receipts={"title": {"n": 1}})
        for i in range(3):
            Task.objects.create(tenant=self.tenant, title=f"Task {i}", parent_goal=self.goal if i else None)
        topic = TopicRegistry.objects.create(pillar="gravity", slug="batch-test", display_name="Batch")
        AssistantInsight.objects.create(tenant=self.tenant, pillar=topic.pillar, topic=topic, statement="s")

    def _shapes(self):
        tasks = Task.objects.filter(tenant=self.tenant)
        return [
            Goal.objects.filter(tenant=self.tenant).extra(where=["%s <> '100%% done;'"], params=["%s; it's"]),
            AssistantInsight.objects.filter(tenant=self.tenant).select_related("topic"),
            tasks.order_by("title").values("id", "title", "created_at", "related_ref")[:2],
            tasks.order_by("-title").values_list("title", flat=True),
            tasks.values_list("parent_goal_id").annotate(n=Count("id")).order_by("n"),
            tasks.order_by("created_at").values_list("status", flat=True).distinct(),
            Goal.objects.filter(id__in=[]),
        ]

    def test_every_queryset_shape_matches_ordinary_evaluation_in_one_trip(self):
        expected = [list(queryset) for queryset in self._shapes()]
        batch = self._shapes()
        with self.assertNumQueries(1):
            fetch_together(*batch)
            actual = [list(queryset) for queryset in batch]
            actual[1][0].topic.display_name  # noqa: B018 — select_related came along
        self.assertEqual(actual, expected)
        self.assertEqual(actual[0][0].pii_receipts, {"title": {"n": 1}})
        self.assertFalse(actual[0][0]._state.adding)

    def test_derived_querysets_still_query_normally(self):
        goals = Goal.objects.filter(tenant=self.tenant)
        fetch_together(goals)
        self.assertEqual(goals.filter(status=Goal.Status.ACHIEVED).count(), 0)
        self.assertEqual(goals.count(), 1)

    def test_loaded_querysets_and_lists_are_skipped(self):
        goals = Goal.objects.filter(tenant=self.tenant)
        list(goals)
        with self.assertNumQueries(0):
            fetch_together(goals, [1, 2], Goal.objects.filter(id__in=[]))

    @override_settings(DB_FETCH_TOGETHER=False)
    def test_switched_off_reads_one_by_one(self):
        expected = [list(queryset) for queryset in self._shapes()]
        batch = self._shapes()
        with self.assertNumQueries(6):
            fetch_together(*batch)
        self.assertEqual([list(queryset) for queryset in batch], expected)

    def test_plans_share_each_step(self):
        def titles(status):
            goals = Goal.objects.filter(tenant=self.tenant)
            yield [goals]
            tasks = Task.objects.filter(parent_goal__in=[goal.id for goal in goals], status=status)
            yield [tasks]
            return len(tasks)

        def one_step():
            tasks = Task.objects.filter(tenant=self.tenant)
            yield [tasks]
            return len(tasks)

        with self.assertNumQueries(2):
            self.assertEqual(run_together(titles("open"), one_step(), titles("done")), [2, 3, 0])

    def test_counts_match_ordinary_counts(self):
        tasks = Task.objects.filter(tenant=self.tenant)
        querysets = [tasks, tasks.filter(parent_goal=self.goal), tasks.filter(id__in=[])]
        counts = [RowCount(queryset) for queryset in querysets]
        with self.assertNumQueries(1):
            fetch_together(*counts)
            self.assertEqual([int(count) for count in counts], [3, 2, 0])
        self.assertEqual(int(RowCount(tasks)), 3)  # also works on its own

    def test_first_row_matches_first(self):
        tasks = Task.objects.filter(tenant=self.tenant)
        for queryset in (tasks.order_by("title"), Tenant.objects.all(), tasks.filter(id__in=[])):
            self.assertEqual(first_of(first_row(queryset)), queryset.first())

    def test_planned_functions_combine_and_still_work_alone(self):
        @planned
        def tasks_under(goal):
            tasks = Task.objects.filter(tenant=self.tenant, parent_goal=goal)
            yield [tasks]
            return len(tasks)

        def both():
            counts = yield from side_by_side(tasks_under.plan(self.goal), tasks_under.plan(None))
            return sum(counts)

        self.assertEqual(tasks_under(self.goal), 2)
        with self.assertNumQueries(1):
            self.assertEqual(run_together(both(), tasks_under.plan(None), plan_of(str, 5)), [3, 1, "5"])


class FetchTogetherContextTests(TransactionTestCase):
    """No outer transaction: this is where the pooler makes stale context dangerous."""

    def setUp(self):
        reset_rls_context(force=True)
        self.addCleanup(lambda: reset_rls_context(force=True))
        self.mine, self.theirs = _tenant("mine"), _tenant("theirs")
        self.edge = Friendship.objects.create(
            requester=self.mine, addressee=self.theirs, status=Friendship.Status.ACCEPTED
        )
        for tenant in (self.mine, self.theirs):
            SkyMembership.objects.create(viewer_tenant=tenant, friendship=self.edge)

    def _as_app_role(self):
        """A FORCE RLS table read as production's role, outside any transaction."""
        role = connection.ops.quote_name("batch_probe_" + uuid4().hex)
        with connection.cursor() as cursor:
            cursor.execute(f"CREATE ROLE {role} INHERIT")
            cursor.execute(f"GRANT app_user TO {role}")
            cursor.execute(f"GRANT USAGE ON SCHEMA public TO {role}")
            cursor.execute(f"GRANT SELECT ON friend_sky_memberships TO {role}")
            cursor.execute(f"SET ROLE {role}")

        def undo():
            with connection.cursor() as cursor:
                cursor.execute("RESET ROLE")
                cursor.execute(f"DROP OWNED BY {role}")
                cursor.execute(f"DROP ROLE {role}")

        self.addCleanup(undo)

    def _check_visibility(self):
        self._as_app_role()
        self.assertEqual(SkyMembership.objects.count(), 0)  # fails closed without context
        # A stale service flag on the connection must not widen the tenant's view.
        set_rls_context(service_role=True)
        self.assertEqual(SkyMembership.objects.count(), 2)
        for tenant in (self.mine, self.theirs):
            rows = SkyMembership.objects.all()
            fetch_together(rows, as_tenant=tenant)
            self.assertEqual([row.viewer_tenant_id for row in rows], [tenant.id])
            self.assertEqual((_guc("app.tenant_id"), _guc("app.service_role")), ("", "true"))

    def test_tenant_context_scopes_rows_and_does_not_outlive_the_trip(self):
        self._check_visibility()

    @override_settings(DB_FETCH_TOGETHER=False)
    def test_same_guarantee_when_switched_off(self):
        self._check_visibility()

    def test_callers_transaction_context_is_put_back(self):
        with transaction.atomic():
            set_rls_context(tenant_id=self.theirs.id, service_role=True)
            fetch_together(Goal.objects.filter(tenant=self.mine), as_tenant=self.mine)
            self.assertEqual((_guc("app.tenant_id"), _guc("app.service_role")), (str(self.theirs.id), "true"))
        self.assertEqual(_guc("app.tenant_id"), "")

    def test_a_failing_read_raises_and_leaves_no_context_behind(self):
        goals = Goal.objects.filter(tenant=self.mine)
        broken = Document.objects.extra(select={"boom": "1/0"}).filter(tenant=self.mine)
        Document.objects.create(tenant=self.mine, kind=Document.Kind.GOAL, slug="g", title="G")
        with self.assertRaises(DatabaseError):
            fetch_together(goals, broken, as_tenant=self.mine)
        self.assertEqual((_guc("app.tenant_id"), _guc("app.service_role")), ("", ""))
        self.assertEqual(list(goals), [])  # the connection and the queryset still work

    def test_only_service_reads_get_the_service_context(self):
        self._check_service_reads()

    @override_settings(DB_FETCH_TOGETHER=False)
    def test_only_service_reads_get_the_service_context_when_switched_off(self):
        self._check_service_reads()

    def _check_service_reads(self):
        self._as_app_role()
        set_rls_context(tenant_id=self.mine.id)
        everyone, service_count = SkyMembership.objects.all(), RowCount(SkyMembership.objects.all())
        own = SkyMembership.objects.order_by("pk")
        fetch_together(AsService(everyone, service_count), own)
        self.assertEqual((len(everyone), int(service_count)), (2, 2))
        self.assertEqual([row.viewer_tenant_id for row in own], [self.mine.id])
        with transaction.atomic():
            fetch_together(AsService(SkyMembership.objects.all()))
            self.assertEqual(_guc("app.service_role"), "")

        def plan():
            rows = SkyMembership.objects.all()
            yield [rows]
            return len(rows)

        self.assertEqual(run_together(as_service(plan()), plan()), [2, 1])

    def test_one_failing_plan_does_not_spoil_the_others(self):
        Document.objects.create(tenant=self.mine, kind=Document.Kind.GOAL, slug="g", title="G")

        def count(queryset):
            yield [queryset]
            return len(queryset)

        def recovers(queryset):
            try:
                yield [queryset]
            except DatabaseError:
                return "handled"

        def broken():
            return Document.objects.extra(select={"boom": "1/0"}).filter(tenant=self.mine)

        def python_error():
            yield []
            raise ValueError("boom")

        documents = Document.objects.filter(tenant=self.mine)
        good, bad, handled, error = run_together(
            count(documents), count(broken()), recovers(broken()), python_error(), return_exceptions=True
        )
        self.assertEqual((good, handled), (1, "handled"))
        self.assertIsInstance(bad, DatabaseError)
        self.assertIsInstance(error, ValueError)
        with self.assertRaises(DatabaseError):
            run_together(count(documents.all()), count(broken()))
