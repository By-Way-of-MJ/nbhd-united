"""HTTP contract for the Mission gate. Run with manage.py test apps.friends.test_mission_access_matrix.

An actor's role is relative to ONE canary project. A successful private/list
request need not confer access to that project. Each cell runs in a savepoint,
including successful writes, so earlier cells cannot grant access to later ones.
"""

import json
import re
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import uuid4

from django.core import signing
from django.db import transaction
from django.test import SimpleTestCase, TestCase, override_settings
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from apps.dashboard import urls as dashboard_urls
from apps.integrations import urls as runtime_urls
from apps.journal import urls as journal_urls
from apps.journal.models import Document, Goal, Task
from apps.lessons.models import Lesson
from apps.router import chat_urls
from apps.router.models import AppChatMessage, ChatThread, DeliveryAttempt, PendingMessage, ProactiveOutbound
from apps.router.surfaces.demo import build_demo_surface
from apps.router.test_chat_shape import response_data
from apps.tenants.test_utils import seed_internal_key

from . import models as db
from . import project_services, urls
from .test_pr6 import _edge, _profile, _tenant

NOW = datetime(2026, 12, 17, 12, tzinfo=UTC)
TITLE = "Canary Orchard"
NOTE = "Canary notebook"
PHOTO = b"private orchard bytes"
PRIVATE = "Private canary draft"
SECRET = "Foreign task canary"
OWNERS = ("owner", "co-owner")
ACTIVE = (*OWNERS, "member")
PREVIEW = (*ACTIVE, "invited")
EXITED = ("left", "removed")
ROLES = (*PREVIEW, "stranger", "blocked", *EXITED)
WRONG_TENANT = "wrong tenant"

F = "friends/"
M = F + "missions/{mission_id}/"
S = M + "steps/{step_id}/"
D = F + "project-drafts/{draft_id}/"
P = F + "project-proposals/{proposal_id}/"
A = F + "mission-actions/{action_id}/"
R = "integrations/runtime/{tenant_id}/"
T = "journal/tasks/"
RT = R + "tasks/"
C = "chat/"
VERSION = {"version": 0}
DRAFT = {"title": PRIVATE, "steps": [{"key": "a", "title": "Collect seeds"}]}
PROPOSE = {"summary": "Finish digging", "changes": [{"kind": "mark_done", "step_id": "{step_id}"}]}
NESTED_PROPOSAL = {
    "summary": "Finish digging and plant",
    "changes": [
        {"kind": "mark_done", "step_id": "{step_id}"},
        {"kind": "add_step", "title": "Tend", "milestone_id": "{milestone_id}", "waits_on": ["{wait_id}"]},
        {"kind": "add_dependency", "blocker_id": "{blocker_id}", "blocked_id": "{blocked_id}"},
        {"kind": "remove_dependency", "dependency_id": "{dependency_id}"},
    ],
}
RUN = {"id": "{prep_id}", "run_token": "{token}"}
PANEL = {"kind": "project", "params": {}}
CHILDREN = (
    "step_id",
    "milestone_id",
    "dependency_id",
    "note_id",
    "photo_id",
    "membership_id",
    "blocker_id",
    "blocked_id",
    "wait_id",
)


@dataclass(frozen=True)
class Route:
    name: str
    method: str
    url: str
    allow: tuple
    body: dict = field(default_factory=dict)
    # For mixed surfaces: who must see the canary, even though everyone gets 2xx?
    visible: tuple | None = None
    marker: str = "mission_id"
    nested_body: dict | None = None

    @property
    def children(self):
        template = self.url + json.dumps(self.nested_body or self.body)
        return tuple(key for key in CHILDREN if "{" + key + "}" in template and "{mission_id}" in self.url)


