"""Circles (groups) service layer (design §2.11).

A Circle is a named set of people, built ON edges: you join by saying yes to an
invitation from a member you're already neighbors with, with an invite code, or
through the host's group link, which anyone holding it may use (no edge is made).
Nobody is ever put in without their own yes.
Membership IS the consent grant inside a Circle. Leaving/removal is honest —
your circle-scoped shares are revoked and your circle-scoped absorbed items are
purged (default) or kept (your explicit choice). None of Circle /
CircleMembership / ContentReport is chokepoint-confined (only SharedGoal is among
the four), so this module uses their managers freely; cross-tenant SharedLesson /
LessonShareGrant / FriendMessage access still routes through apps.friends.access.
"""

from __future__ import annotations

import secrets
from datetime import timedelta

from django.db import transaction
from django.db.models import Count, F
from django.utils import timezone
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError

from apps.common.db_batch import run_together

from . import access
from .mission_actions import MissionAction as A
from .models import (
    AbsorbedItem,
    Circle,
    CircleMembership,
    ContentReport,
    FriendInvite,
    FriendThread,
    FriendThreadMembership,
    NeighborProfile,
)

MAX_CIRCLES_PER_TENANT = 8
MAX_CIRCLE_MEMBERS = 50
GROUP_LINK_DAYS = 90


def _assert_circle_has_room(circle, tenant) -> None:
    """Block a NEW active member once the circle is full. An existing active
    member (idempotent re-join / re-add) is never blocked."""
    if CircleMembership.objects.filter(circle=circle, tenant=tenant, status="active").exists():
        return
    if CircleMembership.objects.filter(circle=circle, status="active").count() >= MAX_CIRCLE_MEMBERS:
        raise ValidationError(f"This circle is full — it already has the maximum of {MAX_CIRCLE_MEMBERS} members.")


def _clamp_hue(hue) -> int:
    try:
        return max(0, min(359, int(hue)))
    except (TypeError, ValueError):
        return 210


def _assert_circle_member(tenant, circle_id):
    """Return (circle, active membership) or raise NotFound (no-reveal IDOR)."""
    try:
        circle = Circle.objects.get(id=circle_id)
    except (Circle.DoesNotExist, ValueError, ValidationError) as exc:
        raise NotFound("No such circle.") from exc
    membership = CircleMembership.objects.filter(circle=circle, tenant=tenant, status="active").first()
    if membership is None:
        raise NotFound("No such circle.")
    return circle, membership


def _assert_circle_admin(tenant, circle_id):
    circle, membership = _assert_circle_member(tenant, circle_id)
    if membership.role != "admin":
        raise PermissionDenied("Only a circle admin can do that.")
    return circle, membership


def _lock_and_recheck(circle, tenant, *, admin):
    """Take the circle row lock, then re-read the caller's membership under it.
    Not an active member -> NotFound (no-reveal). admin=True and not host -> PermissionDenied."""
    circle = Circle.objects.select_for_update().get(id=circle.id)
    membership = CircleMembership.objects.filter(circle=circle, tenant=tenant, status="active").first()
    if membership is None:
        raise NotFound("No such circle.")
    if admin and membership.role != "admin":
        raise PermissionDenied("Only a circle admin can do that.")
    return circle, membership


def _circle_thread(circle):
    return FriendThread.objects.filter(circle=circle, kind=FriendThread.Kind.CIRCLE).first()


def _sync_circle_thread_membership(circle, tenant, user, *, active):
    thread = _circle_thread(circle)
    if thread is None:
        return
    if active:
        membership, created = FriendThreadMembership.objects.get_or_create(
            thread=thread, tenant=tenant, defaults={"user": user, "agent_absorb_enabled": True}
        )
        if not created and membership.left_at is not None:
            membership.left_at = None
            membership.save(update_fields=["left_at"])
    else:
        FriendThreadMembership.objects.filter(thread=thread, tenant=tenant, left_at__isnull=True).update(
            left_at=timezone.now()
        )


