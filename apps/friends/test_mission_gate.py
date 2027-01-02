"""Exercise the real decision on the wire and independently of HTTP routing."""

import ast
import re
import sys
from datetime import timedelta
from uuid import uuid4

from django.db import connection
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import URLResolver, get_resolver
from django.utils import timezone
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.views import exception_handler

from . import access, models, project_assistant
from . import test_access_chokepoint as architecture
from . import test_mission_access_matrix as matrix
from .mission_actions import MissionAction as A
from .test_pr6 import _edge, _tenant

# Exact verb/path exceptions under the integrations runtime mount. Every new
# operation must be classified, even when its name has no Mission vocabulary.
OTHER_RUNTIME = {
    "GET": """
        places/search/ goals/ goals/{goal_id}/ current-status/ gmail/messages/ gmail/messages/{message_id}/
        google-calendar/events/ google-calendar/freebusy/ journal-entries/ daily-note/ long-term-memory/
        journal-context/ sessions/recent/ sessions/pending/ lessons/search/ lessons/pending/
        constellation/notes/ journal/search/ reconcile/scan/ document/ documents/ingestions/
        journal/template/ memory-sync/ workspaces/ crons/reminders/ reddit/status/
    """,
    "POST": """
        goals/ goals/{goal_id}/achieve/ goals/{goal_id}/abandon/ journal-entries/ weekly-reviews/
        daily-note/append/ weather/briefing/ sessions/{session_id}/mark-processed/ lessons/ document/append/
        documents/keep/ documents/{ingestion_id}/forget/ journal/template/update/ usage/report/ byo/error/
        platform-issue/report/ attention/hold/ attention/release/ situation/ situation/tz-offer-dismiss/
        workspaces/ workspaces/switch/ helpers/context/ helpers/release/ helpers/admit/ cron-phase2-summary/
        crons/cancel/ crons/pure_reminder/ crons/quote_user_intent/ crons/domain_summary/ reddit/connect/
        reddit/complete/ reddit/disconnect/ reddit/tool/ sautai/generate-plan/ sautai/current-plan/
    """,
    "PATCH": "goals/{goal_id}/ profile/ workspaces/{slug}/",
    "PUT": "long-term-memory/ document/",
    "DELETE": "workspaces/{slug}/",
}


def runtime_operations(resolver, base=""):
    for entry in resolver.url_patterns:
        path = base + str(entry.pattern)
        if isinstance(entry, URLResolver):
            yield from runtime_operations(entry, path)
        elif path.startswith("api/v1/integrations/runtime/"):
            template = re.sub(r"<(?:\w+:)?(\w+)>", r"{\1}", path.removeprefix("api/v1/"))
            view = entry.callback.cls
            for method in view.http_method_names:
                if method not in ("head", "options") and hasattr(view, method):
                    yield method.upper(), template


RAW_ACCESSORS = {
    "_active_memberships",
    "_note_write_metadata",
    "_stop_step_preps",
    "_task_project_refs",
    "assignment_for_task",
    "create_mission",
    "create_note",
    "create_project_draft",
    "create_project_proposal",
    "create_step_prep",
    "delete_step_prep_pages",
    "delete_step_prep_written_page",
    "due_nudge_candidates",
    "eligible_step_preps",
    "expire_project_proposals",
    "get_mission",
    "milestone_completion_rows",
    "mission_memberships",
    "mission_updates_all",
    "mission_updates_for",
    "missions_for",
    "my_active_project_memberships",
    "my_linked_step_tasks",
    "my_project_drafts",
    "my_project_proposals",
    "my_step_preps",
    "newest_shared_notes",
    "notes_for_display",
    "pending_goal_actions",
    "project_assignments",
    "project_dependencies",
    "project_member_by_handle",
    "project_milestones",
    "project_note_photos",
    "project_note_photos_all",
    "project_notes_all",
    "project_notes_visible",
    "project_snapshot",
    "project_steps",
    "publish_step_prep_page",
    "retire_step_preps",
    "set_mission_status",
    "step_preps_with_unseen_notes",
    "still_yours_candidates",
    "stop_ineligible_step_preps",
    "update_mission",
    "update_step_prep",
}

