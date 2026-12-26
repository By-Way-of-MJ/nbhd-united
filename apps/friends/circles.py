"""Circles (groups) service layer (design §2.11).

A Circle is a named set of accepted neighbors, built ON edges: you join only via
an invite code OR by being added by a member you're already neighbors with.
Membership IS the consent grant inside a Circle. Leaving/removal is honest —
your circle-scoped shares are revoked and your circle-scoped absorbed items are
purged (default) or kept (your explicit choice). None of Circle /
CircleMembership / ContentReport is chokepoint-confined (only SharedGoal is among
the four), so this module uses their managers freely; cross-tenant SharedLesson /
LessonShareGrant / FriendMessage access still routes through apps.friends.access.
"""

from __future__ import annotations

import secrets

from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError

from . import access
from .mission_actions import MissionAction as A
from .models import (
    AbsorbedItem,
    Circle,
    CircleMembership,
    ContentReport,
    Friendship,
    FriendThread,
    FriendThreadMembership,
    NeighborProfile,
)

MAX_CIRCLES_PER_TENANT = 8
MAX_CIRCLE_MEMBERS = 50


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
            thread=thread, tenant=tenant, defaults={"user": user}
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
def create_circle(tenant, user, *, name, description="", hue=210, agent_absorb_enabled=True) -> Circle:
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
    return circle


def list_circles(tenant) -> list[dict]:
    memberships = CircleMembership.objects.filter(tenant=tenant, status="active").select_related("circle")
    out: list[dict] = []
    for membership in memberships:
        circle = membership.circle
        out.append(
            {
                "circle_id": str(circle.id),
                "name": circle.name,
                "hue": circle.hue,
                "member_count": CircleMembership.objects.filter(circle=circle, status="active").count(),
                "my_role": membership.role,
                "invite_code": circle.invite_code if membership.role == "admin" else None,
            }
        )
    return out


def get_circle_detail(tenant, circle_id) -> dict:
    circle, membership = _assert_circle_member(tenant, circle_id)
    blocked_by_me_ids = set()
    for requester_id, addressee_id in Friendship.objects.filter(
        blocked_by=tenant, status=Friendship.Status.BLOCKED
    ).values_list("requester_id", "addressee_id"):
        blocked_by_me_ids.add(addressee_id if requester_id == tenant.id else requester_id)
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
        "invite_code": circle.invite_code if membership.role == "admin" else None,
    }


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


@transaction.atomic
def add_circle_member(tenant, user, circle_id, handle) -> dict:
    """A member waves a neighbor into the circle — the target must be an accepted
    neighbor of the adder (built on edges)."""
    circle, _membership = _assert_circle_member(tenant, circle_id)
    circle, _membership = _lock_and_recheck(circle, tenant, admin=False)
    profile = (
        NeighborProfile.objects.select_related("tenant", "tenant__user")
        .defer("tenant__cron_jobs_snapshot", "tenant__openclaw_migration")
        .filter(handle=(handle or "").strip().lower())
        .first()
    )
    if profile is None:
        raise NotFound("No neighbor with that handle.")
    if not access.are_neighbors(tenant, profile.tenant_id):
        raise PermissionDenied("You can only add a neighbor you're connected with.")
    _assert_circle_has_room(circle, profile.tenant)
    _add_active_member(circle, profile.tenant, profile.tenant.user, role="member")
    _ensure_circle_host(circle)
    return {"circle_id": str(circle.id), "added": profile.handle}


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
    """Admin removes a member by @handle. Same as leave with a default purge of
    the removed member's circle-scoped absorbed items."""
    circle, _membership = _assert_circle_admin(tenant, circle_id)
    circle, _membership = _lock_and_recheck(circle, tenant, admin=True)
    profile = NeighborProfile.objects.filter(handle=(handle or "").strip().lower()).first()
    if profile is None:
        raise NotFound("No such member.")
    if profile.tenant_id == tenant.id:
        raise ValidationError("Use leave to remove yourself.")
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
        # The row lock makes a delete and a report wait for each other.
        message = access.reportable_message(tenant, target_id)
        if message.thread.kind == FriendThread.Kind.PROJECT:
            if message.sender_tenant_id == tenant.id:
                raise NotFound("No such message.")
            existing = ContentReport.objects.filter(reporter_tenant=tenant, friend_message=message).first()
            if existing is not None:
                return {"report_id": str(existing.id), "hidden": True}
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