def _add_active_member(circle, tenant, user, role="member"):
    membership, created = CircleMembership.objects.get_or_create(
        circle=circle, tenant=tenant, defaults={"user": user, "role": role, "status": "active"}
    )
    if not created and membership.status != "active":
        membership.status = "active"
        membership.left_at = None
        membership.role = role
        # A returning member joins the back of the host line.
        membership.joined_at = timezone.now()
        membership.save(update_fields=["status", "left_at", "role", "joined_at"])
    _sync_circle_thread_membership(circle, tenant, user, active=True)
    return membership


def _ensure_circle_host(circle) -> None:
    """A circle with active members always has a host: if none is active, the
    earliest-joined active member becomes host (same rule as missions).
    Caller must hold the circle row lock."""
    active = CircleMembership.objects.filter(circle=circle, status="active")
    if active.filter(role="admin").exists():
        return
    heir = active.order_by("joined_at", "id").first()
    if heir is not None:
        heir.role = "admin"
        heir.save(update_fields=["role"])


@transaction.atomic
def create_circle(
    tenant, user, *, name, description="", hue=210, agent_absorb_enabled=True, invite_handles=()
) -> Circle:
    name = (name or "").strip()
    if not name:
        raise ValidationError("A circle name is required.")
    if CircleMembership.objects.filter(tenant=tenant, status="active").count() >= MAX_CIRCLES_PER_TENANT:
        raise ValidationError(f"You're already in the maximum of {MAX_CIRCLES_PER_TENANT} circles.")
    circle = Circle.objects.create(
        name=name[:120],
        description=(description or "").strip(),
        hue=_clamp_hue(hue),
        created_by=tenant,
        invite_code=secrets.token_urlsafe(16),
    )
    CircleMembership.objects.create(circle=circle, tenant=tenant, user=user, role="admin", status="active")
    thread = FriendThread.objects.create(
        kind=FriendThread.Kind.CIRCLE, circle=circle, title=name[:160], created_by=tenant
    )
    FriendThreadMembership.objects.create(
        thread=thread, tenant=tenant, user=user, agent_absorb_enabled=agent_absorb_enabled
    )
    if invite_handles:
        # Same transaction: a friend who can't be invited leaves no half-made circle behind.
        _invite(circle, tenant, user, invite_handles, is_host=True)
    return circle


def list_circles(tenant) -> list[dict]:
    return run_together(_list_circles_plan(tenant))[0]


def _list_circles_plan(tenant):
    memberships = CircleMembership.objects.filter(tenant=tenant, status="active").select_related("circle")
    sizes = (
        CircleMembership.objects.filter(circle_id__in=memberships.values("circle_id"), status="active")
        .values("circle_id")
        .annotate(n=Count("id"))
    )
    yield [memberships, sizes]
    chats = yield from access.circle_thread_state_plan(tenant)
    authors = NeighborProfile.objects.filter(
        tenant_id__in={chat["last"].sender_tenant_id for chat in chats.values() if chat["last"]}
    )
    yield [authors]
    size = {row["circle_id"]: row["n"] for row in sizes}
    author = {profile.tenant_id: profile for profile in authors}
    out: list[dict] = []
    for membership in memberships:
        circle = membership.circle
        chat = chats.get(circle.id, {})
        last = chat.get("last")
        out.append(
            {
                "circle_id": str(circle.id),
                "name": circle.name,
                "hue": circle.hue,
                "member_count": size.get(circle.id, 0),
                "my_role": membership.role,
                "invite_code": circle.invite_code if membership.role == "admin" else None,
                "has_unread": chat.get("has_unread", False),
                "last_message": _last_message_public(last, tenant, author.get(last.sender_tenant_id)) if last else None,
            }
        )
    return out


def get_circle_detail(tenant, circle_id) -> dict:
    circle, membership = _assert_circle_member(tenant, circle_id)
    blocked_by_me_ids = access.blocked_by_viewer_ids(tenant)
    members = []
    for other in CircleMembership.objects.filter(circle=circle, status="active"):
        profile = NeighborProfile.objects.filter(tenant_id=other.tenant_id).first()
        members.append(
            {
                "handle": profile.handle if profile else None,
                "display_name": profile.display_name if profile else "Neighbor",
                "avatar_hue": profile.avatar_hue if profile else 210,
                "photo_url": access.photo_url(profile),
                "role": other.role,
                "is_me": other.tenant_id == tenant.id,
                "blocked_by_me": other.tenant_id in blocked_by_me_ids,
            }
        )
    thread = _circle_thread(circle)
    return {
        "circle_id": str(circle.id),
        "name": circle.name,
        "description": circle.description,
        "hue": circle.hue,
        "members": members,
        "my_role": membership.role,
        "thread_id": str(thread.id) if thread else None,
        "last_message": _last_message(thread, tenant),
        "invite_code": circle.invite_code if membership.role == "admin" else None,
        "group_link": group_link_result(live_group_link(circle)) if membership.role == "admin" else None,
        "spots_left": spots_left(circle),
        # Only the host sees who hasn't answered yet.
        "invited": _waiting_for_an_answer(circle) if membership.role == "admin" else [],
    }