# Paths relative to apps/. Views, runtime tools and other consumers must use
# authorize_mission or a resolver that calls it, even for a read-only lookup.
RAW_CALLERS = {
    "friends/circles.py": "Report the bound note after checking the reporter.",
    "friends/digest.py": "Discover recipients before authorizing each digest claim.",
    "friends/envelope.py": "Schedule refreshes for the roster. Each render checks access.",
    "friends/project_assistant.py": "Build approved context and apply changes to a bound project.",
    "friends/project_blocks.py": "Weigh and apply a block's choices in projects both people are in.",
    "friends/project_notes.py": "Display visible notes and update the authorized note and activity.",
    "friends/project_notifications.py": "Filter bulk recipients and find reminder candidates.",
    "friends/project_prep.py": "Read visible notes and manage private pages for an authorized prep run.",
    "friends/project_services.py": "Apply plan operations and private mirrors under the project grant.",
    "friends/projection.py": "Aggregate the visible activity and roster for a scoped project.",
    "friends/services.py": "Build legacy projections and write activity for authorized projects.",
    "friends/task_links.py": "Deduplicate completion activity after verifying the assignment.",
}


def raw_references(source):
    tree = ast.parse(source)
    aliases = {"access"}
    for node in ast.walk(tree):
        if isinstance(node, ast.alias) and node.name in {"access", "apps.friends.access"} and node.asname:
            aliases.add(node.asname)
        if isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[-1] == "access":
            for name in node.names:
                if name.name in RAW_ACCESSORS or name.name == "*":
                    yield node.lineno, name.name
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr in RAW_ACCESSORS:
            base = node.value
            if (isinstance(base, ast.Name) and base.id in aliases) or (
                isinstance(base, ast.Attribute) and base.attr == "access"
            ):
                yield node.lineno, node.attr


class GateArchitectureTests(SimpleTestCase):
    def test_every_runtime_operation_is_classified(self):
        expected = {(r.method, r.url.split("?")[0]) for r in matrix.MATRIX if r.url.startswith(matrix.R)}
        expected.update((verb, matrix.R + path) for verb, paths in OTHER_RUNTIME.items() for path in paths.split())
        self.assertCountEqual(runtime_operations(get_resolver()), expected)

    def test_raw_accessors_stay_in_internal_modules(self):
        self.assertFalse(RAW_ACCESSORS - set(vars(access)), "Remove stale accessor names.")
        root = architecture.REPO_ROOT / "apps"
        callers = {}
        for path in root.rglob("*.py"):
            rel = path.relative_to(root)
            if path == architecture.ACCESS_MODULE or architecture._is_excluded(rel):
                continue
            source = path.read_text(encoding="utf-8")
            if "access" not in source:
                continue
            if references := list(raw_references(source)):
                callers[rel.as_posix()] = references
        unexpected = {path: sites for path, sites in callers.items() if not RAW_CALLERS.get(path)}
        self.assertFalse(unexpected, f"Raw Mission accessor outside the gate: {unexpected}")
        self.assertEqual(set(RAW_CALLERS), set(callers), "Remove obsolete raw accessor exceptions.")

    def test_private_project_rows_only_in_access(self):
        private = {"PendingProjectAction", "ProjectDraft", "StepPrep"}
        paths = [path for path, _ in architecture._friends_modules()] + architecture.RUNTIME_VIEW_FILES
        for path in paths:
            if path != architecture.ACCESS_MODULE:
                with self.subTest(path=path):
                    self.assertFalse(architecture._manager_accesses(path.read_text()) & private)


# Match tables, not e.g. the friends_enabled column on the authenticated tenant.
MISSION_TABLE = re.compile(
    r'\b(?:FROM|JOIN|UPDATE|INTO|TABLE)\s+(?:"?\w+"?\.)?"?(shared_goal\w*|friends_\w+|pending_goal_actions)\b',
    re.IGNORECASE,
)