# Runtime row names are the actual wire tool names. Braced values come from
# real rows, including independently replaceable IDs inside lists and objects.
MATRIX = (
    Route("root", "GET", F, ROLES, visible=()),
    Route("home", "GET", F + "home/", ROLES, visible=ACTIVE),
    Route("profile-photo", "GET", F + "photos/{profile_id}/", ACTIVE),
    Route(
        "report",
        "POST",
        F + "report/",
        ACTIVE,
        {"target_kind": "project_note", "target_id": "{note_id}", "reason": "spam"},
    ),
    Route("missions", "GET", F + "missions/", ROLES, visible=ACTIVE),
    Route("invitations", "GET", F + "missions/?include_invited=true", ROLES, visible=PREVIEW),
    Route("create", "POST", F + "missions/", ROLES, {"title": "New garden", "member_friendship_ids": ["{edge}"]}),
    Route("detail", "GET", M, PREVIEW, visible=PREVIEW),
    Route("rename", "PATCH", M, OWNERS, {**VERSION, "title": "Renamed"}),
    Route("join", "POST", M + "join/", PREVIEW),
    Route("decline", "POST", M + "decline/", ("invited",)),
    Route("leave", "POST", M + "leave/", ACTIVE),
    Route("update", "POST", M + "updates/", ACTIVE, {"text": "Planted"}),
    Route("legacy-task", "POST", M + "tasks/", ACTIVE, {"title": "Plant peas"}),
    Route("actions", "GET", F + "mission-actions/", ROLES, visible=ACTIVE, marker="action_id"),
    Route("approve-task", "POST", A + "approve/", ACTIVE),
    Route("reject-task", "POST", A + "reject/", ACTIVE),
    Route("plan", "GET", M + "plan/", ACTIVE, visible=ACTIVE, marker="step_id"),
    Route("settings", "PATCH", M + "membership/", ACTIVE, {"muted": True}),
    Route("link", "PATCH", M + "membership/", ACTIVE, {"linked_goal_id": "{goal_id}"}),
    Route("invite", "POST", M + "members/", OWNERS, {"member_friendship_ids": ["{edge}"]}),
    Route("remove", "POST", M + "members/{membership_id}/remove/", OWNERS, VERSION),
    Route("cancel", "POST", M + "members/{membership_id}/cancel-invite/", OWNERS, VERSION),
    Route("finish", "POST", M + "finish/", OWNERS, VERSION),
    Route("ask-finish", "POST", M + "ask-finish/", ("member",)),
    Route("reopen-project", "POST", M + "reopen/", OWNERS, VERSION),
    Route("delete", "POST", M + "delete/", OWNERS),
    Route("chat-open", "POST", M + "chat/", ACTIVE),
    Route("chat", "GET", F + "threads/{thread_id}/messages/", ACTIVE, visible=ACTIVE, marker="chat_message_id"),
    Route(
        "chat-send",
        "POST",
        F + "threads/{thread_id}/messages/",
        ACTIVE,
        {"client_msg_id": "matrix-chat", "text": "Hello"},
    ),
    Route("chat-delete", "DELETE", F + "threads/{thread_id}/messages/{public_id}/", ACTIVE),
    Route("promote", "POST", M + "owners/", OWNERS, {"membership_id": "{membership_id}", "role": "owner"}),
    Route("release", "POST", M + "step-back/", ACTIVE, {"steps": [{"step_id": "{step_id}"}]}),
    Route("linked", "GET", F + "projects/linked/", ROLES, visible=ACTIVE),
    Route("create-step", "POST", M + "steps/", OWNERS, {"title": "Dig", "milestone_id": "{milestone_id}"}),
    Route("edit-step", "PATCH", S, OWNERS, {**VERSION, "title": "Sow", "milestone_id": "{milestone_id}"}),
    Route("delete-step", "DELETE", S, OWNERS),
    Route("ask", "POST", S + "ask/", OWNERS, {"membership_ids": ["{membership_id}"]}),
    Route("respond", "POST", S + "respond/", ACTIVE, {"answer": "yes"}),
    Route("suggest", "POST", S + "respond/", ACTIVE, {"answer": "other", "suggest_membership_id": "{membership_id}"}),
    Route("complete", "POST", S + "complete/", ACTIVE),
    Route("reopen-step", "POST", S + "reopen/", ACTIVE),
    Route("second-look", "POST", S + "second-look/", ACTIVE, {"on": True}),
    Route("confirm", "POST", S + "confirm/", ACTIVE),
    Route("question", "POST", S + "question/", ACTIVE),
    Route("keep", "POST", S + "keep/", ACTIVE),
    Route("create-milestone", "POST", M + "milestones/", OWNERS, {"title": "Spring"}),
    Route("edit-milestone", "PATCH", M + "milestones/{milestone_id}/", OWNERS, {"title": "Summer"}),
    Route("delete-milestone", "DELETE", M + "milestones/{milestone_id}/", OWNERS),
    Route(
        "dependency", "POST", M + "dependencies/", OWNERS, {"blocker_id": "{blocker_id}", "blocked_id": "{blocked_id}"}
    ),
    Route("unlink", "DELETE", M + "dependencies/{dependency_id}/", OWNERS),
    Route("notes", "GET", S + "notes/", ACTIVE, visible=ACTIVE, marker="note_id"),
    Route("add-note", "POST", S + "notes/", ACTIVE, {"text": "Fresh soil"}),
    Route("edit-note", "PATCH", M + "notes/{note_id}/", ("owner",), {"text": "More soil"}),
    Route("delete-note", "DELETE", M + "notes/{note_id}/", ("owner",)),
    Route("photo", "GET", M + "notes/photos/{photo_id}/", ACTIVE),
    Route("preps", "GET", F + "step-preps/", ROLES, visible=ACTIVE, marker="prep_id"),
    Route("start", "POST", S + "prep/", ACTIVE),
    Route("stop", "POST", S + "prep/stop/", ACTIVE),
    Route("choose", "POST", S + "prep/choose/", ACTIVE, {"choice": "Blue"}),
    Route("drafts", "GET", F + "project-drafts/", ROLES, visible=ROLES, marker="draft_id"),
    Route("draft", "GET", D, ROLES, visible=ROLES, marker="draft_id"),
    Route("edit-draft", "PATCH", D, ROLES, {"payload": DRAFT}),
    Route("delete-draft", "DELETE", D, ROLES),
    Route("publish", "POST", D + "publish/", ROLES),
    Route("proposals", "GET", F + "project-proposals/", ROLES, visible=ACTIVE, marker="proposal_id"),
    Route(
        "filtered", "GET", F + "project-proposals/?mission_id={mission_id}", ROLES, visible=ACTIVE, marker="proposal_id"
    ),
    Route("approve", "POST", P + "approve/", ACTIVE),
    Route("reject", "POST", P + "reject/", ACTIVE),
    Route("nbhd_neighborhood_context", "GET", R + "neighborhood/context/", ROLES, visible=()),
    Route(
        "nbhd_propose_lesson_share",
        "POST",
        R + "lessons/{lesson_id}/propose-share/",
        ROLES,
        {"target_friendship_id": "{edge}"},
    ),
    Route("nbhd_mission_context", "GET", R + "missions/", ROLES, visible=ACTIVE),
    Route("nbhd_propose_mission_task", "POST", R + "missions/{mission_id}/propose-task/", ACTIVE, {"title": "Water"}),
    Route("nbhd_project_context", "GET", R + "projects/", ROLES, visible=ACTIVE),
    Route("nbhd_project_draft", "POST", R + "project-drafts/", ROLES, DRAFT),
    Route(
        "nbhd_project_propose_change",
        "POST",
        R + "projects/{mission_id}/propose/",
        ACTIVE,
        PROPOSE,
        nested_body=NESTED_PROPOSAL,
    ),
    Route("nbhd_step_prep_next", "POST", R + "step-prep/next/", ROLES, visible=ACTIVE, marker="prep_id"),
    Route("nbhd_step_prep_update_next", "POST", R + "step-prep/update-next/", ROLES, visible=ACTIVE, marker="prep_id"),
    Route("nbhd_step_prep_save", "POST", R + "step-prep/save/", ACTIVE, {**RUN, "body": "A private page"}),
    Route("nbhd_step_prep_report", "POST", R + "step-prep/report/", ACTIVE, {**RUN, "status": "stuck"}),
    Route("nbhd_send_to_user", "POST", R + "send-to-user/", ROLES, {"message": "", "panels": [PANEL]}),
    Route(
        "shape",
        "POST",
        C + "shape/",
        ROLES,
        {
            "client_msg_id": "{client_msg_id}",
            "text": "Show my project",
            "open_panel": {"kind": "project", "label": "Garden"},
        },
        visible=(),
    ),
    Route("send", "POST", C + "messages/", ROLES, {"text": "Show my project", "thread_id": "{thread_id}"}, visible=()),
    Route("feed", "GET", C + "messages/", ROLES, visible=ACTIVE),
    Route(
        "replay", "POST", C + "messages/", ROLES, {"client_msg_id": "{client_msg_id}", "text": "Garden"}, visible=ACTIVE
    ),
    Route("poll", "GET", C + "messages/{client_msg_id}/", ROLES, visible=ACTIVE),
    Route("thread", "GET", C + "threads/{thread_id}/messages/", ROLES, visible=ACTIVE),
    Route("horizons", "GET", "dashboard/horizons/", ROLES, visible=()),
    Route("tasks", "GET", T, ROLES, visible=ACTIVE),
    Route("new-task", "POST", T, ROLES, {"title": "Local errand"}),
    Route("task", "GET", T + "{task_id}/", ROLES, visible=ACTIVE),
    Route("edit-task", "PATCH", T + "{task_id}/", ROLES, {"title": "Changed"}, visible=ACTIVE),
    Route("delete-task", "DELETE", T + "{task_id}/", ROLES),
    Route("complete-task", "POST", T + "{task_id}/complete/", ROLES, visible=ACTIVE),
    Route("reopen-task", "POST", T + "{task_id}/reopen/", ROLES, visible=ACTIVE),
    Route("nbhd_task_list", "GET", RT, ROLES, visible=ACTIVE, marker="step_id"),
    Route("nbhd_task_create", "POST", RT, ROLES, {"title": "Local errand"}),
    Route("nbhd_task_get", "GET", RT + "{task_id}/", ROLES, visible=ACTIVE, marker="step_id"),
    Route(
        "nbhd_task_update",
        "PATCH",
        RT + "{task_id}/",
        ROLES,
        {"description": "More seeds"},
        visible=ACTIVE,
        marker="step_id",
    ),
    Route("nbhd_task_delete", "DELETE", RT + "{task_id}/", ROLES, {"confirm": True, "expected_subtask_count": 0}),
    *(
        Route("nbhd_task_" + verb, "POST", RT + "{task_id}/" + verb + "/", ROLES, visible=ACTIVE, marker="step_id")
        for verb in ("complete", "skip", "defer")
    ),
)
ROUTES = {r.name: r for r in MATRIX}