def _last_message(thread, tenant) -> dict | None:
    """What the circle page shows on its Chat row. Skips people this viewer blocked."""
    last = access.latest_visible_message(thread, tenant.id) if thread else None
    if last is None:
        return None
    return _last_message_public(last, tenant, NeighborProfile.objects.filter(tenant_id=last.sender_tenant_id).first())


def _last_message_public(last, tenant, author) -> dict:
    return {
        "text": last.text[:80],
        "author_name": author.display_name if author else "Neighbor",
        "mine": last.sender_tenant_id == tenant.id,
        "created_at": last.created_at,
    }


def _waiting_for_an_answer(circle) -> list[dict]:
    from .services import _profile_public

    waiting = access.open_circle_invites_qs().filter(circle=circle).values("tenant_id")
    return [_profile_public(p) for p in NeighborProfile.objects.filter(tenant_id__in=waiting).order_by("display_name")]


# ── Group link: one address that lets many people into one circle ────────────
# A FriendInvite with ``circle`` set. Unlike ``invite_code`` it needs no existing
# edge, so it works for strangers and brand-new accounts. It never creates one
# either: joining a group is not becoming the host's neighbor.


def spots_left(circle) -> int:
    active = CircleMembership.objects.filter(circle=circle, status="active").count()
    return max(0, MAX_CIRCLE_MEMBERS - active)


def group_link_is_live(invite) -> bool:
    """Not expired or turned off, and the person who made it still hosts the circle."""
    return (
        invite.expires_at > timezone.now()
        and CircleMembership.objects.filter(
            circle_id=invite.circle_id, tenant_id=invite.inviter_id, status="active", role="admin"
        ).exists()
    )


def live_group_link(circle) -> FriendInvite | None:
    links = FriendInvite.objects.filter(circle=circle, expires_at__gt=timezone.now()).order_by("-created_at")
    return next((link for link in links if group_link_is_live(link)), None)


def group_link_result(invite) -> dict | None:
    if invite is None:
        return None
    from .services import invite_url

    return {"url": invite_url(invite), "expires_at": invite.expires_at}


def _end_group_links(circle) -> None:
    now = timezone.now()
    FriendInvite.objects.filter(circle=circle, expires_at__gt=now).update(expires_at=now)


@transaction.atomic
def create_group_link(tenant, circle_id) -> dict:
    """The host's link for this circle. Making a new one stops the old one."""
    circle, _membership = _assert_circle_admin(tenant, circle_id)
    circle, _membership = _lock_and_recheck(circle, tenant, admin=True)
    _end_group_links(circle)
    invite = FriendInvite.objects.create(
        inviter=tenant,
        circle=circle,
        token=secrets.token_urlsafe(32),
        max_uses=MAX_CIRCLE_MEMBERS,  # informational: the circle's room is the real limit
        expires_at=timezone.now() + timedelta(days=GROUP_LINK_DAYS),
    )
    return {"circle_id": str(circle.id), "group_link": group_link_result(invite), "spots_left": spots_left(circle)}


@transaction.atomic
def end_group_link(tenant, circle_id) -> dict:
    circle, _membership = _assert_circle_admin(tenant, circle_id)
    circle, _membership = _lock_and_recheck(circle, tenant, admin=True)
    _end_group_links(circle)
    return {"circle_id": str(circle.id), "group_link": None, "spots_left": spots_left(circle)}


