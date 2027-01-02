"""Blocking someone I share projects with.

A block hides the person, never the state of the work: both stay in their projects
unless the blocker picks something else for one of them. The other person is not told.
"""

from django.db import transaction
from django.db.models import Count
from rest_framework.exceptions import NotFound, ValidationError

from . import access, services
from . import project_services as projects
from .mission_actions import MissionAction as A
from .models import NeighborProfile

CHOICES = ("keep", "step_back", "leave", "remove", "finish")


def _shared(tenant, other_id):
    """Unfinished projects I'm in that they have joined or been invited to, by title."""
    return (
        access.mission_memberships()
        .filter(
            tenant_id=other_id,
            status__in=["active", "invited"],
            shared_goal__status="active",
            shared_goal_id__in=access.authorize_mission(tenant, A.HOME, {}).values("shared_goal_id"),
        )
        .select_related("shared_goal")
        .order_by("shared_goal__title", "shared_goal_id")
    )


@transaction.atomic
def options(tenant, mission_id, membership_id) -> dict:
    """What the block sheet needs: who, and what I may do about each project we share.
    ``choices`` come in the order to offer them; the first is the one to preselect."""
    target = access.authorize_mission(
        tenant, A.BLOCK_OPTIONS, {"mission_id": mission_id, "membership_id": membership_id}
    ).target
    shared = list(_shared(tenant, target.tenant_id))
    roster = list(
        access.mission_memberships()
        .filter(shared_goal_id__in=[row.shared_goal_id for row in shared], status="active")
        .order_by("joined_at", "id")
    )
    held = {
        membership_id: count
        for row in shared
        for membership_id, count in access.project_assignments(row.shared_goal)
        .filter(status="accepted", step__status__in=["open", "in_progress"])
        .values_list("membership_id")
        .annotate(n=Count("id"))
    }
    profiles = {
        p.tenant_id: p
        for p in NeighborProfile.objects.filter(tenant_id__in={target.tenant_id, *(m.tenant_id for m in roster)})
    }
    hidden = access.blocked_by_viewer_ids(tenant) - {target.tenant_id}

    def project(theirs):
        people = [m for m in roster if m.shared_goal_id == theirs.shared_goal_id]
        mine = next(m for m in people if m.tenant_id == tenant.id)
        others = [m for m in people if m.id != mine.id]
        only_two = [m.id for m in others] == [theirs.id]
        # Whoever looks after it once I'm gone: another owner, or the first to have joined.
        keeper = next((m for m in others if m.role == "owner"), others[0] if others else None)
        profile = profiles.get(keeper.tenant_id) if keeper else None
        return {
            "mission_id": str(theirs.shared_goal_id),
            "title": theirs.shared_goal.title,
            "only_two": only_two,
            "invited": theirs.status == "invited",
            "my_steps_left": held.get(mine.id, 0),
            "their_steps_left": held.get(theirs.id, 0),
            "looked_after_by": None
            if keeper is None
            else access.HIDDEN_NAME
            if keeper.tenant_id in hidden
            else (profile.display_name if profile else "Neighbor"),
            "choices": _choices(mine, theirs, only_two=only_two, holding=bool(held.get(mine.id))),
        }

    return {
        **services._profile_public(profiles.get(target.tenant_id)),
        "projects": [project(row) for row in shared],
    }


def _choices(mine, theirs, *, only_two, holding):
    removable = access.can_remove_member(mine.role, theirs.role, theirs.status) or access.can_cancel_invite(
        mine.role, theirs.status
    )
    if theirs.status == "invited":
        # After a block they can't answer the invitation, so taking it back comes first.
        return ["remove", "keep"] if removable else ["keep"]
    if only_two:
        # Nobody is left in between, so carrying on together isn't offered.
        return [
            "leave",
            *(["remove"] if removable else []),
            *(["finish"] if access.can_edit_project(mine.role) else []),
        ]
    return ["keep", *(["step_back"] if holding else []), "leave", *(["remove"] if removable else [])]


def _picks(data) -> dict:
    rows = data.get("projects", [])
    if set(data) - {"projects"} or not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ValidationError("projects must be a list of mission_id and choice.")
    picks = {}
    for row in rows:
        if row.get("choice") not in CHOICES:
            raise ValidationError("choice must be keep, step_back, leave, remove or finish.")
        picks[str(row.get("mission_id"))] = row["choice"]
    return picks


@transaction.atomic
def block(tenant, user, mission_id, membership_id, data):
    """Block them and carry out what I picked for each project we share, all or nothing.
    A project left out is kept as it is; one we no longer share needs nothing done, so
    a retry after a lost answer is safe."""
    picks = _picks(data)
    try:
        target = access.authorize_mission(
            tenant, A.BLOCK, {"mission_id": mission_id, "membership_id": membership_id, "preflight": True}
        ).target
    except NotFound:
        # Leaving was one of the choices, and it all went through the first time.
        if edge := access.standing_block(tenant, mission_id, membership_id):
            return edge
        raise
    # Always in the same order, so two people blocking at once can't lock each other out.
    shared = sorted(_shared(tenant, target.tenant_id), key=lambda row: str(row.shared_goal_id))
    for theirs in shared:
        choice = picks.get(str(theirs.shared_goal_id), "keep")
        if choice != "keep":
            _apply(tenant, user, theirs, choice)
    return services.block_person(tenant, user, target.tenant)


def _apply(tenant, user, theirs, choice):
    goal_id = theirs.shared_goal_id
    if choice == "step_back":
        projects.step_back(tenant, user, goal_id, {"all": True})
    elif choice == "leave":
        services.leave_mission(tenant, goal_id)
    else:
        # Both check the project's version against what the person last saw. Here the
        # person chose from the sheet, so read it under the lock that keeps it still.
        version = {"version": access.get_mission(goal_id, lock=True).version}
        if choice == "finish":
            projects.finish_project(tenant, user, goal_id, version)
        else:
            projects.change_member(tenant, user, goal_id, theirs.id, version, cancel=theirs.status == "invited")