# Reviewed Friends patterns with no Mission contribution. Exact paths AND verbs
# so a new URL (even an alias or an unrecognizable name) cannot pass silently.
NON_MISSION = {
    "GET": """network/ blocked/ profile/ shares/preview/ shares/pending/ absorbed/ threads/
        circles/ circles/{circle_id}/ wormholes/ sky/
        {friendship_id}/galaxy/ invites/{token}/""",
    "POST": """consent/ profile/photo/ waves/ waves/{friendship_id}/accept/ waves/{friendship_id}/decline/
        waves/{friendship_id}/block/ shares/{pending_share_id}/approve/ shares/{pending_share_id}/reject/
        shares/{shared_lesson_id}/adopt/ absorbed/purge-group/ absorbed/{absorbed_item_id}/purge/
        threads/ threads/{thread_id}/read/ circles/ circles/join/
        circles/{circle_id}/members/ circles/{circle_id}/leave/ circles/{circle_id}/remove/
        circles/{circle_id}/invite-code/ {friendship_id}/visited/ {friendship_id}/sky/
        {friendship_id}/unblock/ invites/ invites/{token}/claim/""",
    "PATCH": "profile/ threads/{thread_id}/membership/",
    "DELETE": "profile/photo/ {friendship_id}/sky/ {friendship_id}/",
}


@dataclass(frozen=True)
class Gap:
    slice: str
    routes: tuple
    roles: tuple
    variant: str = "normal"


# These cells retain the intended assertion. Remove the corresponding entry
# when its fix lands. No test outcome is inferred from the response.
KNOWN_GAPS = [
    Gap("3", ("create-step", "ask", "create-milestone", "dependency"), ("member",)),
    Gap("3", ("edit-step", "delete-step"), ("member",), "holder"),
    Gap("3", ("edit-step", "delete-step", "edit-milestone", "delete-milestone", "unlink"), ("member",), "creator"),
    Gap("3", ("approve",), ("member",), "ask-proposal"),
]
EXCLUDED = {(name, role, gap.variant) for gap in KNOWN_GAPS for name in gap.routes for role in gap.roles}