@transaction.atomic
def join_by_group_link(tenant, user, token) -> dict:
    from .services import ensure_neighbor_profile

    circle_id = FriendInvite.objects.filter(token=token, circle__isnull=False).values_list("circle_id", flat=True)
    circle = Circle.objects.select_for_update().filter(id__in=circle_id).first()
    # Read the link under the circle lock: one turned off while we waited is off.
    invite = FriendInvite.objects.filter(token=token, circle=circle).first() if circle else None
    if invite is None:
        raise NotFound("Invite not found.")
    result = {"circle_id": str(circle.id), "circle_name": circle.name, "status": "active"}
    membership = CircleMembership.objects.filter(circle=circle, tenant=tenant).first()
    if membership is not None and membership.status == "active":
        return result
    if not group_link_is_live(invite):
        raise ValidationError("This link has been turned off or has expired. Ask the host for a new one.")
    if access.is_blocked_pair(tenant.id, invite.inviter_id):
        raise NotFound("Invite not found.")  # no-reveal
    # The link is public, so without this a removal would last one click.
    if membership is not None and membership.status == "removed":
        raise PermissionDenied("You can't rejoin this circle with a link. Ask the host to add you.")
    _assert_circle_has_room(circle, tenant)
    ensure_neighbor_profile(tenant, user)
    _add_active_member(circle, tenant, user, role="member")
    # Strangers may be in the room, so the assistant doesn't learn from it unless
    # the person turns that on themselves.
    FriendThreadMembership.objects.filter(thread=_circle_thread(circle), tenant=tenant).update(
        agent_absorb_enabled=False
    )
    FriendInvite.objects.filter(id=invite.id).update(uses=F("uses") + 1)
    return result


@transaction.atomic
def join_circle(tenant, user, invite_code, *, agent_absorb_enabled=None) -> dict:
    code = (invite_code or "").strip()
    circle = Circle.objects.filter(invite_code=code).first()
    if circle is None:
        raise NotFound("Invite code not found.")
    circle = Circle.objects.select_for_update().get(id=circle.id)
    # Decide under the lock: a code regenerated while we waited no longer opens the circle.
    if circle.invite_code != code:
        raise NotFound("Invite code not found.")
    # Built ON edges: a joiner must be an accepted neighbor of a CURRENT host
    # (not the creator, who may have left). A circle with no host yet (older data)
    # can be joined through any active member; the earliest member then becomes host.
    active = CircleMembership.objects.filter(circle=circle, status="active")
    gate_ids = list(active.filter(role="admin").values_list("tenant_id", flat=True)) or list(
        active.values_list("tenant_id", flat=True)
    )
    if not any(access.are_neighbors(tenant, host_id) for host_id in gate_ids):
        raise PermissionDenied("You can only join a circle through a neighbor you're connected with.")
    _assert_circle_has_room(circle, tenant)
    _add_active_member(circle, tenant, user, role="member")
    _ensure_circle_host(circle)
    if agent_absorb_enabled is not None:
        FriendThreadMembership.objects.filter(thread=_circle_thread(circle), tenant=tenant).update(
            agent_absorb_enabled=agent_absorb_enabled
        )
    return {"circle_id": str(circle.id), "status": "active"}


# ── Invitations: a member asks neighbors in, and each one answers ────────────


def _clean_handles(handles) -> list[str]:
    if not isinstance(handles, list | tuple) or not all(isinstance(handle, str) for handle in handles):
        raise ValidationError("Handles must be a list of names.")
    cleaned = list(dict.fromkeys(handle.strip().lower() for handle in handles if handle.strip()))
    if not cleaned:
        raise ValidationError("Choose someone to invite.")
    if len(cleaned) > MAX_CIRCLE_MEMBERS:
        raise ValidationError(f"You can invite up to {MAX_CIRCLE_MEMBERS} people.")
    return cleaned


