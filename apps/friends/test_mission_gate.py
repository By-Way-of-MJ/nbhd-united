"""Exercise the real decision on the wire and independently of HTTP routing."""

import sys
from datetime import timedelta
from uuid import uuid4

from django.test import SimpleTestCase, TestCase
from django.utils import timezone
from rest_framework.exceptions import NotFound, PermissionDenied

from . import access, models
from . import test_access_chokepoint as architecture
from . import test_mission_access_matrix as matrix
from .mission_actions import MissionAction as A
from .test_pr6 import _edge, _tenant


class PrivateManagerTests(SimpleTestCase):
    def test_private_project_rows_only_in_access(self):
        private = {"PendingProjectAction", "ProjectDraft", "StepPrep"}
        paths = [path for path, _ in architecture._friends_modules()] + architecture.RUNTIME_VIEW_FILES
        for path in paths:
            if path != architecture.ACCESS_MODULE:
                with self.subTest(path=path):
                    self.assertFalse(architecture._manager_accesses(path.read_text()) & private)


class GateInventoryTests(matrix.MissionAccessMatrixTests):
    """Reuse the matrix's authenticated requests, fixtures and outside boundaries."""

    def test_matrix(self):
        self.assertCountEqual([a.value for a in A], [r.name for r in matrix.MATRIX])
        for route in matrix.MATRIX:
            with self.subTest(action=route.name), matrix.isolated():
                role = route.allow[0]
                ids = self.prepare(route, role, "normal")
                calls = []

                gate = access.authorize_mission.__code__

                def observe(frame, event, arg, gate=gate, calls=calls):
                    if event == "call" and frame.f_code is gate:
                        calls.append(frame.f_locals["action"])

                previous = sys.getprofile()
                try:
                    sys.setprofile(observe)
                    response = self.request(route, role, "normal", ids)
                finally:
                    sys.setprofile(previous)
                self.assertEqual(response.status_code // 100, 2, response.content)
                self.assertIn(A(route.name), calls)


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