def cases(route):
    """Yield role, fixture variant, intended HTTP success."""
    for role in ROLES:
        yield role, "normal", role in route.allow
    if route.url.startswith(R):
        yield WRONG_TENANT, "wrong-url", False
        yield WRONG_TENANT, "wrong-key", False
    for role in ACTIVE:
        if route.nested_body:
            yield role, "nested", True
        for key in route.children:
            yield role, "wrong-" + key, False
    if any(
        "{" + key + "}" in route.url
        for key in ("draft_id", "proposal_id", "action_id", "task_id", "thread_id", "client_msg_id")
    ) or route.name in ("send", "link", "nbhd_step_prep_save", "nbhd_step_prep_report"):
        for role in ROLES:
            yield role, "foreign", False
    if route.name in ("complete", "reopen-step", "respond", "keep", "start", "stop", "choose"):
        for role in ACTIVE:
            yield role, "nonholder", False
    if route.name in ("edit-step", "delete-step"):
        yield "member", "holder", False
    if route.name in ("stop", "choose"):
        for role in ACTIVE:
            yield role, "released", False
    if route.name in ("new-task", "edit-task", "nbhd_task_create", "nbhd_task_update"):
        for role in ROLES:
            yield role, "forge-link", False
    if route.name == "join":
        for role in ROLES:
            yield role, "deleted", False
        yield "invited", "expired", False
    if route.name == "approve":
        for role in ACTIVE:
            yield role, "ask-proposal", role in OWNERS
    if route.name == "nbhd_project_context":
        for role in ACTIVE:
            yield role, "foreign-task-link", True
    if route.name in ("detail", "missions", "invitations"):
        for role in PREVIEW:
            yield role, "nested-target", True
    if route.name in ("edit-step", "delete-step", "edit-milestone", "delete-milestone", "unlink"):
        yield "member", "creator", False
    if route.name in ("edit-note", "delete-note"):
        for role in ("co-owner", "member"):
            yield role, "author", True
    if route.name in ("nbhd_step_prep_save", "nbhd_step_prep_report"):
        for role in ACTIVE:
            yield role, "wrong-prep", False
            yield role, "wrong-token", False
    if route.name in ("notes", "photo"):
        yield "blocked", "blocked-author", route.name == "notes"
    if route.name == "photo":
        for role in ("member", "co-owner"):
            yield role, "reported", False


def endpoints(module, prefix, starts=("",)):
    for pattern in module.urlpatterns:
        path = re.sub(r"<\w+:(\w+)>", r"{\1}", str(pattern.pattern))
        if not (prefix + path).startswith(starts):
            continue
        view = pattern.callback.cls
        for verb in view.http_method_names:
            if verb not in ("head", "options") and hasattr(view, verb):
                yield verb.upper(), prefix + path


class InventoryTests(SimpleTestCase):
    def test_routes_and_verbs(self):
        self.assertEqual(len(ROUTES), len(MATRIX))
        actual = list(endpoints(urls, F))
        for module, prefix, starts in (
            (
                runtime_urls,
                "integrations/",
                (
                    R + "missions",
                    R + "project",
                    R + "step-prep",
                    R + "neighborhood",
                    R + "friends",
                    R + "lessons/{lesson_id}/propose-share/",
                    RT,
                    R + "send-to-user/",
                ),
            ),
            (
                chat_urls,
                C,
                (
                    C + "messages/",
                    C + "shape/",
                    C + "threads/{thread_id}/messages/",
                    C + "mission",
                    C + "panel",
                    C + "project",
                ),
            ),
            (journal_urls, "journal/", (T,)),
            (dashboard_urls, "dashboard/", ("dashboard/horizons/",)),
        ):
            actual.extend(endpoints(module, prefix, starts))
        expected = {(r.method, r.url.split("?")[0]) for r in MATRIX}
        expected.update((verb, F + path) for verb, paths in NON_MISSION.items() for path in paths.split())
        self.assertCountEqual(actual, expected)

    def test_registered_runtime_tools(self):
        # The two "next" tools register via an array, not a name: property.
        plugins = Path(__file__).resolve().parents[2] / "runtime/openclaw/plugins"
        names = set()
        for plugin in ("nbhd-friends-tools", "nbhd-project-tools", "nbhd-journal-tools"):
            source = (plugins / plugin / "index.js").read_text()
            found = set(re.findall(r"""["'`](nbhd_\w+)["'`]""", source))
            if plugin == "nbhd-journal-tools":
                found = {n for n in found if n.startswith(("nbhd_task_", "nbhd_send_to_user"))}
            names.update(found)
        self.assertEqual(names, {r.name for r in MATRIX if r.url.startswith(R)})

    def test_known_gaps_name_a_slice_and_match_real_cells(self):
        cells = {(r.name, role, variant) for r in MATRIX for role, variant, _ in cases(r)}
        for gap in KNOWN_GAPS:
            self.assertRegex(gap.slice, r"^(?:0[a-d]|1[a-d]|[2-9]|1[0-2])$")
            self.assertTrue(gap.routes and gap.roles)
        self.assertFalse(EXCLUDED - cells)
        self.assertEqual(len(EXCLUDED), sum(len(g.routes) * len(g.roles) for g in KNOWN_GAPS))


@contextmanager
def isolated():
    with transaction.atomic():
        yield
        transaction.set_rollback(True)


def member(goal, tenant, **fields):
    return db.SharedGoalMembership.objects.create(shared_goal=goal, tenant=tenant, user=tenant.user, **fields)


def children(goal, author, target, pending):
    """Use distinct rows for a new edge and the delete target."""

    def step(title):
        return db.SharedGoalStep.objects.create(shared_goal=goal, created_by=author.tenant, title=title)

    main, blocker, blocked = step("Dig beds"), step("Buy seeds"), step("Plant seeds")
    note = db.SharedGoalStepNote.objects.create(shared_goal=goal, step=main, author=author, text=NOTE)
    photo = db.SharedGoalStepNotePhoto.objects.create(note=note, image=PHOTO, width=1, height=1)
    return {
        "mission_id": goal.pk,
        "membership_id": target.pk,
        "pending_id": pending.pk,
        "step_id": main.pk,
        "blocker_id": blocker.pk,
        "wait_id": blocker.pk,
        "blocked_id": blocked.pk,
        "note_id": note.pk,
        "photo_id": photo.pk,
        "milestone_id": db.SharedGoalMilestone.objects.create(
            shared_goal=goal, created_by=author.tenant, title="June"
        ).pk,
        "dependency_id": db.SharedGoalStepDependency.objects.create(blocker=main, blocked=blocked).pk,
    }


def assignment(membership, ids, status="accepted", **fields):
    return db.SharedGoalStepAssignment.objects.create(
        membership=membership,
        step_id=ids["step_id"],
        asked_by=membership.shared_goal.created_by,
        status=status,
        asked_at=NOW,
        **fields,
    )