def _invite(circle, tenant, user, handles, *, is_host) -> list[str]:
    """Ask each neighbor in; all of them or none. Someone who is already in, or already
    has an open invitation, is left as they are and not told twice. Returns the handles
    now waiting for an answer. The caller holds the circle row lock."""
    from . import notifications
    from .services import ensure_neighbor_profile

    handles = _clean_handles(handles)
    profiles = {
        profile.handle: profile
        for profile in NeighborProfile.objects.select_related("tenant", "tenant__user")
        .defer("tenant__cron_jobs_snapshot", "tenant__openclaw_migration")
        .filter(handle__in=handles)
    }
    if len(profiles) != len(handles):
        raise NotFound("No neighbor with that handle.")
    ensure_neighbor_profile(tenant, user)  # so they can see who is asking
    existing = {
        m.tenant_id: m
        for m in CircleMembership.objects.filter(circle=circle, tenant_id__in=[p.tenant_id for p in profiles.values()])
    }
    still_open = set(access.open_circle_invites_qs().filter(circle=circle).values_list("tenant_id", flat=True))
    waiting, asked = [], []
    for handle in handles:
        profile = profiles[handle]
        if not access.are_neighbors(tenant, profile.tenant_id):
            raise PermissionDenied("You can only invite a neighbor you're connected with.")
        membership = existing.get(profile.tenant_id)
        status = membership.status if membership else None
        if status == "active":
            continue
        waiting.append(handle)
        if status == "invited" and profile.tenant_id in still_open:
            continue
        if status == "removed" and not is_host:
            raise PermissionDenied("Only the host can invite someone back after removing them.")
        asked.append((profile, membership))
    taken = CircleMembership.objects.filter(circle=circle, status="active").count() + len(still_open)
    if asked and taken + len(asked) > MAX_CIRCLE_MEMBERS:
        raise ValidationError(f"A circle can have up to {MAX_CIRCLE_MEMBERS} people, counting open invitations.")
    now = timezone.now()
    for profile, membership in asked:
        membership = membership or CircleMembership(circle=circle, tenant=profile.tenant, user=profile.tenant.user)
        membership.status, membership.role = "invited", "member"
        membership.invited_by, membership.invited_at = tenant, now
        membership.save()
    if asked:
        notifications.notify_circle_invites(circle, tenant, [profile.tenant_id for profile, _membership in asked])
    return waiting


@transaction.atomic
def invite_to_circle(tenant, user, circle_id, handles) -> dict:
    """A member asks their own neighbors in. Nobody is in until they say yes."""
    circle, _membership = _assert_circle_member(tenant, circle_id)
    circle, membership = _lock_and_recheck(circle, tenant, admin=False)
    invited = _invite(circle, tenant, user, handles, is_host=membership.role == "admin")
    return {"circle_id": str(circle.id), "invited": invited}


def _locked_invite(tenant, circle_id):
    """(circle, my open invitation or None), read under the circle lock."""
    circle = Circle.objects.select_for_update().filter(id=circle_id).first()
    if circle is None:
        raise NotFound("This invitation isn't open anymore.")
    return circle, access.open_circle_invites_qs().filter(circle=circle, tenant=tenant).first()


@transaction.atomic
def accept_circle_invite(tenant, user, circle_id, *, agent_absorb_enabled=False) -> dict:
    from .services import ensure_neighbor_profile

    circle, invite = _locked_invite(tenant, circle_id)
    result = {"circle_id": str(circle.id), "circle_name": circle.name, "status": "active"}
    if invite is None:
        if CircleMembership.objects.filter(circle=circle, tenant=tenant, status="active").exists():
            return result  # a repeated yes
        raise NotFound("This invitation isn't open anymore.")
    _assert_circle_has_room(circle, tenant)
    ensure_neighbor_profile(tenant, user)
    _add_active_member(circle, tenant, user, role="member")
    _ensure_circle_host(circle)
    # Learning from other people's words starts off, also for someone coming back.
    FriendThreadMembership.objects.filter(thread=_circle_thread(circle), tenant=tenant).update(
        agent_absorb_enabled=bool(agent_absorb_enabled)
    )
    return result


@transaction.atomic
def decline_circle_invite(tenant, circle_id) -> dict:
    """A quiet no. The host's list stops showing them; nobody is told."""
    circle, invite = _locked_invite(tenant, circle_id)
    if invite is not None:
        invite.status = "declined"
        invite.save(update_fields=["status"])
    elif not CircleMembership.objects.filter(circle=circle, tenant=tenant, status="declined").exists():
        raise NotFound("This invitation isn't open anymore.")
    return {"circle_id": str(circle.id), "status": "declined"}