class GateInventoryTests(matrix.MissionAccessMatrixTests):
    """Reuse the matrix's authenticated requests, fixtures and outside boundaries."""

    def assert_gate_first(self, route, role, ids):
        # Observe the real gate, including imported aliases. Keep failures outside
        # the request so a view's exception handling cannot swallow a violation.
        expected = A(route.name)
        calls = []
        early_queries = []
        gate = access.authorize_mission.__code__

        def observe(frame, event, arg):
            if event == "call" and frame.f_code is gate:
                calls.append(frame.f_locals["action"])

        def check_order(execute, sql, params, many, context):
            if expected not in calls and (table := MISSION_TABLE.search(sql)):
                early_queries.append(table.group(1))
            return execute(sql, params, many, context)

        previous = sys.getprofile()
        try:
            sys.setprofile(observe)
            with connection.execute_wrapper(check_order):
                response = self.request(route, role, "normal", ids)
        finally:
            sys.setprofile(previous)
        self.assertEqual(response.status_code // 100, 2, response.content)
        self.assertIn(expected, calls)
        self.assertEqual(early_queries, [], f"{expected} queried Mission tables before its gate")

    def test_matrix(self):
        self.assertCountEqual([a.value for a in A], [r.name for r in matrix.MATRIX])
        for route in matrix.MATRIX:
            with self.subTest(action=route.name), matrix.isolated():
                role = route.allow[0]
                self.assert_gate_first(route, role, self.prepare(route, role, "normal"))


class MissionGateTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner, cls.member, cls.outsider = [_tenant("gate_" + n) for n in ("owner", "member", "outsider")]
        cls.goal, cls.other = [
            models.SharedGoal.objects.create(title=name, created_by=cls.owner) for name in ("A", "B")
        ]
        cls.ids = []
        for goal in (cls.goal, cls.other):
            owner = matrix.member(goal, cls.owner, role="owner")
            member = matrix.member(goal, cls.member)
            cls.ids.append(matrix.children(goal, owner, member, member))

    def decide(self, actor, action, **scope):
        return access.authorize_mission(actor, action, {"mission_id": self.goal.pk, **scope})

    def test_role_table(self):
        for action in (A.PLAN, A.RENAME, A.FINISH, A.DELETE):
            with self.subTest(action=action):
                self.assertEqual(self.decide(self.owner, action).goal, self.goal)
                with self.assertRaises(NotFound):
                    self.decide(self.outsider, action)
                if action == A.PLAN:
                    self.assertEqual(self.decide(self.member, action).member.tenant_id, self.member.pk)
                else:
                    with self.assertRaises(PermissionDenied):
                        self.decide(self.member, action)

    def test_other_accessible_project_does_not_supply_children(self):
        local, foreign = self.ids
        for action, key, other in (
            (A.EDIT_STEP, "step_id", {}),
            (A.CREATE_STEP, "milestone_id", {}),
            (A.UNLINK, "dependency_id", {}),
            (A.DEPENDENCY, "blocker_id", {"blocked_id": local["blocked_id"]}),
            (A.DEPENDENCY, "blocked_id", {"blocker_id": local["blocker_id"]}),
            (A.EDIT_NOTE, "note_id", {}),
            (A.PHOTO, "photo_id", {}),
            (A.REMOVE, "membership_id", {}),
        ):
            with self.subTest(action=action, key=key):
                for value in (foreign[key], uuid4()):
                    with self.assertRaises(NotFound) as denial:
                        self.decide(self.owner, action, **other, **{key: value})
                    self.assertEqual(str(denial.exception.detail), "No such project item.")

    def test_nonowner_cannot_probe_membership_ids(self):
        left = matrix.member(self.goal, self.outsider, status="left")
        invited = matrix.member(self.goal, _tenant("gate_invited"), status="invited")
        active = self.ids[0]["membership_id"]
        for action, valid, message in (
            (A.REMOVE, active, "Only a project owner can manage people."),
            (A.CANCEL, invited.pk, "Only a project owner can manage people."),
            (A.PROMOTE, active, "Only a project owner can change who looks after it."),
        ):
            for target in (valid, uuid4(), left.pk):
                with self.subTest(action=action, target=target):
                    with self.assertRaises(PermissionDenied) as denial:
                        self.decide(self.member, action, membership_id=target, role="owner")
                    response = exception_handler(denial.exception, {})
                    self.assertEqual((response.status_code, response.data), (403, {"detail": message}))

    def test_malformed_body_ids_are_validation_errors(self):
        local = self.ids[0]
        member = models.SharedGoalMembership.objects.get(pk=local["membership_id"])
        matrix.assignment(member, local, status="asked")
        for action, key, rest in (
            (A.CREATE_STEP, "milestone_id", {}),
            (A.EDIT_STEP, "milestone_id", {"step_id": local["step_id"]}),
            (A.DEPENDENCY, "blocker_id", {"blocked_id": local["blocked_id"]}),
            (A.DEPENDENCY, "blocked_id", {"blocker_id": local["blocker_id"]}),
            (A.PROMOTE, "membership_id", {"role": "owner"}),
            (A.SUGGEST, "membership_id", {"step_id": local["step_id"]}),
        ):
            actor = self.member if action == A.SUGGEST else self.owner
            with self.subTest(action=action, key=key):
                with self.assertRaises(ValidationError) as denial:
                    self.decide(actor, action, **rest, **{key: "bad-id"})
                self.assertEqual(denial.exception.status_code, 400)
                self.assertEqual(denial.exception.detail, ["A valid ID is required."])

    def test_missing_prep_and_missing_step_are_indistinguishable(self):
        for action in (A.STOP, A.CHOOSE):
            for step in (self.ids[0]["step_id"], self.ids[1]["step_id"], uuid4()):
                with self.subTest(action=action, step=step):
                    with self.assertRaises(NotFound) as denial:
                        self.decide(self.member, action, step_id=step)
                    response = exception_handler(denial.exception, {})
                    self.assertEqual((response.status_code, response.data), (404, {"detail": "No such preparation."}))

    @override_settings(PROJECTS_V2_TENANT_IDS="")
    def test_assistant_project_lookup_requires_rollout(self):
        with self.assertRaisesMessage(PermissionDenied, "Shared projects aren't enabled for this account yet."):
            project_assistant._project_for(self.owner, self.goal.pk)

    def test_matching_user_required_even_under_lock(self):
        self.decide(self.owner, A.RENAME, preflight=True)
        access.mission_memberships().filter(shared_goal=self.goal, tenant=self.owner).update(user=self.member.user)
        with self.assertRaises(NotFound):
            self.decide(self.owner, A.RENAME)
        self.assertFalse(access.authorize_mission(self.owner, A.MISSIONS, {}).filter(pk=self.goal.pk).exists())

    def test_assignment_and_prep_belong_to_this_holding(self):
        local, foreign = self.ids
        for ids in self.ids:
            member = models.SharedGoalMembership.objects.get(pk=ids["membership_id"])
            ids["assignment_id"] = matrix.assignment(member, ids).pk
            ids.update(matrix.prep(member, ids))
        for action, key in ((A.KEEP, "assignment_id"), (A.STOP, "prep_id")):
            with self.subTest(action=action):
                self.decide(self.member, action, step_id=local["step_id"], **{key: local[key]})
                with self.assertRaises(NotFound):
                    self.decide(self.member, action, step_id=local["step_id"], **{key: foreign[key]})
                with self.assertRaises(NotFound):
                    self.decide(self.owner, action, step_id=local["step_id"], **{key: local[key]})
        with self.assertRaises(PermissionDenied):
            self.decide(self.owner, A.START, step_id=local["step_id"])

    def test_private_author_and_proposal_parent(self):
        expires = timezone.now() + timedelta(days=1)
        draft = models.ProjectDraft.objects.create(tenant=self.owner, payload={}, expires_at=expires)
        proposal = models.PendingProjectAction.objects.create(
            tenant=self.owner, shared_goal=self.goal, payload={}, expires_at=expires
        )
        self.assertEqual(access.authorize_mission(self.owner, A.DRAFT, {"draft_id": draft.pk}), draft)
        self.assertEqual(self.decide(self.owner, A.REJECT, proposal_id=proposal.pk).target, proposal)
        with self.assertRaises(NotFound):
            access.authorize_mission(self.member, A.DRAFT, {"draft_id": draft.pk})
        with self.assertRaises(NotFound):
            self.decide(self.member, A.REJECT, proposal_id=proposal.pk)
        with self.assertRaises(NotFound):
            self.decide(self.owner, A.REJECT, mission_id=self.other.id, proposal_id=proposal.pk)

    def test_blocked_photo_is_indistinguishable_from_a_missing_photo(self):
        photo = self.ids[0]["photo_id"]
        self.assertEqual(self.decide(self.member, A.PHOTO, photo_id=photo).target.pk, photo)
        edge = _edge(self.owner, self.member)
        edge.status, edge.blocked_by = "blocked", self.owner
        edge.save()
        for pk in (photo, uuid4()):
            with self.assertRaises(NotFound) as denial:
                self.decide(self.member, A.PHOTO, photo_id=pk)
            self.assertEqual(str(denial.exception.detail), "No such project item.")

    def test_unknown_action_is_rejected(self):
        with self.assertRaises(ValueError):
            self.decide(self.owner, "unknown")