def prep(membership, ids, state="working"):
    row = db.StepPrep.objects.create(
        membership=membership,
        tenant=membership.tenant,
        step_id=ids["step_id"],
        brief={"title": "Dig beds"},
        status=state,
        choices=["Blue", "Green"] if state == "needs_choice" else [],
        last_run_at=NOW - timedelta(hours=1) if state == "ready" else None,
    )
    token = signing.dumps(
        {
            "id": str(row.pk),
            "tenant": str(row.tenant_id),
            "version": row.updated_at.isoformat(),
            "cursor": None,
            "research": True,
        },
        salt="step-prep-run",
    )
    return {"prep_id": row.pk, "token": token}


def private_rows(tenant, ids, linked):
    expires = NOW + timedelta(days=1)
    goal = Goal.objects.create(tenant=tenant, title="Personal garden")
    task = Task.objects.create(
        tenant=tenant,
        title="Local task",
        description="Own task notes",
        parent_goal=goal,
        related_ref={"pillar": "neighborhood", "object_type": "SharedGoalStep", "object_id": str(ids["step_id"])}
        if linked
        else None,
    )
    draft = db.ProjectDraft.objects.create(tenant=tenant, payload=DRAFT, expires_at=expires)
    thread = ChatThread.objects.create(tenant=tenant, user=tenant.user)
    text, surface = build_demo_surface("stuck", mission_id=str(ids["mission_id"]))
    msg = AppChatMessage.objects.create(
        tenant=tenant,
        user=tenant.user,
        thread=thread,
        client_msg_id=str(uuid4()),
        user_text="Garden",
        reply_text=text,
        replied_at=NOW,
        status="ready",
        a2ui=[surface],
        panels=[PANEL],
    )
    rows = {
        "task_id": task.pk,
        "draft_id": draft.pk,
        "thread_id": thread.pk,
        "client_msg_id": msg.client_msg_id,
        "goal_id": goal.pk,
    }
    if linked:
        action = db.PendingGoalAction.objects.create(
            tenant=tenant, shared_goal_id=ids["mission_id"], suggested={"title": "Sow peas"}, expires_at=expires
        )
        proposal = db.PendingProjectAction.objects.create(
            tenant=tenant,
            shared_goal_id=ids["mission_id"],
            payload={"summary": "Finish digging", "changes": [{"kind": "mark_done", "step_id": str(ids["step_id"])}]},
            expires_at=expires,
        )
        rows.update(action_id=action.pk, proposal_id=proposal.pk)
    return rows


# Snapshot rows, not just counts: an in-place reassignment, soft delete,
# changed approval or overwritten page is also a side effect.
SHARED = (
    db.SharedGoal,
    db.SharedGoalMembership,
    db.SharedGoalStep,
    db.SharedGoalUpdate,
    db.SharedGoalStepAssignment,
    db.SharedGoalStepNote,
    db.SharedGoalStepNotePhoto,
    db.SharedGoalMilestone,
    db.SharedGoalStepDependency,
    db.ContentReport,
    db.PendingProjectAction,
    db.PendingGoalAction,
    db.FriendThread,
    db.FriendThreadMembership,
    db.FriendMessage,
)
PRIVATE_ROWS = (
    Task,
    Document,
    db.ProjectDraft,
    db.StepPrep,
    ProactiveOutbound,
    DeliveryAttempt,
    db.PendingShare,
    AppChatMessage,
    PendingMessage,
)


def snapshot(models):
    return {model.__name__: list(model.objects.order_by("pk").values_list()) for model in models}