def circle_invites_plan(tenant):
    """My open circle invitations, as the home sends them: the circle's name and size and
    who is asking. Who else is in it stays private until I join."""
    from .services import _iso_z, _profile_public

    invites = access.open_circle_invites_qs().filter(tenant=tenant).select_related("circle").order_by("-invited_at")
    yield [invites]
    profiles = NeighborProfile.objects.filter(tenant_id__in={invite.invited_by_id for invite in invites})
    sizes = (
        CircleMembership.objects.filter(circle_id__in={invite.circle_id for invite in invites}, status="active")
        .values("circle_id")
        .annotate(n=Count("id"))
    )
    yield [profiles, sizes]
    by_tenant = {profile.tenant_id: profile for profile in profiles}
    size = {row["circle_id"]: row["n"] for row in sizes}
    return [
        {
            "circle_id": str(invite.circle_id),
            "name": invite.circle.name,
            "description": invite.circle.description,
            "hue": invite.circle.hue,
            "member_count": size.get(invite.circle_id, 0),
            "invited_by": _profile_public(by_tenant.get(invite.invited_by_id)),
            "created_at": _iso_z(invite.invited_at),
        }
        for invite in invites
    ]


@transaction.atomic
def _depart(circle, tenant, membership, *, purge, new_status):
    membership.status = new_status
    membership.left_at = timezone.now()
    membership.save(update_fields=["status", "left_at"])
    _sync_circle_thread_membership(circle, tenant, tenant.user, active=False)
    # My circle-scoped shares leave the circle instantly (zero residue).
    # Membership is already inactive, so tenant RLS can no longer see these
    # grants. The accessor restricts revocation to this owner and circle.
    with access.backstop_service_context():
        access.revoke_owner_circle_grants(tenant, circle)
    if purge:
        # Default: purge what my agent absorbed FROM this circle. Keep = my choice.
        AbsorbedItem.objects.filter(tenant=tenant, circle=circle, purged_at__isnull=True).update(
            purged_at=timezone.now()
        )


@transaction.atomic
def leave_circle(tenant, circle_id, *, purge=True) -> dict:
    circle, membership = _assert_circle_member(tenant, circle_id)
    Circle.objects.select_for_update().get(id=circle.id)
    membership = CircleMembership.objects.get(id=membership.id)  # re-read under the lock
    if membership.status != "active":
        raise NotFound("No such circle.")
    _depart(circle, tenant, membership, purge=purge, new_status="left")
    _ensure_circle_host(circle)
    return {"circle_id": str(circle.id), "status": "left", "purged": bool(purge)}


@transaction.atomic
def remove_circle_member(tenant, circle_id, handle) -> dict:
    """Admin removes a member by @handle, or takes back an open invitation. Same as leave with a default purge of
    the removed member's circle-scoped absorbed items."""
    circle, _membership = _assert_circle_admin(tenant, circle_id)
    circle, _membership = _lock_and_recheck(circle, tenant, admin=True)
    profile = NeighborProfile.objects.filter(handle=(handle or "").strip().lower()).first()
    if profile is None:
        raise NotFound("No such member.")
    if profile.tenant_id == tenant.id:
        raise ValidationError("Use leave to remove yourself.")
    # Taking back an invitation nobody has answered: they were never in, so nothing to purge.
    if CircleMembership.objects.filter(circle=circle, tenant_id=profile.tenant_id, status="invited").update(
        status="left"
    ):
        return {"circle_id": str(circle.id), "removed": profile.handle}
    target = (
        CircleMembership.objects.select_related("tenant", "tenant__user")
        .defer("tenant__cron_jobs_snapshot", "tenant__openclaw_migration")
        .filter(circle=circle, tenant_id=profile.tenant_id, status="active")
        .first()
    )
    if target is None:
        raise NotFound("No such member.")
    _depart(circle, target.tenant, target, purge=True, new_status="removed")  # removal defaults to purge
    _ensure_circle_host(circle)
    return {"circle_id": str(circle.id), "removed": profile.handle}


def release_tenant_from_circles(tenant) -> None:
    """Account deletion: leave every circle the normal way (under each circle's
    lock) so hosting passes on before the membership rows are deleted.
    Must run inside the caller's transaction."""
    circle_ids = list(
        CircleMembership.objects.filter(tenant=tenant, status="active")
        .order_by("circle_id")
        .values_list("circle_id", flat=True)
    )
    for circle_id in circle_ids:
        circle = Circle.objects.select_for_update().get(id=circle_id)
        membership = CircleMembership.objects.filter(circle=circle, tenant=tenant, status="active").first()
        if membership is None:
            continue
        _depart(circle, tenant, membership, purge=True, new_status="left")
        _ensure_circle_host(circle)


@transaction.atomic
def regenerate_invite_code(tenant, circle_id) -> dict:
    circle, _membership = _assert_circle_admin(tenant, circle_id)
    circle, _membership = _lock_and_recheck(circle, tenant, admin=True)
    circle.invite_code = secrets.token_urlsafe(16)
    circle.save(update_fields=["invite_code"])
    return {"circle_id": str(circle.id), "invite_code": circle.invite_code}


def _uuid_or_none(value):
    import uuid

    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError, AttributeError):
        return None


@transaction.atomic
def report_content(tenant, user, *, target_kind, target_id="", reason="", detail="") -> dict:
    """Reporter-side moderation + support intake. A content report (shared_lesson
    / friend_message) hides the item for the reporter and records it (design §10).
    A ``general`` report has no content id — it's the Settings → Support "Report a
    concern" destination (App Review #3); nothing is hidden, it lands as an open
    support row."""
    if target_kind not in ("shared_lesson", "friend_message", "general", "profile_photo", "project_note"):
        raise ValidationError(
            "target_kind must be shared_lesson, friend_message, profile_photo, project_note, or general."
        )
    is_content = target_kind in ("shared_lesson", "friend_message", "profile_photo", "project_note")
    text = (reason or "").strip()
    if detail:
        text = (text + " — " + str(detail).strip()).strip(" —")
    report = ContentReport(
        reporter_tenant=tenant,
        reporter_user=user,
        target_kind=target_kind,
        reason=text[:280],
        status="hidden" if is_content else "open",
    )
    if target_kind == "project_note":
        from .project_services import _uuid

        grant = access.authorize_mission(tenant, A.REPORT, {"note_id": _uuid(target_id), "user_id": user.id})
        note = access.project_notes_all(grant.goal).only("id").get(pk=grant.target)
        report, _created = ContentReport.objects.get_or_create(
            reporter_tenant=tenant,
            project_note=note,
            defaults={"reporter_user": user, "target_kind": target_kind, "reason": text[:280], "status": "hidden"},
        )
        return {"report_id": str(report.id), "hidden": True}
    if target_kind == "shared_lesson":
        shared_lesson = access.get_shared_lesson(target_id)
        if shared_lesson is None:
            raise NotFound("No such spark.")
        report.shared_lesson = shared_lesson
    elif target_kind == "friend_message":
        message = access.get_friend_message_by_public_id(target_id)
        if message is None:
            raise NotFound("No such message.")
        report.friend_message = message
    elif target_kind == "profile_photo":
        # target_id = the person's profile id (from their photo URL). Only a photo
        # the reporter can actually see can be reported; the report hides it at once.
        profile = access.authorize_mission(tenant, A.PROFILE_PHOTO, {"profile_id": _uuid_or_none(target_id)})
        if profile.tenant_id == tenant.id:
            raise NotFound("No such photo.")
        report.photo_profile = profile
    report.save()
    # A report must tombstone the reporter's ledger rows for the same source, so
    # every AbsorbedItem reader agrees with the source-level hide (same intent as
    # a block's purge). Only this reporter's rows move; the other party's stay.
    if target_kind == "shared_lesson":
        AbsorbedItem.objects.filter(
            tenant=tenant,
            source_kind=AbsorbedItem.SourceKind.SHARED_LESSON,
            source_id=shared_lesson.id,
            purged_at__isnull=True,
        ).update(purged_at=timezone.now())
    elif target_kind == "friend_message":
        AbsorbedItem.objects.filter(
            tenant=tenant,
            source_kind=AbsorbedItem.SourceKind.FRIEND_MESSAGE,
            source_id=message.public_id,
            purged_at__isnull=True,
        ).update(purged_at=timezone.now())
    return {"report_id": str(report.id), "hidden": is_content}