@override_settings(
    PROJECTS_V2_TENANT_IDS="*",
    PROJECT_CHAT_TENANT_IDS="*",
    STEP_PREP_TENANT_IDS="*",
    NBHD_DISABLE_BACKGROUND_THREADS=True,
    CHAT_SURFACES_TENANT_IDS="*",
    CHAT_SHAPE_TENANT_IDS="*",
    CHAT_SHAPE_PANELS="project",
    OPENROUTER_API_KEY="test-only",
    CHAT_PANELS_TOOL_TENANT_IDS="*",
    CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "mission-matrix"}},
)
class MissionAccessMatrixTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        with patch("django.utils.timezone.now", return_value=NOW):
            cls.seed()

    @classmethod
    def seed(cls):
        cls.people = {}
        profiles = {}
        for name in (*ROLES, "target", "pending", "newcomer"):
            handle = name.replace("-", "")
            tenant = _tenant("matrix_" + handle)
            tenant.friends_agent_propose_enabled = tenant.is_budget_exempt = True
            tenant.save(update_fields=["friends_agent_propose_enabled", "is_budget_exempt"])
            seed_internal_key(tenant, "matrix-" + handle)
            profiles[name] = _profile(tenant, handle)
            cls.people[name] = tenant
        owner = cls.people["owner"]
        cls.project = db.SharedGoal.objects.create(title=TITLE, created_by=owner)
        cls.members = {}
        cls.edges = {}
        for role, person in cls.people.items():
            if role == "newcomer":
                continue
            if role in ROLES:
                cls.edges[role] = _edge(person, cls.people["newcomer"]).pk
            if role not in ("owner", "target"):
                edge = _edge(owner, person)
                if role == "blocked":
                    edge.status, edge.blocked_by = "blocked", owner
                    edge.save()
            if role == "stranger":
                continue
            status = "invited" if role in ("pending", "blocked", "invited") else role if role in EXITED else "active"
            cls.members[role] = member(
                cls.project,
                person,
                role="owner" if role in OWNERS else "member",
                status=status,
                invited_by=owner if status == "invited" else None,
                left_at=NOW if role in EXITED else None,
            )
        # The photo owner has no other path (friendship or circle) to any actor.
        db.NeighborPhoto.objects.create(profile=profiles["target"], image=PHOTO)
        cls.ids = children(cls.project, cls.members["owner"], cls.members["target"], cls.members["pending"])
        cls.ids["profile_id"] = profiles["target"].pk
        cls.ids["update_id"] = db.SharedGoalUpdate.objects.create(
            shared_goal=cls.project, tenant=owner, user=owner.user, kind="note", text=NOTE
        ).pk
        cls.chat_thread = db.FriendThread.objects.create(
            kind=db.FriendThread.Kind.PROJECT, shared_goal=cls.project, created_by=owner
        )
        for role in (*ROLES, "target"):
            person = cls.people[role]
            db.FriendThreadMembership.objects.create(
                thread=cls.chat_thread, tenant=person, user=person.user, agent_absorb_enabled=False
            )
        chat_message = db.FriendMessage.objects.create(
            thread=cls.chat_thread,
            sender_tenant=owner,
            sender_user=owner.user,
            client_msg_id="matrix-project-chat",
            text="Hello project",
        )
        cls.ids["chat_message_id"] = chat_message.public_id
        target = cls.people["target"]
        cls.foreign_project = db.SharedGoal.objects.create(title="Foreign Orchard", created_by=target)
        member(cls.foreign_project, target, role="owner")
        cls.foreign_chat_thread = db.FriendThread.objects.create(
            kind=db.FriendThread.Kind.PROJECT, shared_goal=cls.foreign_project, created_by=target
        )
        db.FriendThreadMembership.objects.create(
            thread=cls.foreign_chat_thread, tenant=target, user=target.user, agent_absorb_enabled=False
        )
        db.FriendMessage.objects.create(
            thread=cls.foreign_chat_thread,
            sender_tenant=target,
            sender_user=target.user,
            client_msg_id="matrix-foreign-chat",
            text="Foreign chat",
        )
        cls.private = {}
        for role in (*ROLES, "target"):
            tenant = cls.people[role]
            rows = private_rows(tenant, cls.ids, role in (*ACTIVE, *EXITED, "target"))
            rows["lesson_id"] = Lesson.objects.create(
                tenant=tenant, text="Compost leaves", source_type="experience", status="approved", tags=[]
            ).pk
            if role in cls.members:
                db.SharedGoalMembership.objects.filter(pk=cls.members[role].pk).update(linked_goal_id=rows["goal_id"])
            cls.private[role] = rows
        Task.objects.filter(pk=cls.private["target"]["task_id"]).update(description=SECRET)
        # The same actors can access both projects. Only the first has
        # private links, pending actions, chat references or prep jobs.
        cls.other = db.SharedGoal.objects.create(title="Canary Reservoir", created_by=owner)
        cls.others = {
            role: member(cls.other, cls.people[role], role="owner" if role in OWNERS else "member") for role in ACTIVE
        }
        cls.other_ids = children(
            cls.other,
            cls.others["owner"],
            member(cls.other, cls.people["newcomer"]),
            member(cls.other, cls.people["pending"], status="invited", invited_by=owner),
        )

    def setUp(self):
        self.enterContext(patch("django.utils.timezone.now", return_value=NOW))
        # No network, model downloads or cold detector starts in the matrix.
        self.enterContext(patch("apps.pii.engine.get_pii_pipeline", return_value=lambda text: []))
        self.enterContext(
            patch(
                "apps.common.jev._post", return_value=Mock(status_code=200, text=json.dumps(response_data("project")))
            )
        )
        self.publish = self.enterContext(patch("apps.cron.publish.publish_task"))
        self.enterContext(patch("apps.common.apns.apns_configured", return_value=True))
        self.push = self.enterContext(patch("apps.router.push_views._push_to_user_devices"))
        self.jwt = {role: str(RefreshToken.for_user(self.people[role].user).access_token) for role in ROLES}

    def prepare(self, route, role, variant):
        name = route.name
        foreign = variant == "foreign"
        source = "target" if foreign else role
        person = self.people[role]
        ids = {**self.ids, **self.private[source], "tenant_id": person.pk, "edge": self.edges[role]}
        if name in ("chat", "chat-send", "chat-delete"):
            ids["thread_id"] = self.foreign_chat_thread.pk if foreign else self.chat_thread.pk
        if name == "chat-delete":
            if role in ACTIVE and not foreign:
                ids["public_id"] = db.FriendMessage.objects.create(
                    thread=self.chat_thread,
                    sender_tenant=person,
                    sender_user=person.user,
                    client_msg_id=f"matrix-delete-{role}",
                    text="Delete me",
                ).public_id
            else:
                ids["public_id"] = ids["chat_message_id"]
        # Never-members have no pending row of their own. Try a real foreign ID.
        for key in ("proposal_id", "action_id"):
            ids.setdefault(key, self.private["target"][key])
        if name == "link" and not foreign and role in ACTIVE:
            db.SharedGoalMembership.objects.filter(pk=self.members[role].pk).update(linked_goal_id=None)
        if name == "cancel":
            ids["membership_id"] = ids["pending_id"]
        if variant == "creator":
            db.SharedGoalStep.objects.filter(shared_goal=self.project).update(created_by=person)
            db.SharedGoalMilestone.objects.filter(shared_goal=self.project).update(created_by=person)
        if variant == "author":
            db.SharedGoalStepNote.objects.filter(pk=ids["note_id"]).update(author=self.members[role])
        if variant == "blocked-author":
            # A block does not cascade into membership removal on main.
            db.SharedGoalMembership.objects.filter(pk=self.members[role].pk).update(status="active")
        if name == "report":
            db.SharedGoalStepNote.objects.filter(pk=ids["note_id"]).update(author=self.members["target"])
        if name == "reopen-project":
            db.SharedGoal.objects.filter(pk=self.project.pk).update(status="achieved", achieved_at=NOW)
        if variant == "deleted":
            project_services.delete_project(self.people["owner"], self.project.pk)
        if variant == "expired":
            db.SharedGoal.objects.filter(pk=self.project.pk).update(status="expired")
        if variant == "nested-target":
            db.SharedGoal.objects.filter(pk=self.project.pk).update(target={"metric": {"private": SECRET}})
        if variant == "reported":
            db.ContentReport.objects.create(
                reporter_tenant=person,
                reporter_user=person.user,
                target_kind="project_note",
                project_note_id=ids["note_id"],
                status="hidden",
            )
        if variant == "ask-proposal":
            db.PendingProjectAction.objects.filter(pk=ids["proposal_id"]).update(
                payload={
                    "summary": "Ask for help",
                    "changes": [{"kind": "ask_member", "step_id": str(ids["step_id"]), "member_handle": "target"}],
                }
            )
        if name == "reopen-task":
            Task.objects.filter(pk=ids["task_id"]).update(status="done", completed_at=NOW)
        if name in ("confirm", "question", "reopen-step"):
            db.SharedGoalStep.objects.filter(pk=ids["step_id"]).update(
                status="in_review" if name == "confirm" else "done",
                completed_by=self.people["target"],
                completed_at=NOW,
            )
        if name == "ask-finish":
            db.SharedGoalStep.objects.filter(shared_goal=self.project).update(
                status="done", completed_by=self.people["target"], completed_at=NOW
            )
        if variant.startswith("wrong-"):
            key = variant.removeprefix("wrong-")
            if key in CHILDREN:
                ids[key] = self.other_ids["pending_id" if name == "cancel" else key]
        if (
            name
            in (
                "respond",
                "suggest",
                "home",
                "complete",
                "reopen-step",
                "keep",
                "release",
                "approve",
                "nbhd_project_context",
                "nbhd_project_propose_change",
                "start",
                "stop",
                "choose",
                "preps",
            )
            or name.startswith("nbhd_step_prep_")
            or "{task_id}" in route.url
            or variant == "holder"
        ):
            self.holder_fixture(name, source, variant, ids)
        return {k: str(v) for k, v in ids.items()}

    def holder_fixture(self, name, role, variant, ids):
        # Give a different person the valid assignment/prep on nonholder
        # probes. Exited holders keep stale private rows as on pre-0b main.
        if role not in (*ACTIVE, *EXITED) or variant == "nonholder":
            role = "target"
        membership = self.members[role]
        status = "asked" if name in ("respond", "suggest", "home") else "accepted"
        if role in EXITED or variant == "released":
            status = "released"
        task_id = self.private["target" if variant == "foreign-task-link" else role]["task_id"]
        assignment(membership, self.ids, status, task_id=task_id if status == "accepted" else None)
        if variant == "wrong-step_id":
            assignment(self.others[role], self.other_ids, status)
        if name in ("stop", "choose", "preps") or name.startswith("nbhd_step_prep_"):
            state = {"choose": "needs_choice", "nbhd_step_prep_update_next": "ready"}.get(name, "working")
            ids.update(prep(membership, self.ids, state))
            if variant == "wrong-step_id":
                prep(self.others[role], self.other_ids, state)
            if variant in ("wrong-prep", "wrong-token"):
                assignment(self.others[role], self.other_ids)
                other = prep(self.others[role], self.other_ids)
                field_name = "token" if variant == "wrong-token" else "prep_id"
                ids["other_prep_id"] = other["prep_id"] if field_name == "token" else ids["prep_id"]
                ids[field_name] = other[field_name]

    def request(self, route, role, variant, ids):
        client = APIClient()
        if route.url.startswith(R):
            actor = self.people[role]
            outsider = self.people["stranger"]
            if variant == "wrong-url":
                ids["tenant_id"] = str(outsider.pk)
            client.credentials(
                HTTP_X_NBHD_INTERNAL_KEY=(outsider if variant == "wrong-key" else actor).internal_api_key,
                HTTP_X_NBHD_TENANT_ID=str(actor.pk),
            )
        else:
            client.credentials(HTTP_AUTHORIZATION="Bearer " + self.jwt[role])
        path = "/api/v1/" + route.url.format_map(ids)
        if route.method == "GET":
            return client.get(path)
        template = route.body
        if route.nested_body and (variant == "nested" or variant.removeprefix("wrong-") in route.children):
            template = route.nested_body
        body = json.loads(re.sub(r"{(\w+)}", lambda m: ids[m[1]], json.dumps(template)))
        if variant == "forge-link":
            body["related_ref"] = {"pillar": "friends", "object_type": "shared_goal", "object_id": ids["mission_id"]}
        return getattr(client, route.method.lower())(path, body, format="json")

    def assert_hidden(self, content, ids):
        for value in (
            TITLE,
            NOTE,
            PRIVATE,
            SECRET,
            self.other.title,
            *self.ids.values(),
            *self.other_ids.values(),
            *(m.pk for m in self.members.values()),
            *(m.pk for m in self.others.values()),
            *(
                ids[k]
                for k in ("draft_id", "proposal_id", "action_id", "prep_id", "other_prep_id", "task_id")
                if k in ids
            ),
        ):
            self.assertNotIn(str(value).encode(), content)
        self.assertNotIn(PHOTO, content)

    def check(self, route, actor, variant, allowed):
        role = "owner" if actor == WRONG_TENANT else actor
        ids = self.prepare(route, role, variant)
        hidden = route.visible is not None and role not in route.visible
        guarded = ()
        if not allowed:
            guarded = SHARED + PRIVATE_ROWS
        elif hidden:
            # Private Task changes and internal cleanup of obsolete preps
            # are legitimate. Neither may mutate the shared project or send.
            guarded = SHARED + (ProactiveOutbound, DeliveryAttempt)
            if route.method == "GET":
                guarded += (Task,)
        before = snapshot(guarded)
        self.push.reset_mock()
        self.publish.reset_mock()
        with self.captureOnCommitCallbacks(execute=False) as callbacks:
            response = self.request(route, role, variant, ids)
        code = response.status_code
        content = response.content
        if not allowed:
            if actor == WRONG_TENANT:
                self.assertEqual(code, 401, content)
            elif (route.name, actor, variant) in {
                ("decline", "blocked", "normal"),
                ("delete-note", "co-owner", "normal"),
            }:
                self.assertEqual(code, 403, content)
            elif (route.name, variant) in {
                ("release", "wrong-step_id"),
                ("delete-draft", "foreign"),
                ("stop", "released"),
                ("choose", "released"),
            } or (route.name, actor, variant) in {
                ("photo", "blocked", "blocked-author"),
                ("join", "left", "normal"),
                ("join", "invited", "expired"),
            }:
                self.assertEqual(code, 404, content)
            elif variant == "forge-link":
                self.assertEqual(code, 400, content)
                self.assertEqual(response.json(), {"related_ref": ["Manage shared task links from the project."]})
            else:
                # Only nested change validation and stale/signed prep runs
                # can fail at the payload boundary. Don't count bad syntax
                # or a throttle as a successful policy denial.
                validation = route.name in (
                    "nbhd_project_propose_change",
                    "nbhd_step_prep_save",
                    "nbhd_step_prep_report",
                )
                self.assertIn(code, (400, 403, 404) if validation else (403, 404), content)
            self.assert_hidden(content, ids)
        else:
            self.assertEqual(code // 100, 2, content)
            if hidden:
                self.assert_filtered(route, role, ids, response)
            elif route.visible is not None:
                self.assertIn(ids[route.marker].encode(), content)
            self.check_result(route, role, variant, ids, response)
        if guarded:
            self.assertEqual(snapshot(guarded), before)
            self.assertFalse(
                [fn for fn in callbacks if getattr(fn, "__module__", "") == "apps.friends.project_notifications"]
            )
            self.push.assert_not_called()
            if not allowed:
                self.publish.assert_not_called()

    def assert_filtered(self, route, role, ids, response):
        content = response.content
        if role in EXITED and route.url.startswith((T, RT)):
            # A former member keeps the private Task. Isolate exactly its
            # already-stored pointer before checking the full response.
            payload = response.json()
            if route.url.startswith(RT):
                rows = payload["tasks"] if "tasks" in payload else [payload["task"]]
            else:
                rows = payload if isinstance(payload, list) else [payload]
            for row in rows:
                self.assertIsNone(row.get("project"))
                if row.get("id") == ids["task_id"] and row.get("related_ref"):
                    self.assertEqual(
                        row.pop("related_ref"),
                        {"pillar": "neighborhood", "object_type": "SharedGoalStep", "object_id": ids["step_id"]},
                    )
            content = json.dumps(payload).encode()
        for value in (
            TITLE,
            NOTE,
            SECRET,
            *(self.ids[k] for k in (*CHILDREN, "mission_id", "pending_id", "update_id")),
            *(m.pk for m in self.members.values()),
            ids.get("prep_id"),
            ids["action_id"],
            ids["proposal_id"],
        ):
            if value:
                self.assertNotIn(str(value).encode(), content)
        self.assertNotIn(PHOTO, content)

    def check_result(self, route, role, variant, ids, response):
        name = route.name
        if name in ("photo", "profile-photo"):
            self.assertEqual(response.content, PHOTO)
        if name in ("actions", "proposals", "filtered", "drafts", "preps"):
            self.assertEqual(len(response.json()), int(role in route.visible))
        if name in ("invitations", "detail") and role == "invited":
            self.assertNotIn(NOTE.encode(), response.content)
            self.assertNotIn(ids["step_id"].encode(), response.content)
        if name == "detail":
            self.assertEqual(len(response.json()["updates"]), int(role in ACTIVE))
            if role == "invited":
                self.assertEqual(response.json()["members"], [])
        if variant == "foreign-task-link":
            self.assertNotIn(str(self.private["target"]["task_id"]).encode(), response.content)
        if variant in ("foreign-task-link", "nested-target"):
            self.assertNotIn(SECRET.encode(), response.content)
        if name == "nbhd_project_context" and role in ACTIVE and variant == "normal":
            self.assertIn(ids["task_id"].encode(), response.content)
            self.assertIn(b"Own task notes", response.content)
        if name == "home":
            self.assertEqual(len(response.json()["moments"]), int(role in ACTIVE))
        if name in ("missions", "invitations", "linked", "nbhd_mission_context", "nbhd_project_context"):
            payload = response.json()
            if name == "nbhd_mission_context":
                payload = payload["missions"]
            if name == "nbhd_project_context":
                payload = payload["projects"]
            expected = {ids["mission_id"]} if role in route.visible else set()
            if role in ACTIVE and name != "linked":
                expected.add(str(self.other.pk))
            self.assertCountEqual([row["mission_id"] for row in payload], expected)
        if name == "approve":
            self.assertEqual(response.json()["status"], "approved")
        if name == "nbhd_send_to_user":
            outbound = ProactiveOutbound.objects.get()
            self.assertEqual(outbound.tenant_id, self.people[role].pk)
            self.assertEqual(outbound.panels, [PANEL])
        if name in ("feed", "thread", "poll", "replay"):
            self.assertIn(b'"project"', response.content)
        if name == "send":
            pending = PendingMessage.objects.get()
            self.assertEqual(pending.tenant_id, self.people[role].pk)
            self.assertEqual(pending.channel_user_id, ids["thread_id"])
            self.assertNotIn(TITLE, json.dumps(pending.payload))
        if name == "shape":
            self.assertEqual(response.json()["panel"], "project")
        if name in ("complete-task", "nbhd_task_complete") and role in ACTIVE:
            self.assertTrue(db.SharedGoalStep.objects.filter(pk=ids["step_id"], status="done").exists())

    def test_matrix(self):
        for route in MATRIX:
            with self.subTest(route=route.name):
                for role, variant, allowed in cases(route):
                    if (route.name, role, variant) in EXCLUDED:
                        continue
                    with self.subTest(role=role, variant=variant), isolated():
                        self.check(route, role, variant, allowed)
