"""The single audited cross-tenant accessor for the Neighborhood layer.

EVERY cross-tenant read in the whole feature — console, runtime, wormhole,
chat, Missions — routes through these functions. Nothing else hand-rolls a
cross-tenant query. The architectural CI test
:mod:`apps.friends.test_access_chokepoint` fails the build if any friends
module (or a friends runtime view) touches the cross-tenant model managers
``SharedLesson`` / ``FriendMessage`` / ``SharedGoal`` / ``LessonShareGrant``
``.objects`` outside this file, or references ``Lesson.objects`` anywhere
under ``apps/friends/``.

The Python filters in this module are the primary cross-tenant boundary.
Production also enforces FORCE ROW LEVEL SECURITY as app_user through a
transaction pooler. Request context and protected queries must share a
transaction; trusted background work uses backstop_service_context below.
Run ``manage.py check_friends_rls`` to inspect the connected role and policies.

Addressing is always by opaque ``friendship_id`` / ``thread_id`` /
``circle_id``, never a client-supplied ``tenant_id`` — those ids exist only
if the relationship exists, and the accessor *still* re-verifies the caller is
a party (IDOR defeated by construction, design §4.5).
"""

from __future__ import annotations

import contextlib
import logging
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connection, transaction
from django.db.models import (
    BigIntegerField,
    Case,
    Count,
    Exists,
    F,
    IntegerField,
    Max,
    OuterRef,
    Prefetch,
    Q,
    QuerySet,
    Subquery,
    Value,
    When,
    Window,
)
from django.db.models.functions import Coalesce, RowNumber
from django.utils import timezone
from rest_framework.exceptions import NotFound
from rest_framework.exceptions import PermissionDenied as Forbidden
from rest_framework.exceptions import ValidationError as BadRequest

from apps.common.db_batch import ReadPlan, RowCount, fetch_together, planned, run_together
from apps.tenants.models import Tenant

from .mission_actions import (
    CHAT_ACTIONS,
    FINISHED_ACTIONS,
    MIXED_ACTIONS,
    OWNER_ACTIONS,
    PROJECT_READS,
    STEP_ACTIONS,
    TASK_ACTIONS,
)
from .mission_actions import MissionAction as A
from .models import (
    CircleMembership,
    ContentReport,
    FriendMessage,
    Friendship,
    FriendThread,
    FriendThreadMembership,
    LessonShareGrant,
    NeighborPhoto,
    NeighborProfile,
    SharedGoal,
    SharedGoalMembership,
    SharedGoalUpdate,
    SharedLesson,
    SkyMembership,
    WormholeVisit,
    compute_pair_key,
)
from .project_permissions import (
    can_cancel_invite,
    can_edit_milestone,
    can_edit_project,
    can_edit_step,
    can_remove_member,
)
from .public_contracts import ASSIGNMENT_FIELDS, EDGE_FIELDS, MILESTONE_COLUMNS, STEP_COLUMNS

logger = logging.getLogger(__name__)

# Allowlist: a new thread kind stays private from the assistant until added here on purpose.
ASSISTANT_THREAD_KINDS = (FriendThread.Kind.DIRECT, FriendThread.Kind.CIRCLE)


def _tenant_id(value):
    """Accept either a ``Tenant`` instance or a raw id and return the id."""
    return getattr(value, "id", value)


@contextlib.contextmanager
def backstop_service_context():
    """Mark this connection ``app.service_role`` for the duration, for trusted
    server-side background work that reads the friends cross-tenant tables
    OUTSIDE a tenant request (the scrub / position-refresh QStash tasks, the
    envelope USER.md push thread, the friend-chat push thread). Under the PR8
    FORCE-RLS policies those tables fail closed on an unset GUC, so without this
    a background read would see zero rows and the feature would break.

    Opens a transaction (a savepoint when nested) before reading or setting
    the transaction-local service flag. On exit it restores ONLY service_role,
    never tenant_id/user_id. Rollback restores it on errors. Keep slow external
    work outside this scope. A no-op when FRIENDS_DB_BACKSTOP is off."""
    if not getattr(settings, "FRIENDS_DB_BACKSTOP", True):
        yield
        return
    # Read the previous value only AFTER pinning a backend. A nested atomic
    # savepoint also restores SET LOCAL on rollback, including database errors.
    with transaction.atomic():
        with connection.cursor() as cur:
            cur.execute("SELECT current_setting('app.service_role', true)")
            previous = cur.fetchone()[0] or ""
            cur.execute("SELECT set_config('app.service_role', 'true', true)")
        yield
        # On an exception, atomic rolls back the GUC with the savepoint. Never
        # issue restoration SQL on a broken transaction or mask the exception.
        if not connection.needs_rollback:
            with connection.cursor() as cur:
                cur.execute("SELECT set_config('app.service_role', %s, true)", [previous])


def are_neighbors(a: Tenant, b: Tenant) -> bool:
    """True iff an ``accepted`` Friendship exists for the pair AND no
    ``blocked`` row exists either direction.

    Direct edge ONLY — never transitive (no friend-of-friend). A ``blocked``
    edge supersedes ``accepted`` and makes this False. Self-pairs, missing
    edges, and pending/declined/revoked edges are all False. Never raises.

    ``pair_key`` is DB-unique, so there is at most one row per pair: when a
    side blocks, its ``status`` flips to ``blocked`` (not ``accepted``), so a
    single ``status == accepted`` check inherently excludes blocked in either
    direction.
    """
    if a is None or b is None:
        return False
    a_id, b_id = _tenant_id(a), _tenant_id(b)
    if a_id == b_id:
        return False
    edge = Friendship.objects.filter(pair_key=compute_pair_key(a_id, b_id)).first()
    if edge is None:
        return False
    return edge.status == Friendship.Status.ACCEPTED


def assert_neighbors(viewer_tenant, friendship_id) -> Friendship:
    """Return the ``accepted`` Friendship the viewer is a party to, or raise
    ``PermissionDenied``.

    Direct edge ONLY — never transitive. ``blocked`` (and any non-``accepted``)
    edge denies. This is the IDOR backstop: swapping in a stranger's
    ``friendship_id`` resolves a real row but fails the party check.
    """
    viewer_id = _tenant_id(viewer_tenant)
    try:
        edge = Friendship.objects.get(id=friendship_id)
    except (Friendship.DoesNotExist, ValueError, ValidationError) as exc:
        raise PermissionDenied("No such friendship") from exc
    if viewer_id not in (edge.requester_id, edge.addressee_id):
        raise PermissionDenied("Not a party to this friendship")
    if edge.status != Friendship.Status.ACCEPTED:
        raise PermissionDenied("Friendship is not active")
    return edge


def blocked_counterpart_ids(viewer_tenant, *, as_subquery=False) -> set | QuerySet:
    """Tenant ids the viewer has a ``blocked`` edge with, EITHER direction (they
    blocked the viewer, or the viewer blocked them). Inside a shared Circle these
    counterparts are quietly hidden both ways (PR10) — no ejection, no reveal.
    Use the lazy form for SQL exclusions so the block and content are read in
    the same statement, before aggregation, ranking or pagination."""
    vid = _tenant_id(viewer_tenant)
    ids = Friendship.objects.filter(
        Q(requester_id=vid) | Q(addressee_id=vid), status=Friendship.Status.BLOCKED
    ).values_list(Case(When(requester_id=vid, then="addressee_id"), default="requester_id"), flat=True)
    return ids if as_subquery else set(ids)


def _is_blocked_pair(a_id, b_id) -> bool:
    """True iff a ``blocked`` edge exists between the two tenants (either who)."""
    edge = Friendship.objects.filter(pair_key=compute_pair_key(a_id, b_id)).first()
    return edge is not None and edge.status == Friendship.Status.BLOCKED


def shared_star_qs(viewer_tenant, owner_tenant):
    """``SharedLesson`` rows of ``owner_tenant`` visible to ``viewer_tenant``.

    Visibility = an ACTIVE ``LessonShareGrant`` exists whose ``friendship`` is
    the accepted edge between the two tenants, OR whose ``circle`` is one both
    are members of — AND ``scrub_status='ready'``. Returns an EMPTY queryset
    when no edge exists — it never raises into a data leak. This is the ONLY
    code in the whole feature permitted to omit a ``tenant=`` filter, because
    it substitutes the edge/grant check for that filter; everywhere else,
    dropping ``tenant=`` is a leak.

    Reads touch ONLY ``SharedLesson`` (ready) — never ``Lesson``,
    ``LessonConnection``, ``StarJournalEntry``, ``Document``, or ``journal``.

    PR7: friendship-grant OR circle-grant (a circle both are ACTIVE members of).
    Reporter-side hidden items (a ContentReport by the viewer) are excluded.
    """
    viewer_id, owner_id = _tenant_id(viewer_tenant), _tenant_id(owner_tenant)
    if viewer_id == owner_id:
        return SharedLesson.objects.none()
    # PR10: a blocked pair sees nothing of each other's, even via a shared Circle
    # (the friendship arm already requires ACCEPTED; this closes the circle arm).
    if _is_blocked_pair(viewer_id, owner_id):
        return SharedLesson.objects.none()

    audience = Q()
    edge = Friendship.objects.filter(
        pair_key=compute_pair_key(viewer_id, owner_id),
        status=Friendship.Status.ACCEPTED,
    ).first()
    if edge is not None:
        audience |= Q(grants__friendship=edge, grants__status=LessonShareGrant.Status.ACTIVE)
    shared_circle_ids = _shared_active_circle_ids(viewer_id, owner_id)
    if shared_circle_ids:
        audience |= Q(grants__circle_id__in=shared_circle_ids, grants__status=LessonShareGrant.Status.ACTIVE)
    if not audience:  # no accepted edge and no shared circle → no visibility
        return SharedLesson.objects.none()

    return (
        SharedLesson.objects.filter(Q(owner_tenant_id=owner_id, scrub_status=SharedLesson.ScrubStatus.READY) & audience)
        .exclude(id__in=_reported_shared_lesson_ids(viewer_id))
        .distinct()
    )


def _shared_active_circle_ids(viewer_id, owner_id) -> list:
    """Circles BOTH tenants are ACTIVE members of (the §2.5 circle visibility rule)."""
    viewer_circles = set(
        CircleMembership.objects.filter(tenant_id=viewer_id, status="active").values_list("circle_id", flat=True)
    )
    if not viewer_circles:
        return []
    return list(
        CircleMembership.objects.filter(tenant_id=owner_id, status="active", circle_id__in=viewer_circles).values_list(
            "circle_id", flat=True
        )
    )


def _reported_shared_lesson_ids(viewer_id) -> QuerySet:
    """SharedLesson ids the viewer has reported (reporter-side hide, design §10)."""
    return ContentReport.objects.filter(
        reporter_tenant_id=viewer_id, status="hidden", shared_lesson__isnull=False
    ).values_list("shared_lesson_id", flat=True)


def spark_counts_by_owner(viewer_tenant) -> dict:
    """``{owner_tenant_id: n}`` — how many READY snapshots each of the viewer's
    neighbors has shared visible to them (friendship OR shared-circle grant), in
    ONE grouped query (no per-neighbor N+1 for the home BFF). A badge count; it
    doesn't subtract the viewer's own reports (negligible for a badge)."""
    return run_together(spark_counts_plan(viewer_tenant, accepted_edges_qs(viewer_tenant)))[0]


def spark_counts_plan(viewer_tenant, edges) -> ReadPlan:
    """:func:`spark_counts_by_owner` as a read plan over the viewer's accepted ``edges``."""
    circle_ids = _active_circle_ids_qs(viewer_tenant)
    yield [edges, circle_ids]
    audience = Q()
    if edges:
        audience |= Q(grants__friendship_id__in=[edge.id for edge in edges])
    if circle_ids:
        audience |= Q(grants__circle_id__in=list(circle_ids))
    if not audience:
        return {}
    rows = (
        SharedLesson.objects.filter(
            Q(scrub_status=SharedLesson.ScrubStatus.READY, grants__status=LessonShareGrant.Status.ACTIVE) & audience
        )
        .values("owner_tenant_id")
        .annotate(n=Count("id", distinct=True))
    )
    yield [rows]
    return {row["owner_tenant_id"]: row["n"] for row in rows}


def accepted_edges_qs(viewer_tenant) -> QuerySet[Friendship]:
    """The viewer's accepted friendships, either direction."""
    viewer_id = _tenant_id(viewer_tenant)
    return Friendship.objects.filter(
        Q(requester_id=viewer_id) | Q(addressee_id=viewer_id), status=Friendship.Status.ACCEPTED
    )


def direct_thread_state(viewer_tenant) -> dict:
    """``{other_party_tenant_id: {"thread_id": str, "has_unread": bool}}`` for the
    viewer's 1:1 threads. One query — unread is an ``Exists`` subquery (a message
    newer than the viewer's read cursor, not sent by the viewer)."""
    return run_together(direct_thread_state_plan(viewer_tenant))[0]


def direct_thread_state_plan(viewer_tenant) -> ReadPlan:
    """:func:`direct_thread_state` as a read plan."""
    viewer_id = _tenant_id(viewer_tenant)
    unread_subq = (
        FriendMessage.objects.filter(
            thread=OuterRef("thread"), deleted_at__isnull=True, seq__gt=OuterRef("last_read_seq")
        )
        .exclude(sender_tenant_id=viewer_id)
        .exclude(seq__in=_reported_message_seqs(viewer_id))
        .values("pk")
    )
    memberships = (
        FriendThreadMembership.objects.filter(
            tenant_id=viewer_id, left_at__isnull=True, thread__kind=FriendThread.Kind.DIRECT
        )
        .select_related("thread", "thread__friendship")
        .annotate(has_unread=Exists(unread_subq))
    )
    yield [memberships]
    out: dict = {}
    for membership in memberships:
        other = _thread_other_party_id(membership.thread, viewer_id)
        if other is not None:
            out[other] = {"thread_id": str(membership.thread_id), "has_unread": bool(membership.has_unread)}
    return out


def assert_can_write(viewer_tenant, target_tenant, *, allow_hibernated: bool = True) -> Tenant:
    """Gate a cross-tenant write (chat delivery, Mission nudge) from
    ``viewer_tenant`` into ``target_tenant``. Returns the target ``Tenant``.

    Requires an accepted (non-blocked) edge between the two (a shared Circle
    lands with PR7). Then gates on the target's lifecycle:

    * target ``SUSPENDED`` → raise ``PermissionDenied`` (store-only; never
      touch a lapsed tenant's container).
    * target ``HIBERNATED`` (``status=active`` with ``hibernated_at`` set) →
      allowed when ``allow_hibernated`` (default True); the caller decides
      whether to wake.
    """
    if not are_neighbors(viewer_tenant, target_tenant):
        raise PermissionDenied("Not neighbors — cross-tenant write forbidden")
    target = target_tenant if isinstance(target_tenant, Tenant) else Tenant.objects.get(id=_tenant_id(target_tenant))
    if target.status == Tenant.Status.SUSPENDED:
        raise PermissionDenied("Target tenant is suspended (store-only, no container touch)")
    if not allow_hibernated and target.hibernated_at is not None:
        raise PermissionDenied("Target tenant is hibernated and waking is not allowed here")
    return target


# ── SharedLesson + LessonShareGrant data layer ────────────────────────────────
#
# The chokepoint (test_access_chokepoint) forbids ``SharedLesson`` /
# ``LessonShareGrant`` ``.objects`` in every friends module EXCEPT this one, so
# the share pipeline's reads AND writes to those two models all funnel here.
# services.py / scrub.py / views.py call these; they never touch the managers
# directly. (``Lesson`` is still never touched here — snapshots reach the owner's
# lesson via the ``source_lesson`` FK on a SharedLesson instance.)


def get_shared_lesson(shared_lesson_id) -> SharedLesson | None:
    try:
        return SharedLesson.objects.select_related("source_lesson", "owner_tenant").get(id=shared_lesson_id)
    except (SharedLesson.DoesNotExist, ValueError, ValidationError):
        return None


def get_shared_lesson_for_lesson(lesson) -> SharedLesson | None:
    return SharedLesson.objects.filter(source_lesson=lesson).select_related("source_lesson").first()


def get_shared_lesson_by_lesson_id(lesson_id, owner_tenant) -> SharedLesson | None:
    """The owner's SharedLesson for a lesson id — owner-scoped, so a foreign
    lesson_id resolves to None (never a cross-tenant read).

    Read under the service context. This is the OWNER reading their OWN frozen
    snapshot, and the explicit ``owner_tenant_id`` filter below is the real
    security boundary. Leaving this read to depend on the per-connection
    ``app.tenant_id`` RLS GUC made the owner's own row fail-close to ``None``
    whenever that GUC was momentarily unset on a pooled / reconnected connection
    (e.g. one the scrub task had just borrowed under its own
    ``backstop_service_context``) — surfacing as a spurious 404 on
    ``shares/preview`` mid-scrub while the row was present the whole time. The
    service role removes that fragility without widening exposure: the owner
    filter still scopes the result to the caller's own snapshot."""
    try:
        with backstop_service_context():
            return (
                SharedLesson.objects.filter(source_lesson_id=lesson_id, owner_tenant_id=_tenant_id(owner_tenant))
                .select_related("source_lesson")
                .first()
            )
    except (ValueError, ValidationError):
        return None


def own_snapshots_qs(owner_tenant, lesson_ids) -> QuerySet[SharedLesson]:
    """The owner's OWN snapshots for several lessons (owner-scoped, so a foreign
    lesson id matches nothing). Read it inside the owner's tenant context, e.g.
    ``fetch_together(..., as_tenant=owner_tenant)``: the table is FORCE RLS and the
    context must share the read's transaction (see get_shared_lesson_by_lesson_id)."""
    return SharedLesson.objects.filter(source_lesson_id__in=lesson_ids, owner_tenant_id=_tenant_id(owner_tenant))


def ensure_shared_lesson(lesson, owner_tenant) -> tuple[SharedLesson, bool]:
    """Get-or-create the frozen snapshot for a lesson (OneToOne, pending scrub).
    Returns ``(shared_lesson, created)``.

    Race-safe: a rapid double-share of the same lesson (an iOS double-submit)
    has exactly one request win the ``source_lesson`` OneToOne insert; every
    loser catches the unique violation and returns the winner's row with
    ``created=False`` — never a 500 (prod 2026-07-11, the user's first real
    spark). The loser re-fetches under the service context so an RLS GUC flicker
    on a pooled / reconnected connection can't fail-close the read to a spurious
    miss and re-raise the violation (mirrors :func:`get_shared_lesson_by_lesson_id`;
    this is why the stdlib ``get_or_create`` — whose re-get rides the request
    connection — 500'd instead of self-healing)."""
    from django.db import IntegrityError, transaction

    try:
        return SharedLesson.objects.get(source_lesson=lesson), False
    except SharedLesson.DoesNotExist:
        pass
    try:
        with transaction.atomic():
            return SharedLesson.objects.create(source_lesson=lesson, owner_tenant=owner_tenant), True
    except IntegrityError:
        winner = get_shared_lesson_by_lesson_id(lesson.id, owner_tenant)
        if winner is None:
            raise
        return winner, False


def mark_scrub_pending(shared_lesson) -> None:
    SharedLesson.objects.filter(id=shared_lesson.id).update(
        scrub_status=SharedLesson.ScrubStatus.PENDING, scrub_error=""
    )


def mark_scrub_publish_failed(shared_lesson_id) -> None:
    """Make a failed commit-time enqueue retryable without undoing a worker result."""
    with backstop_service_context():
        SharedLesson.objects.filter(id=shared_lesson_id, scrub_status=SharedLesson.ScrubStatus.PENDING).update(
            scrub_status=SharedLesson.ScrubStatus.FAILED,
            scrub_error="Scrub publication failed; retry sharing to enqueue again.",
        )


class ScrubTerminalWriteError(RuntimeError):
    """A scrub terminal state could not be persisted to its existing row."""


def _update_scrub_terminal(shared_lesson_id, **fields) -> None:
    """UPDATE an existing scrub row under a transaction-bound service GUC.

    Supavisor transaction pooling can hand a long-running scrub a backend that
    does not carry the session-scoped service GUC set at task entry. Re-assert
    it inside the same transaction as the UPDATE so FORCE RLS cannot turn an
    existing row into a false miss. A false miss is retried once, then raised
    loudly; queryset UPDATE never falls back to INSERT with the existing UUID.
    """
    from apps.tenants.middleware import set_rls_context

    with transaction.atomic(), backstop_service_context():
        for _attempt in range(2):
            set_rls_context(service_role=True)
            updated = SharedLesson.objects.filter(id=shared_lesson_id).update(**fields)
            if updated == 1:
                return
    raise ScrubTerminalWriteError(
        f"Scrub terminal write matched no SharedLesson row after RLS re-assertion and retry: "
        f"shared_lesson_id={shared_lesson_id}"
    )


def save_scrub_ready(shared_lesson, **fields) -> None:
    """Persist a successful, verified scrub → status=ready."""
    values = {
        **fields,
        "scrub_status": SharedLesson.ScrubStatus.READY,
        "scrub_error": "",
        "scrubbed_at": timezone.now(),
        "updated_at": timezone.now(),
    }
    _update_scrub_terminal(shared_lesson.id, **values)
    for key, value in values.items():
        setattr(shared_lesson, key, value)


def save_scrub_failed(shared_lesson, error: str) -> None:
    """Fail-closed: never publishable, records why."""
    values = {
        "scrub_status": SharedLesson.ScrubStatus.FAILED,
        "scrub_error": (error or "")[:2000],
        "scrubbed_at": None,
        "updated_at": timezone.now(),
    }
    _update_scrub_terminal(shared_lesson.id, **values)
    for key, value in values.items():
        setattr(shared_lesson, key, value)


def create_grant(shared_lesson, friendship=None, circle=None, granted_by=None) -> LessonShareGrant:
    """Idempotent ACTIVE grant — the freeze+publish step. Exactly one audience:
    a friendship (1:1) XOR a circle. Re-activates a previously-revoked grant
    rather than duplicating."""
    lookup = {"shared_lesson": shared_lesson}
    if circle is not None:
        lookup["circle"] = circle
    else:
        lookup["friendship"] = friendship
    grant, created = LessonShareGrant.objects.get_or_create(
        **lookup, defaults={"granted_by": granted_by, "status": LessonShareGrant.Status.ACTIVE}
    )
    if not created and grant.status != LessonShareGrant.Status.ACTIVE:
        grant.status = LessonShareGrant.Status.ACTIVE
        grant.revoked_at = None
        grant.granted_by = granted_by
        grant.save(update_fields=["status", "revoked_at", "granted_by"])
    return grant


def my_active_circle_ids(tenant) -> list:
    return list(_active_circle_ids_qs(tenant))


def _active_circle_ids_qs(tenant) -> QuerySet:
    return CircleMembership.objects.filter(tenant_id=_tenant_id(tenant), status="active").values_list(
        "circle_id", flat=True
    )


def revoke_owner_circle_grants(owner_tenant, circle) -> None:
    """On leave/remove: revoke the departing member's OWN grants scoped to this
    circle (their shared snapshots leave the circle instantly), deleting any
    snapshot left with no remaining active grants."""
    owner_id = _tenant_id(owner_tenant)
    grants = list(
        LessonShareGrant.objects.filter(
            circle=circle, status=LessonShareGrant.Status.ACTIVE, shared_lesson__owner_tenant_id=owner_id
        ).select_related("shared_lesson")
    )
    for grant in grants:
        grant.status = LessonShareGrant.Status.REVOKED
        grant.revoked_at = timezone.now()
        grant.save(update_fields=["status", "revoked_at"])
    for grant in grants:
        delete_shared_lesson_if_orphaned(grant.shared_lesson)


def get_grant(grant_id) -> LessonShareGrant | None:
    try:
        return LessonShareGrant.objects.select_related("shared_lesson", "shared_lesson__owner_tenant").get(id=grant_id)
    except (LessonShareGrant.DoesNotExist, ValueError, ValidationError):
        return None


def revoke_grant(grant: LessonShareGrant) -> None:
    """Revoke one grant → access dies instantly (read-through). Deletes the
    SharedLesson snapshot when it has no remaining active grants (zero residue)."""
    if grant.status == LessonShareGrant.Status.ACTIVE:
        grant.status = LessonShareGrant.Status.REVOKED
        grant.revoked_at = timezone.now()
        grant.save(update_fields=["status", "revoked_at"])
    delete_shared_lesson_if_orphaned(grant.shared_lesson)


def delete_shared_lesson_if_orphaned(shared_lesson) -> None:
    # Callers authorize the owner first. Departed audiences can hide grants
    # from that owner; both the orphan decision and cascade must see them all.
    with backstop_service_context():
        if not LessonShareGrant.objects.filter(
            shared_lesson=shared_lesson, status=LessonShareGrant.Status.ACTIVE
        ).exists():
            SharedLesson.objects.filter(id=shared_lesson.id).delete()


# ── Wormholes & warp (PR3) ────────────────────────────────────────────────────
#
# A wormhole is a DERIVED query — one gate per accepted neighbor with ≥1 active +
# ready grant TO the viewer — never a materialized table. The grant/SharedLesson
# reads all live here (chokepoint); the tiny WormholeVisit watermark is per-viewer
# own data, so it's read here only to compute "new since last visit".


def other_party_id(edge: Friendship, viewer_tenant) -> str:
    """The tenant id of the OTHER party on an edge, from the viewer's side."""
    viewer_id = _tenant_id(viewer_tenant)
    return edge.addressee_id if edge.requester_id == viewer_id else edge.requester_id


def wormhole_targets(viewer_tenant) -> list[dict]:
    """One entry per accepted neighbor with ≥1 active+ready grant TO the viewer.

    Returns ``[{friendship, owner_id, spark_count, new_since_last_visit}]``.
    ``spark_count`` counts the OTHER party's shares visible to the viewer (a
    grant on the accepted edge whose snapshot is owned by the neighbor and
    ``scrub_status='ready'``) — never the viewer's own shares to that neighbor.
    ``new_since_last_visit`` counts those grants created after the viewer's
    ``WormholeVisit`` watermark (all grants when there's no watermark yet).
    Neighbors with zero ready grants are omitted (no gate).
    """
    viewer_id = _tenant_id(viewer_tenant)
    edges = Friendship.objects.filter(
        Q(requester_id=viewer_id) | Q(addressee_id=viewer_id),
        status=Friendship.Status.ACCEPTED,
    )
    watermarks = {v.friendship_id: v.last_visited_at for v in WormholeVisit.objects.filter(viewer_tenant_id=viewer_id)}
    out: list[dict] = []
    for edge in edges:
        owner_id = other_party_id(edge, viewer_id)
        grants = LessonShareGrant.objects.filter(
            friendship=edge,
            status=LessonShareGrant.Status.ACTIVE,
            shared_lesson__owner_tenant_id=owner_id,
            shared_lesson__scrub_status=SharedLesson.ScrubStatus.READY,
        )
        spark_count = grants.count()
        if spark_count == 0:
            continue
        last = watermarks.get(edge.id)
        new_since = grants.filter(created_at__gt=last).count() if last else spark_count
        out.append(
            {
                "friendship": edge,
                "owner_id": owner_id,
                "spark_count": spark_count,
                "new_since_last_visit": new_since,
            }
        )
    return out


def upsert_wormhole_visit(viewer_tenant, friendship) -> WormholeVisit:
    """Advance the viewer's watermark for a friendship to now (idempotent upsert
    on the ``(viewer_tenant, friendship)`` unique constraint)."""
    visit, _created = WormholeVisit.objects.update_or_create(
        viewer_tenant_id=_tenant_id(viewer_tenant),
        friendship=friendship,
        defaults={"last_visited_at": timezone.now()},
    )
    return visit


def refresh_shared_positions_for_owner(owner_tenant) -> int:
    """Copy-forward each ready SharedLesson's SOURCE lesson coords onto the frozen
    snapshot — COORDS ONLY, no new PII crosses (design §8 geometry freshness).

    Reads the owner's own lesson coords via the ``source_lesson`` FK (never
    ``Lesson.objects`` — the chokepoint forbids the raw corpus under
    apps/friends). Writes only ``position_x`` / ``position_y`` back onto the
    snapshot; ``redacted_text`` / tags / ``star_stage`` stay frozen at their
    scrubbed values. Returns the number of snapshots whose coords moved.
    """
    owner_id = _tenant_id(owner_tenant)
    snaps = SharedLesson.objects.filter(
        owner_tenant_id=owner_id, scrub_status=SharedLesson.ScrubStatus.READY
    ).select_related("source_lesson")
    updates = []
    for snap in snaps:
        src = snap.source_lesson
        if src is None:
            continue
        if snap.position_x != src.position_x or snap.position_y != src.position_y:
            snap.position_x = src.position_x
            snap.position_y = src.position_y
            updates.append(snap)
    if updates:
        SharedLesson.objects.bulk_update(updates, ["position_x", "position_y"])
    return len(updates)


def _owner_handle(owner_id) -> str | None:
    profile = NeighborProfile.objects.filter(tenant_id=owner_id).only("handle").first()
    return profile.handle if profile else None


def adopt_shared_lesson(viewer_tenant, viewer_user, shared_lesson_id):
    """SOUVENIR — "bring a spark home" (design §8). Create a PENDING ``Lesson`` in
    the VIEWER'S OWN tenant from a neighbor's frozen, scrubbed snapshot.

    ⚠️ This is the ONE legitimate ``Lesson`` WRITE in any friends path, and it
    writes ONLY the viewer's own tenant — NEVER the owner's. It goes through the
    viewer's reverse relation ``viewer_tenant.lessons`` (tenant-scoped by
    construction) and NOT ``Lesson.objects``, so the chokepoint's "no raw Lesson
    corpus under apps/friends" rule stays intact and meaningful: that rule guards
    cross-tenant READS of raw names; this is a scoped WRITE of already-neutralized
    text into the reader's own galaxy, entering their normal pending-approve gate.

    Idempotent per ``(viewer, shared_lesson)`` via a ``source_ref`` lookup over
    the viewer's LIVE copies (pending/approved) — a repeated adopt returns the
    existing lesson, never a duplicate. A DISMISSED copy does not block:
    dismissing a souvenir means "not now", and the spark is still sitting in the
    friend's galaxy inviting adoption — re-adopt mints a fresh pending lesson
    (otherwise the "added to your pending stars" toast would lie).

    Returns ``(lesson, created)``. Raises:
      * ``ValueError('own_snapshot')`` if the viewer IS the snapshot's owner (→ 400).
      * ``PermissionDenied`` if the viewer has no active+ready grant (→ 403).
    """
    snapshot = get_shared_lesson(shared_lesson_id)
    if snapshot is None:
        raise PermissionDenied("No such shared spark")
    owner_id = snapshot.owner_tenant_id
    viewer_id = _tenant_id(viewer_tenant)
    if owner_id == viewer_id:
        raise ValueError("own_snapshot")
    # Accessor gate: the viewer must actually be able to SEE this snapshot — an
    # active grant on the accepted edge + a ready scrub. shared_star_qs is the
    # single audited visibility check; a non-neighbor / revoked / failed snapshot
    # yields an empty queryset and this denies.
    if not shared_star_qs(viewer_tenant, owner_id).filter(id=snapshot.id).exists():
        raise PermissionDenied("This spark isn't shared with you")

    source_ref = f"shared_lesson:{snapshot.id}"
    existing = (
        viewer_tenant.lessons.filter(source_ref=source_ref).exclude(status="dismissed").order_by("created_at").first()
    )
    if existing is not None:
        return existing, False

    handle = _owner_handle(owner_id)
    attribution = (
        f"Brought home from your Neighborhood — via @{handle}" if handle else "Brought home from your Neighborhood"
    )
    lesson = viewer_tenant.lessons.create(
        text=snapshot.redacted_text or "",
        context=attribution,
        tags=list(snapshot.tags or []),
        source_type="shared",
        source_ref=source_ref,
        status="pending",
        star_stage="proto",
    )
    return lesson, True


# ── Absorb read side (agent context + envelope) ──────────────────────────────
#
# The cross-tenant read that surfaces sparks shared TO the viewer, across ALL
# owners (not per-owner like shared_star_qs). Lives here because it touches
# LessonShareGrant/SharedLesson (chokepoint-confined). Returns grants (each
# carrying its ready shared_lesson + created_at) so callers can log/paginate.


def inbound_shared_grants(viewer_tenant, since=None):
    """Active grants of READY sparks shared TO ``viewer_tenant``, newest first.

    Visibility = an active ``LessonShareGrant`` on an accepted friendship the
    viewer is a party to, OR on a circle the viewer is an active member of, AND
    ``scrub_status='ready'``. ``since`` (a datetime) filters to grants created
    after it (the absorb cursor). Empty when the viewer has no edges/circles —
    never raises.
    """
    viewer_id = _tenant_id(viewer_tenant)
    edge_ids = list(
        Friendship.objects.filter(
            Q(requester_id=viewer_id) | Q(addressee_id=viewer_id),
            status=Friendship.Status.ACCEPTED,
        ).values_list("id", flat=True)
    )
    circle_ids = my_active_circle_ids(viewer_id)
    audience = Q()
    if edge_ids:
        audience |= Q(friendship_id__in=edge_ids)
    if circle_ids:
        audience |= Q(circle_id__in=circle_ids)
    if not audience:
        return LessonShareGrant.objects.none()
    qs = (
        LessonShareGrant.objects.filter(
            status=LessonShareGrant.Status.ACTIVE,
            shared_lesson__scrub_status=SharedLesson.ScrubStatus.READY,
        )
        .filter(audience)
        .select_related("shared_lesson", "shared_lesson__owner_tenant", "circle")
        .exclude(shared_lesson_id__in=_reported_shared_lesson_ids(viewer_id))
    )
    blocked = blocked_counterpart_ids(viewer_id)  # PR10: don't absorb a blocked counterpart's sparks
    if blocked:
        qs = qs.exclude(shared_lesson__owner_tenant_id__in=blocked)
    if since is not None:
        qs = qs.filter(created_at__gt=since)
    return qs.order_by("-created_at")


# ── Friend chat data layer (FriendMessage confined here; §2.7/§6) ────────────


def assert_participant(viewer_tenant, thread_id, action=A.CHAT) -> FriendThread:
    """Return the FriendThread the viewer is an ACTIVE member of, or raise
    DRF ``NotFound`` (404 — no-reveal, like the PR1 wave IDOR path). A swapped
    ``thread_id`` resolves a real row but fails the membership check and 404s
    without confirming the thread exists. Reads gate on MEMBERSHIP (not edge
    status), so a blocked/revoked neighbor can still read the history — only
    SENDS freeze (see services.send_friend_message). A project thread also
    requires active membership of its project and the project-chat flag. A
    finished project still allows reads but refuses sends."""
    from rest_framework.exceptions import NotFound

    viewer_id = _tenant_id(viewer_tenant)
    try:
        thread = FriendThread.objects.get(id=thread_id)
    except (FriendThread.DoesNotExist, ValueError, ValidationError) as exc:
        raise NotFound("No such thread.") from exc
    is_member = FriendThreadMembership.objects.filter(thread=thread, tenant_id=viewer_id, left_at__isnull=True).exists()
    if not is_member:
        raise NotFound("No such thread.")
    if thread.kind == FriendThread.Kind.PROJECT:
        try:
            authorize_mission(viewer_tenant, action, {"mission_id": thread.shared_goal_id})
        except NotFound as exc:
            raise NotFound("No such thread.") from exc
    return thread


def live_thread_kind(tenant, thread_id):
    """Kind of a thread the caller is a live member of, else None."""
    try:
        return (
            FriendThreadMembership.objects.filter(
                thread_id=thread_id,
                tenant_id=_tenant_id(tenant),
                left_at__isnull=True,
            )
            .values_list("thread__kind", flat=True)
            .first()
        )
    except (ValueError, ValidationError):
        return None


def live_message_thread_kind(tenant, public_id):
    """Kind of the thread holding a message the caller is a live member of, else None."""
    try:
        return (
            FriendThreadMembership.objects.filter(
                tenant_id=_tenant_id(tenant),
                left_at__isnull=True,
                thread__messages__public_id=public_id,
            )
            .values_list("thread__kind", flat=True)
            .first()
        )
    except (ValueError, ValidationError):
        return None


def project_chat_has_messages(goal):
    """Whether the project thread has any message row, including deleted ones."""
    return FriendMessage.objects.filter(thread__shared_goal=goal).exists()


def _project_chat_open_q():
    """A project row's chat is open: another active member or any message."""
    other_active = Exists(
        SharedGoalMembership.objects.filter(
            shared_goal_id=OuterRef("shared_goal_id"),
            status="active",
        ).exclude(tenant_id=OuterRef("tenant_id"))
    )
    has_messages = Exists(FriendMessage.objects.filter(thread__shared_goal_id=OuterRef("shared_goal_id")))
    return Q(other_active) | Q(has_messages)


def projects_with_open_chat(memberships):
    """Keep project memberships whose project chat is open, in one query for many projects."""
    return memberships.filter(_project_chat_open_q())


def project_chat_is_open(goal, *, active_members):
    """One project's chat rule: more than one active member or any message."""
    if active_members > 1:
        return True
    return projects_with_open_chat(mission_memberships().filter(shared_goal=goal, status="active")).exists()


def project_chat_state(goal, viewer):
    """The viewer's live project chat state. Reads only; never opens or syncs."""
    viewer_id = _tenant_id(viewer)
    membership = (
        FriendThreadMembership.objects.filter(thread__shared_goal=goal, tenant_id=viewer_id, left_at__isnull=True)
        .select_related("thread")
        .first()
    )
    if membership is None:
        return {"thread_id": None, "unread": 0, "muted": False}
    thread = membership.thread
    return {
        "thread_id": str(thread.id),
        "unread": unread_count(thread, membership.last_read_seq, viewer_id),
        "muted": membership.muted,
    }


def sync_project_chat(goal):
    """Match the project thread's members to the project's active members.

    The caller holds the project lock. Returns the thread, or None if it has
    not been opened yet.
    """
    thread = FriendThread.objects.filter(shared_goal=goal).first()
    if thread is None:
        return None
    active = list(mission_memberships().filter(shared_goal=goal, status="active").select_related("user"))
    active_ids = {member.tenant_id for member in active}
    rows = {row.tenant_id: row for row in FriendThreadMembership.objects.filter(thread=thread)}
    FriendThreadMembership.objects.filter(thread=thread, left_at__isnull=True).exclude(tenant_id__in=active_ids).update(
        left_at=timezone.now()
    )
    to_add = [
        (member, rows.get(member.tenant_id))
        for member in active
        if (member.tenant_id not in rows or rows[member.tenant_id].left_at is not None)
    ]
    if to_add:
        # A new member cannot see friend_messages under FORCE RLS until their row exists, so read the cursor as service.
        with backstop_service_context():
            latest = latest_seq(thread)
        for member, row in to_add:
            if row is None:
                FriendThreadMembership.objects.create(
                    thread=thread,
                    tenant_id=member.tenant_id,
                    user=member.user,
                    agent_absorb_enabled=False,
                    last_read_seq=latest,
                    last_absorbed_seq=latest,
                )
            else:
                row.left_at = None
                row.user = member.user
                row.agent_absorb_enabled = False
                row.last_read_seq = latest
                row.last_absorbed_seq = latest
                row.save(
                    update_fields=["left_at", "user", "agent_absorb_enabled", "last_read_seq", "last_absorbed_seq"]
                )
    return thread


def _reported_message_seqs(viewer_id) -> QuerySet:
    """Message seqs this viewer reported and whose report hides the message."""
    return ContentReport.objects.filter(
        reporter_tenant_id=viewer_id, status="hidden", friend_message__isnull=False
    ).values_list("friend_message_id", flat=True)


def _reported_message_public_ids(viewer_id) -> QuerySet:
    """Public ids of the messages this viewer reported (for ledger filtering)."""
    return FriendMessage.objects.filter(seq__in=_reported_message_seqs(viewer_id)).values_list("public_id", flat=True)


def _visible_message_rows(viewer_id) -> QuerySet[FriendMessage]:
    """Live messages any thread can show this viewer: reported and blocked gone."""
    return (
        FriendMessage.objects.filter(deleted_at__isnull=True)
        .exclude(seq__in=_reported_message_seqs(viewer_id))
        .exclude(sender_tenant_id__in=blocked_counterpart_ids(viewer_id, as_subquery=True))
    )


def visible_messages(thread, viewer_tenant) -> QuerySet[FriendMessage]:
    """The ONLY reader's view of a thread's live messages: hides messages the
    viewer reported (reporter-side moderation) and a blocked counterpart's
    messages (history included, both directions, PR10). The viewer argument is
    required — a forgotten viewer is a ``TypeError``, never a leak."""
    return _visible_message_rows(_tenant_id(viewer_tenant)).filter(thread=thread)


def chat_memberships_with_preview(viewer_tenant, kinds) -> list[FriendThreadMembership]:
    """The viewer's live memberships in ``kinds`` with unread and preview loaded."""
    viewer_id = _tenant_id(viewer_tenant)
    unread_subq = (
        _visible_message_rows(viewer_id)
        .filter(thread=OuterRef("thread"), seq__gt=OuterRef("last_read_seq"))
        .exclude(sender_tenant_id=viewer_id)
        .values("thread")
        .annotate(total=Count("pk"))
        .values("total")
    )
    last_seq_subq = (
        _visible_message_rows(viewer_id).filter(thread=OuterRef("thread")).order_by("-seq").values("seq")[:1]
    )
    memberships = list(
        FriendThreadMembership.objects.filter(
            tenant_id=viewer_id,
            left_at__isnull=True,
            thread__kind__in=kinds,
        )
        .select_related("thread", "thread__friendship", "thread__circle")
        .annotate(
            unread_total=Coalesce(Subquery(unread_subq, output_field=IntegerField()), Value(0)),
            last_visible_seq=Subquery(last_seq_subq, output_field=BigIntegerField()),
        )
    )
    last_seqs = [m.last_visible_seq for m in memberships if m.last_visible_seq is not None]
    last_by_seq = {}
    if last_seqs:
        last_by_seq = {message.seq: message for message in _visible_message_rows(viewer_id).filter(seq__in=last_seqs)}
    for membership in memberships:
        membership.last_visible = last_by_seq.get(membership.last_visible_seq)
    return memberships


def visible_message_window(thread, viewer_tenant, size=200) -> dict:
    """The newest visible messages as public ids, oldest first, plus the seq
    below which older visible rows exist (0 when the window is the whole chat)."""
    size = max(1, int(size))
    rows = list(visible_messages(thread, viewer_tenant).order_by("-seq").values_list("seq", "public_id")[: size + 1])
    has_earlier = len(rows) > size
    rows = rows[:size]
    rows.reverse()
    return {
        "ids": [str(public_id) for _seq, public_id in rows],
        "from_seq": rows[0][0] if has_earlier else 0,
    }


def thread_messages_page(thread, after_seq: int, limit: int, viewer_tenant_id) -> list[FriendMessage]:
    """Ascending page of live messages with ``seq > after_seq`` (the caller has
    already run :func:`assert_participant`). Messages the viewer has reported and
    a blocked counterpart's messages are hidden."""
    return list(visible_messages(thread, viewer_tenant_id).filter(seq__gt=after_seq).order_by("seq")[:limit])


def delete_own_project_message(tenant, thread, public_id):
    """Soft-delete the caller's own message. Text stays if it was reported."""
    with transaction.atomic():
        try:
            message = (
                FriendMessage.objects.select_for_update(of=("self",))
                .filter(thread=thread, public_id=public_id, sender_tenant_id=_tenant_id(tenant))
                .first()
            )
        except (ValueError, ValidationError) as exc:
            raise NotFound("No such message.") from exc
        if message is None:
            raise NotFound("No such message.")
        if message.deleted_at is not None:
            return message
        fields = ["deleted_at"]
        message.deleted_at = timezone.now()
        if not ContentReport.objects.filter(friend_message=message).exists():
            message.text = ""
            fields.append("text")
        message.save(update_fields=fields)
        return message


def reportable_message(tenant, public_id) -> FriendMessage:
    """The message if the reporter is or was in its chat, else NotFound.

    Project chats need active participation; direct and circle chats check any
    thread membership row, even after leaving. In production the live database
    row rule for messages stops a former circle member from reaching the row,
    so the membership-row allowance holds only where that rule is absent.
    """
    try:
        message = (
            FriendMessage.objects.select_for_update(of=("self",))
            .filter(public_id=public_id, deleted_at__isnull=True)
            .first()
        )
    except (ValueError, ValidationError) as exc:
        raise NotFound("No such message.") from exc
    if message is None:
        raise NotFound("No such message.")
    if message.thread.kind == FriendThread.Kind.PROJECT:
        try:
            assert_participant(tenant, message.thread_id)
        except NotFound as exc:
            raise NotFound("No such message.") from exc
    elif not FriendThreadMembership.objects.filter(thread_id=message.thread_id, tenant_id=_tenant_id(tenant)).exists():
        raise NotFound("No such message.")
    return message


def create_friend_message(thread, sender_tenant, sender_user, client_msg_id, text) -> tuple[FriendMessage, bool]:
    """Idempotent insert on ``(sender_tenant, client_msg_id)`` — an offline-outbox
    retry returns the existing row. Returns ``(message, created)``.

    Each attempt re-asserts the request tenant/user GUC inside the same
    transaction as the SELECT/INSERT. This pins both statements to one
    transaction-pooler backend, so a GUC-less connection cannot fail the
    FORCE-RLS INSERT/RETURNING path. An RLS privilege failure retries once.

    The manual get/create is deliberate: if a GUC-less SELECT false-misses an
    idempotency winner, the INSERT hits ``uq_friend_msg_idem``. The winner is
    then re-fetched in a fresh, correctly-contextualized transaction instead of
    relying on Django's ``get_or_create`` re-get on the failed connection.
    """
    from django.db import IntegrityError, ProgrammingError
    from psycopg.errors import InsufficientPrivilege

    from apps.tenants.middleware import set_rls_context

    lookup = {
        "sender_tenant": sender_tenant,
        "client_msg_id": client_msg_id,
    }

    def run_with_rls_context(operation):
        for attempt in range(2):
            try:
                with transaction.atomic():
                    set_rls_context(
                        tenant_id=_tenant_id(sender_tenant),
                        user_id=getattr(sender_user, "id", sender_user),
                    )
                    return operation()
            except (InsufficientPrivilege, ProgrammingError) as exc:
                is_rls_failure = isinstance(exc, InsufficientPrivilege) or (
                    isinstance(exc.__cause__, InsufficientPrivilege) or "row-level security policy" in str(exc).lower()
                )
                if not is_rls_failure or attempt == 1:
                    raise
        raise AssertionError("unreachable")

    def get_or_insert():
        try:
            return FriendMessage.objects.get(**lookup), False
        except FriendMessage.DoesNotExist:
            return (
                FriendMessage.objects.create(
                    **lookup,
                    thread=thread,
                    sender_user=sender_user,
                    text=text,
                ),
                True,
            )

    try:
        return run_with_rls_context(get_or_insert)
    except IntegrityError as collision:
        try:
            message = run_with_rls_context(lambda: FriendMessage.objects.get(**lookup))
        except FriendMessage.DoesNotExist:
            raise collision
        return message, False


def claim_message_notified(message) -> bool:
    """Atomic one-push claim: only the first delivery to reach a live row
    returns True (``notified_at__isnull`` makes a re-drain a no-op). A deleted
    message can never be claimed."""
    return (
        FriendMessage.objects.filter(seq=message.seq, deleted_at__isnull=True, notified_at__isnull=True).update(
            notified_at=timezone.now()
        )
        == 1
    )


def claim_project_message_push(seq):
    """Claim a project chat message for pushing and return its recipients.

    The caller must hold ``backstop_service_context()``, which skips the
    database read rules, so this function checks everything itself: the live
    project message, the project chat switch on the creator, the one-push
    claim, then active, unarchived, unmuted, non-sender project members whose
    tenant has a live, unmuted thread membership. Returns ``(message, goal,
    recipients)`` or
    None when nothing is claimed.
    """
    from .project_flags import project_chat_enabled

    message = (
        FriendMessage.objects.filter(
            seq=seq,
            deleted_at__isnull=True,
            thread__kind=FriendThread.Kind.PROJECT,
        )
        .select_related("thread__shared_goal")
        .first()
    )
    if message is None:
        return None
    goal = message.thread.shared_goal
    if not project_chat_enabled(goal):
        return None
    if not claim_message_notified(message):
        return None
    recipients = list(
        mission_memberships(for_delivery=True)
        .filter(shared_goal=goal, status="active", muted=False, archived_at__isnull=True)
        .exclude(tenant_id=message.sender_tenant_id)
        .filter(
            tenant_id__in=FriendThreadMembership.objects.filter(
                thread_id=message.thread_id,
                left_at__isnull=True,
                muted=False,
            ).values("tenant_id")
        )
        .select_related("user", "tenant")
        .defer("tenant__cron_jobs_snapshot", "tenant__openclaw_migration")
    )
    return message, goal, recipients


def unread_count(thread, last_read_seq: int, viewer_tenant_id) -> int:
    return (
        visible_messages(thread, viewer_tenant_id)
        .filter(seq__gt=last_read_seq)
        .exclude(sender_tenant_id=viewer_tenant_id)
        .count()
    )


def latest_visible_message(thread, viewer_tenant) -> FriendMessage | None:
    return visible_messages(thread, viewer_tenant).order_by("-seq").first()


def latest_seq(thread) -> int:
    """True highest live seq (or 0) — read cursors only, never display."""
    return (
        FriendMessage.objects.filter(thread=thread, deleted_at__isnull=True).aggregate(max_seq=Max("seq"))["max_seq"]
        or 0
    )


def _thread_other_party_id(thread, viewer_id):
    edge = thread.friendship
    if edge is None:
        return None
    return edge.addressee_id if edge.requester_id == viewer_id else edge.requester_id


def _assistant_chat_memberships(viewer_id):
    """Thread memberships the assistant may read. Filter thread kinds with a
    ``thread_id__in`` subquery, never a ``thread__kind`` join: a join makes Django
    move all conditions of the UPDATE into a subquery, so two concurrent claims
    can both win."""
    return FriendThreadMembership.objects.filter(
        tenant_id=viewer_id,
        left_at__isnull=True,
        agent_absorb_enabled=True,
        thread_id__in=FriendThread.objects.filter(kind__in=ASSISTANT_THREAD_KINDS).values("id"),
    )


@planned
def chat_absorb_pending_counts(viewer_tenant) -> ReadPlan:
    """Read-only (no cursor advance) — [{thread_id, from_handle, count}] for
    absorb-enabled threads with un-absorbed messages from the OTHER party. Feeds
    the envelope POINTER (never message text; USER.md is on the share)."""
    viewer_id = _tenant_id(viewer_tenant)
    blocked_ids = blocked_counterpart_ids(viewer_id, as_subquery=True)
    memberships = _assistant_chat_memberships(viewer_id).select_related("thread", "thread__friendship")
    yield [blocked_ids, memberships]
    blocked = set(blocked_ids) | {viewer_id}  # PR10: skip blocked counterparts + self
    counts = [
        RowCount(
            FriendMessage.objects.filter(
                thread=membership.thread, deleted_at__isnull=True, seq__gt=membership.last_absorbed_seq
            )
            .exclude(sender_tenant_id__in=blocked)
            .exclude(seq__in=_reported_message_seqs(viewer_id))
        )
        for membership in memberships
    ]
    others = [_thread_other_party_id(membership.thread, viewer_id) for membership in memberships]
    profiles = NeighborProfile.objects.filter(tenant_id__in=[o for o in others if o]).values_list("tenant_id", "handle")
    yield [*counts, profiles]
    handles = dict(profiles)
    return [
        {"thread_id": str(membership.thread_id), "from_handle": handles.get(other), "count": int(count)}
        for membership, other, count in zip(memberships, others, counts)
        if int(count)
    ]


def absorb_pending_chat(viewer_tenant) -> list[dict]:
    """Materialize authorized inputs without advancing cursors or holding locks.

    The caller redacts outside the transaction, then claims these exact inputs
    via ``claim_absorbed_chat`` in a fresh transaction before returning them.
    """
    viewer_id = _tenant_id(viewer_tenant)
    blocked = blocked_counterpart_ids(viewer_id) | {viewer_id}  # PR10: never absorb a blocked counterpart
    result: list[dict] = []
    memberships = _assistant_chat_memberships(viewer_id).select_related("thread", "thread__friendship")
    for membership in memberships:
        messages = list(
            FriendMessage.objects.filter(
                thread=membership.thread, deleted_at__isnull=True, seq__gt=membership.last_absorbed_seq
            )
            .exclude(sender_tenant_id__in=blocked)
            .exclude(seq__in=_reported_message_seqs(viewer_id))
            .order_by("seq")[:20]
        )
        if not messages:
            continue
        result.append(
            {
                "membership_id": membership.id,
                "last_absorbed_seq": membership.last_absorbed_seq,
                "thread_id": str(membership.thread_id),
                "from_id": _thread_other_party_id(membership.thread, viewer_id),  # None for circle threads
                "circle_id": membership.thread.circle_id,  # tag circle-sourced items for scoped purge
                "messages": messages,
            }
        )
    return result


def claim_absorbed_chat(viewer_tenant, entry) -> list[FriendMessage]:
    """Recheck visibility and claim only this batch, never messages arriving later.

    The conditional cursor update serializes competing absorbers without locks
    across inference. A leave, opt-out, or another successful claim wins over
    this stale batch. The caller logs the returned rows in the same transaction.
    """
    viewer_id = _tenant_id(viewer_tenant)
    messages = list(
        FriendMessage.objects.filter(seq__in=[message.seq for message in entry["messages"]], deleted_at__isnull=True)
        .exclude(sender_tenant_id__in=blocked_counterpart_ids(viewer_id) | {viewer_id})
        .exclude(seq__in=_reported_message_seqs(viewer_id))
        .order_by("seq")
    )
    if not messages:
        return []
    claimed = (
        _assistant_chat_memberships(viewer_id)
        .filter(id=entry["membership_id"], last_absorbed_seq=entry["last_absorbed_seq"])
        .update(last_absorbed_seq=entry["messages"][-1].seq)
    )
    return messages if claimed else []


# ── Missions (SharedGoal) data layer — SharedGoal.objects confined here ──────
#
# SharedGoal and all related project managers are confined here, including
# memberships, updates, pending legacy actions, and Projects v2 plan rows.
# Services enforce membership before loading a plan or mutating its rows.


def create_mission(creator_tenant, friendship, *, title, description="", pillar="", target=None, target_date=None):
    return SharedGoal.objects.create(
        title=title,
        description=description,
        pillar=pillar,
        friendship=friendship,
        created_by=creator_tenant,
        target=target or {},
        target_date=target_date,
        status=SharedGoal.Status.ACTIVE,
    )


def _available_missions():
    """Deletion overrides even a stale active membership or invitation."""
    return SharedGoal.objects.exclude(status=SharedGoal.Status.ABANDONED)


def get_mission(mission_id, *, lock=False, memberships=None):
    try:
        qs = _available_missions().select_related("friendship")
        if memberships is not None:
            qs = qs.filter(Exists(memberships.filter(shared_goal_id=OuterRef("pk"))))
        if lock:
            qs = qs.select_for_update(of=("self",))
        return qs.get(id=mission_id)
    except (SharedGoal.DoesNotExist, ValueError, ValidationError):
        return None


def missions_for(tenant, *, include_invited=False):
    """Active participation plus optional invitations on still-accepted edges."""
    states = Q(memberships__status="active")
    if include_invited:
        neighbor_ids = Friendship.objects.filter(Q(requester=tenant) | Q(addressee=tenant), status="accepted")
        counterparts = [e.addressee_id if e.requester_id == tenant.id else e.requester_id for e in neighbor_ids]
        states |= Q(memberships__status="invited") & (
            Q(memberships__invited_by_id__in=counterparts)
            | (
                Q(memberships__invited_by__isnull=True)
                & (Q(friendship__status="accepted") | Q(friendship__isnull=True, created_by_id__in=counterparts))
            )
        )
    return (
        _available_missions()
        .filter(states, memberships__tenant=tenant, memberships__user_id=tenant.user_id)
        .distinct()
        .order_by("-created_at")
    )


def update_mission(mission, *, expected_version, editor_owner, fields):
    """Optimistic multi-writer edit (Fuel's version/edit-lock pattern). Returns
    ``(mission, result)`` where result is "ok" | "version_conflict" | "locked"."""
    fresh = SharedGoal.objects.get(id=mission.id)
    if expected_version is not None and fresh.version != expected_version:
        return fresh, "version_conflict"
    if (
        fresh.edit_lock_until
        and fresh.edit_lock_until > timezone.now()
        and fresh.edit_lock_owner
        and fresh.edit_lock_owner != editor_owner
    ):
        return fresh, "locked"
    for key, value in fields.items():
        setattr(fresh, key, value)
    fresh.version = fresh.version + 1
    fresh.save()
    return fresh, "ok"


def set_mission_status(mission, status, **extra):
    SharedGoal.objects.filter(id=mission.id).update(status=status, **extra)


# ── "My sky" — the chosen inner circle (Bounded Neighborhood; BN-PR1) ─────────
#
# SkyMembership is a PRIVATE, ONE-WAY, per-(viewer, friendship) curation — the
# polar opposite of a Circle (no consent, no visibility to the other party, no
# group chat). It mirrors WormholeVisit: per-viewer OWN data, lifecycle tied to
# the edge. All reads/writes are self-scoped and confined to THIS module (the AST
# chokepoint guards SkyMembership.objects here), so "whom you keep close" can
# never leak to the person you chose — no moment, no push, no counter they can
# see. Hard-capped at MAX_SKY, enforced server-side at the add action.

MAX_SKY = 12  # hard inner-circle cap (Bounded Neighborhood brief §4.4, accepted 2026-07-07)


def _run_sky_with_rls_context(viewer_tenant, operation):
    """Run a SkyMembership operation on a transaction-pinned tenant backend."""
    from apps.tenants.middleware import set_rls_context

    viewer_id = _tenant_id(viewer_tenant)
    with transaction.atomic():
        set_rls_context(tenant_id=viewer_id)
        return operation(viewer_id)


def sky_count(viewer_tenant) -> int:
    """How many neighbors the viewer keeps in their sky (drives the hard cap)."""
    return _run_sky_with_rls_context(
        viewer_tenant,
        lambda viewer_id: SkyMembership.objects.filter(viewer_tenant_id=viewer_id).count(),
    )


def sky_friendship_ids(viewer_tenant) -> set:
    """The set of friendship ids in the viewer's sky — ONE query, for the additive
    ``in_my_sky`` flag on the home BFF + wormhole payloads. Self-scoped: a viewer
    only ever sees their own picks."""
    return _run_sky_with_rls_context(
        viewer_tenant,
        lambda viewer_id: set(
            SkyMembership.objects.filter(viewer_tenant_id=viewer_id).values_list("friendship_id", flat=True)
        ),
    )


def sky_friendship_ids_plan(viewer_tenant) -> ReadPlan:
    """:func:`sky_friendship_ids` as a read plan. The table is FORCE RLS, so run it
    with ``as_tenant=viewer_tenant``."""
    rows = SkyMembership.objects.filter(viewer_tenant_id=_tenant_id(viewer_tenant)).values_list(
        "friendship_id", flat=True
    )
    yield [rows]
    return set(rows)


def add_to_sky(viewer_tenant, friendship) -> tuple[bool, bool]:
    """Add an accepted-neighbor edge to the viewer's PRIVATE sky. Returns
    ``(created, full)``:

      * ``(True, False)``  — newly added.
      * ``(False, False)`` — already in the sky (idempotent no-op).
      * ``(False, True)``  — rejected: the sky is at the hard ``MAX_SKY`` cap and
        this would be a genuinely NEW add. Nothing is created; the caller renders
        the forced-removal swap. (An already-in-sky edge is never cap-blocked.)

    The caller has already party-checked the accepted edge via
    :func:`assert_neighbors`. One-way + invisible: no signal of any kind reaches
    the other party.
    """
    from django.db import IntegrityError

    def add(viewer_id):
        if SkyMembership.objects.filter(viewer_tenant_id=viewer_id, friendship=friendship).exists():
            return False, False  # idempotent — already chosen
        # Hard cap — mirrors the circle-member cap (circles.py), but only a
        # genuinely new add at capacity is blocked. A tiny TOCTOU on concurrent
        # adds of *different* edges is benign (a private list momentarily at 13,
        # never a security boundary); the forced-removal UX is the real cap
        # mechanism.
        if SkyMembership.objects.filter(viewer_tenant_id=viewer_id).count() >= MAX_SKY:
            return False, True
        try:
            # Isolate a unique-race failure so the outer tenant-context
            # transaction remains usable for the idempotent return.
            with transaction.atomic():
                SkyMembership.objects.create(viewer_tenant_id=viewer_id, friendship=friendship)
        except IntegrityError:
            return False, False  # concurrent same-edge add won the unique race
        return True, False

    return _run_sky_with_rls_context(viewer_tenant, add)


def remove_from_sky(viewer_tenant, friendship) -> bool:
    """Remove an edge from the viewer's sky. Idempotent — returns True iff a row
    was deleted. Self-scoped by ``viewer_tenant`` so it can only ever delete the
    caller's OWN pick (never another viewer's). It is NOT an unfriend: the edge
    and everything shared over it are untouched — only the flight gate goes away.
    Works regardless of edge status (so a stale pick can always be tidied).
    ``friendship`` may be a ``Friendship`` instance or a raw friendship id."""
    friendship_id = getattr(friendship, "id", friendship)

    def remove(viewer_id):
        deleted, _ = SkyMembership.objects.filter(
            viewer_tenant_id=viewer_id,
            friendship_id=friendship_id,
        ).delete()
        return deleted > 0

    return _run_sky_with_rls_context(viewer_tenant, remove)


def sky_roster(viewer_tenant) -> list[dict]:
    """The viewer's full sky roster (≤ ``MAX_SKY``), newest-added first, INCLUDING
    the quiet in-sky-no-spark slots the spark-gated wormhole payload omits.
    Returns ``[{friendship_id, owner_id, added_at}]``; identity/spark hydration is
    the caller's job (like ``wormhole_targets`` → ``list_wormholes``). Skips any
    row whose edge is no longer an accepted edge the viewer is a party to (a
    revoked/blocked edge can outlive its sky row until the human tidies it,
    exactly as a ``WormholeVisit`` watermark does)."""

    def roster(viewer_id):
        rows = (
            SkyMembership.objects.filter(viewer_tenant_id=viewer_id).select_related("friendship").order_by("-added_at")
        )
        out: list[dict] = []
        for row in rows:
            edge = row.friendship
            if edge.status != Friendship.Status.ACCEPTED:
                continue
            if viewer_id not in (edge.requester_id, edge.addressee_id):
                continue
            out.append(
                {
                    "friendship_id": str(edge.id),
                    "owner_id": other_party_id(edge, viewer_id),
                    "added_at": row.added_at,
                }
            )
        return out

    return _run_sky_with_rls_context(viewer_tenant, roster)


# ── Shared-activity bond (web Neighborhood line thickness) ───────────────────
#
# A qualitative bucket per accepted neighbor — never a count, score, rank or
# timestamp on the wire. Inputs are only things BOTH people already see: their
# shared 1:1 thread, missions they are both active in, circles they are both
# active in, and sparks granted on THEIR edge. Third-party activity never
# counts (circle-granted sparks and group threads are excluded), the other
# person's sky choice is never read, and every input is capped so message
# volume can't dominate. An accepted edge is never below "light".

BOND_WINDOW_DAYS = 180
BOND_LIGHT, BOND_STEADY, BOND_STRONG = "light", "steady", "strong"
_BOND_MESSAGE_CAP = 40  # → up to 4 points
_BOND_MISSION_CAP = 2  # → up to 3 points
_BOND_CIRCLE_CAP = 2  # → up to 2 points
_BOND_SPARK_CAP = 6  # → up to 3 points
_BOND_STEADY_AT = 2.0
_BOND_STRONG_AT = 5.0


def bond_points(*, messages: int, missions: int, circles: int, sparks: int) -> float:
    """Capped, weighted evidence → points (pure; unit-tested directly)."""
    return (
        min(messages, _BOND_MESSAGE_CAP) / 10
        + min(missions, _BOND_MISSION_CAP) * 1.5
        + min(circles, _BOND_CIRCLE_CAP) * 1.0
        + min(sparks, _BOND_SPARK_CAP) / 2
    )


def bond_bucket(points: float) -> str:
    if points >= _BOND_STRONG_AT:
        return BOND_STRONG
    if points >= _BOND_STEADY_AT:
        return BOND_STEADY
    return BOND_LIGHT


def bond_by_counterpart(viewer_tenant, edges, *, memberships) -> dict:
    """``{counterpart_tenant_id: "light"|"steady"|"strong"}`` for the viewer's
    ACCEPTED ``edges`` in a fixed number of grouped queries (no per-neighbor N+1).
    Unknown/extra edges are ignored; non-accepted edges never get a bucket."""
    return run_together(bond_plan(viewer_tenant, edges, memberships=memberships))[0]


def bond_plan(viewer_tenant, edges, *, memberships) -> ReadPlan:
    """:func:`bond_by_counterpart` as a read plan: first what the viewer belongs to,
    then the four grouped counts."""
    since = timezone.now() - timedelta(days=BOND_WINDOW_DAYS)
    # Goals still live or touched in the window.
    my_goal_ids = (
        memberships.exclude(shared_goal__status=SharedGoal.Status.ABANDONED)
        .filter(Q(shared_goal__status=SharedGoal.Status.ACTIVE) | Q(shared_goal__created_at__gte=since))
        .values_list("shared_goal_id", flat=True)
    )
    my_circle_ids = _active_circle_ids_qs(viewer_tenant)
    yield [edges, my_goal_ids, my_circle_ids]

    viewer_id = _tenant_id(viewer_tenant)
    accepted = [e for e in edges if e.status == Friendship.Status.ACCEPTED]
    if not accepted:
        return {}
    by_edge = {e.id: (e.addressee_id if e.requester_id == viewer_id else e.requester_id) for e in accepted}
    counterparts = set(by_edge.values())

    # 1. Messages in THEIR 1:1 thread (either author), live, within the window.
    message_rows = (
        FriendMessage.objects.filter(
            thread__kind=FriendThread.Kind.DIRECT,
            thread__friendship_id__in=list(by_edge),
            deleted_at__isnull=True,
            created_at__gte=since,
        )
        .values("thread__friendship_id")
        .annotate(n=Count("seq"))
    )
    # 2. Missions both are ACTIVE in. An empty id list never reaches the database.
    mission_rows = (
        SharedGoalMembership.objects.filter(
            shared_goal_id__in=list(my_goal_ids), status="active", tenant_id__in=counterparts
        )
        .values("tenant_id")
        .annotate(n=Count("shared_goal_id", distinct=True))
    )
    # 3. Circles both are ACTIVE members of.
    circle_rows = (
        CircleMembership.objects.filter(circle_id__in=list(my_circle_ids), status="active", tenant_id__in=counterparts)
        .values("tenant_id")
        .annotate(n=Count("circle_id", distinct=True))
    )
    # 4. Sparks granted on THEIR edge (either owner), ready + active, in window.
    spark_rows = (
        LessonShareGrant.objects.filter(
            friendship_id__in=list(by_edge),
            status=LessonShareGrant.Status.ACTIVE,
            shared_lesson__scrub_status=SharedLesson.ScrubStatus.READY,
            created_at__gte=since,
        )
        .values("friendship_id")
        .annotate(n=Count("shared_lesson_id", distinct=True))
    )
    yield [message_rows, mission_rows, circle_rows, spark_rows]

    messages = {by_edge[row["thread__friendship_id"]]: row["n"] for row in message_rows}
    missions = {row["tenant_id"]: row["n"] for row in mission_rows}
    circles = {row["tenant_id"]: row["n"] for row in circle_rows}
    sparks = {by_edge[row["friendship_id"]]: row["n"] for row in spark_rows}

    return {
        cid: bond_bucket(
            bond_points(
                messages=messages.get(cid, 0),
                missions=missions.get(cid, 0),
                circles=circles.get(cid, 0),
                sparks=sparks.get(cid, 0),
            )
        )
        for cid in counterparts
    }


# ── Reach: friends-of-friends as nameless COUNTS (web Neighborhood glimmers) ──
# "N people you don't know are one step away through Kiho". The accessor returns
# ONLY coarse buckets — never ids, names or exact counts — so a small network
# can't be pinpointed. Below the smallest bucket the answer is null.

REACH_BUCKETS = (100, 50, 25, 10, 5, 3)
_REACH_GONE_STATUSES = (Tenant.Status.SUSPENDED, Tenant.Status.DEPROVISIONING, Tenant.Status.DELETED)


def reach_bucket(count: int) -> str | None:
    """Largest threshold ≤ ``count`` as ``"<n>+"``; ``None`` for 0-2."""
    for threshold in REACH_BUCKETS:
        if count >= threshold:
            return f"{threshold}+"
    return None


def _reach_visible(status, user_is_active, neighborhood_enabled) -> bool:
    return status not in _REACH_GONE_STATUSES and bool(user_is_active) and bool(neighborhood_enabled)


def reach_by_counterpart(viewer_tenant, edges) -> tuple[dict, str | None]:
    """``({counterpart_tenant_id: bucket|None}, total_bucket|None)`` for the
    viewer's ACCEPTED ``edges``, in two queries (blocks, then one edge scan).

    Reach through a friend = that friend's accepted neighbors, minus the viewer,
    the viewer's own accepted neighbors, anyone in a blocked edge with the
    viewer, and suspended/deleted/deactivated or Neighborhood-off accounts. A
    friend who is themselves gone or has the Neighborhood off hides their
    network: ``None``, and they add nothing to the total. The total buckets the
    DEDUPED union across friends."""
    return run_together(reach_plan(viewer_tenant, edges))[0]


def reach_plan(viewer_tenant, edges) -> ReadPlan:
    """:func:`reach_by_counterpart` as a read plan."""
    viewer_id = _tenant_id(viewer_tenant)
    blocked = blocked_counterpart_ids(viewer_id, as_subquery=True)
    yield [edges, blocked]
    counterparts = {
        (e.addressee_id if e.requester_id == viewer_id else e.requester_id)
        for e in edges
        if e.status == Friendship.Status.ACCEPTED
    }
    if not counterparts:
        return {}, None
    excluded = counterparts | set(blocked) | {viewer_id}

    # One scan: every accepted edge touching a counterpart — including the
    # viewer↔counterpart edge itself, which carries the counterpart's own
    # visibility — with both parties' account state joined in.
    rows = Friendship.objects.filter(
        Q(requester_id__in=counterparts) | Q(addressee_id__in=counterparts),
        status=Friendship.Status.ACCEPTED,
    ).values_list(
        "requester_id",
        "requester__status",
        "requester__user__is_active",
        "requester__neighborhood_enabled",
        "addressee_id",
        "addressee__status",
        "addressee__user__is_active",
        "addressee__neighborhood_enabled",
    )
    yield [rows]
    hidden: set = set()
    through: dict = {cid: set() for cid in counterparts}
    for r_id, r_status, r_active, r_nbhd, a_id, a_status, a_active, a_nbhd in rows:
        parties = (
            (r_id, _reach_visible(r_status, r_active, r_nbhd)),
            (a_id, _reach_visible(a_status, a_active, a_nbhd)),
        )
        for (side, side_visible), (other, other_visible) in (parties, parties[::-1]):
            if side not in counterparts:
                continue
            if not side_visible:
                hidden.add(side)
            elif other not in excluded and other_visible:
                through[side].add(other)

    union: set = set()
    out: dict = {}
    for cid in counterparts:
        if cid in hidden:
            out[cid] = None
            continue
        union |= through[cid]
        out[cid] = reach_bucket(len(through[cid]))
    return out, reach_bucket(len(union))


# Projects v2. Callers authenticate membership before loading a plan. Every write
# takes the goal lock before changing the plan. Existing Task mirrors lock the
# caller's Task before the goal, matching the journal completion receiver.
def mission_memberships(*, for_delivery=False):
    rows = SharedGoalMembership.objects.all()
    if for_delivery:
        # Background fan-out has one principal per row, including invitations.
        rows = rows.filter(user_id=F("tenant__user_id"))
    return rows


# Internal throttle records use the existing activity clock but are never member activity.
STEP_PUSH_RECEIPT_KINDS = ("step_changed_push", "step_cancelled_push")
STEP_CHANGE_PUSH, STEP_CANCEL_PUSH = STEP_PUSH_RECEIPT_KINDS
# An ordinary activity kind; no schema change needed (`kind` is a free CharField in the database).
FINISH_ASKED = "finish_asked"


def mission_updates_all():
    """Mission activity across all authors, excluding internal push receipts."""
    return SharedGoalUpdate.objects.exclude(kind__in=STEP_PUSH_RECEIPT_KINDS)


def recent_finish_asks(goal, tenant_id):
    return mission_updates_all().filter(
        shared_goal=goal,
        tenant_id=tenant_id,
        kind=FINISH_ASKED,
        created_at__gte=timezone.now() - timedelta(days=1),
    )


def step_push_receipts():
    """Only the throttle's step change and cancellation receipts."""
    return SharedGoalUpdate.objects.filter(kind__in=STEP_PUSH_RECEIPT_KINDS)


def mission_updates_for(viewer):
    """Exclude internal receipts and blocked authors before counting or paging activity."""
    if viewer is None:
        raise TypeError("Mission activity requires a viewer.")
    return mission_updates_all().exclude(tenant_id__in=blocked_counterpart_ids(viewer, as_subquery=True))


def pending_goal_actions():
    from .models import PendingGoalAction

    return PendingGoalAction.objects.filter(shared_goal__in=_available_missions())


def expire_member_actions(member):
    """Expire both kinds of pending work under the project lock on leave or removal."""
    from .models import PendingProjectAction

    now = timezone.now()
    for actions in (pending_goal_actions(), PendingProjectAction.objects.all()):
        actions.filter(tenant_id=member.tenant_id, shared_goal_id=member.shared_goal_id, status="pending").update(
            status="expired", resolved_at=now
        )


def assert_project_invitee(tenant, mission, membership=None):
    membership = membership or mission_memberships().filter(shared_goal=mission, tenant_id=_tenant_id(tenant)).first()
    if membership and membership.invited_by_id:
        if not are_neighbors(tenant, membership.invited_by_id):
            raise PermissionDenied("Friendship is not active")
        return
    if mission.friendship_id:
        return assert_neighbors(tenant, mission.friendship_id)
    if _tenant_id(tenant) == mission.created_by_id:
        return  # The creator can rejoin their own friendship-less/solo project.
    if not are_neighbors(tenant, mission.created_by_id):
        raise PermissionDenied("Friendship is not active")


def assert_project_writable(goal):
    """One lifecycle rule for app, legacy and assistant writes."""
    if goal.status == SharedGoal.Status.ACHIEVED:
        from .project_services import Conflict

        raise Conflict("This project is finished — reopen it to change it.")


@dataclass
class MissionGrant:
    """Rows bound to one project and actor. Valid only in the current transaction."""

    goal: SharedGoal
    member: SharedGoalMembership
    step: object = None
    assignment: object = None
    target: object = None
    blocker: object = None
    blocked: object = None
    prep: object = None


def _active_memberships(actor):
    return mission_memberships().filter(tenant_id=actor.id, user_id=actor.user_id, status="active")


def _item(rows, pk, *, missing="No such project item."):
    from .project_services import _uuid

    item = rows.filter(pk=_uuid(pk)).first()
    if item is None:
        raise NotFound(missing)
    return item


def _invitation(actor, action, goal, member):
    """The only transitions available without active membership."""
    joining = action == A.JOIN
    if member.status == ("active" if joining else "declined"):
        return
    if goal.status not in {"expired", "abandoned"}:
        if member.status == "invited":
            assert_project_invitee(actor, goal, member)
            return
        if joining and member.status == "left" and goal.status == "active":
            if goal.friendship_id:
                assert_neighbors(actor, goal.friendship_id)
                return
            if actor.id == goal.created_by_id:
                return
    raise NotFound("No such mission.")


def _project_grant(actor, action, mission_id, *, lock, missing="No such mission."):
    members = _active_memberships(actor)
    if action in {A.JOIN, A.DECLINE, A.DETAIL}:
        members = mission_memberships().filter(tenant=actor, user_id=actor.user_id)
    goal = get_mission(mission_id, lock=lock, memberships=members)
    if goal is None:
        raise NotFound(missing)
    # The membership might have changed while waiting on the project lock.
    members = members.filter(shared_goal=goal)
    if lock and action in {A.JOIN, A.DECLINE}:
        members = members.select_for_update()
    member = members.first()
    if member is None:
        raise NotFound(missing)
    if action in {A.JOIN, A.DECLINE}:
        _invitation(actor, action, goal, member)
    elif member.status == "invited" and action == A.DETAIL:
        assert_project_invitee(actor, goal, member)
    elif member.status != "active":
        raise NotFound(missing)
    if action == A.JOIN and goal.status == "achieved":
        from .project_services import Conflict

        raise Conflict("This project is finished, so it can't be joined.")
    if action in CHAT_ACTIONS:
        from .project_flags import project_chat_enabled

        if not project_chat_enabled(goal):
            raise NotFound(missing)
    if action not in FINISHED_ACTIONS:
        assert_project_writable(goal)
    return MissionGrant(goal, member)


def _step_editor(grant, step):
    member = grant.member
    rows = list(project_assignments(grant.goal).filter(step=step))
    if not can_edit_step(
        member.role,
        member.tenant_id,
        member.id,
        step.created_by_id,
        [{"membership_id": r.membership_id, "status": r.status} for r in rows],
    ):
        raise Forbidden("Ask the step's owner to change it.")
    return next((r for r in rows if r.membership_id == member.id and r.status == "accepted"), None)


def _step_grant(grant, action, scope):
    goal, member = grant.goal, grant.member
    missing = "No such preparation." if action in {A.STOP, A.CHOOSE} else "No such project item."
    step = grant.step = _item(project_steps(goal), scope.get("step_id"), missing=missing)
    step.shared_goal = goal
    assignments = project_assignments(goal).filter(step=step)
    mine = assignments.filter(membership=member)
    if "assignment_id" in scope:
        assignment = _item(mine, scope["assignment_id"])
        mine = mine.filter(pk=assignment.pk)
    if action in {A.EDIT_STEP, A.DELETE_STEP}:
        grant.assignment = _step_editor(grant, step)
    elif action == A.ASK:
        from .project_services import _uuid

        ids = scope.get("membership_ids")
        if not isinstance(ids, list) or not ids:
            raise BadRequest("membership_ids must be a nonempty list.")
        ids = {_uuid(pk) for pk in ids}
        members = list(mission_memberships().filter(shared_goal=goal, status__in=["active", "invited"], pk__in=ids))
        if len(members) != len(ids):
            raise NotFound("No such project item.")
        for other in members:
            if other.status == "invited":
                assert_project_invitee(other.tenant_id, goal, other)
        grant.target = members
    elif action in {A.RESPOND, A.SUGGEST}:
        grant.assignment = mine.filter(status__in=["asked", "countered", "accepted"]).first()
        if grant.assignment is None:
            raise Forbidden("Only the asked member can respond.")
        if action == A.SUGGEST and scope.get("membership_id"):
            grant.target = _item(
                mission_memberships().filter(shared_goal=goal, status__in=["active", "invited"]).exclude(pk=member.id),
                scope["membership_id"],
            )
    elif action in {A.COMPLETE, A.REOPEN_STEP, A.KEEP, A.START}:
        grant.assignment = mine.filter(status="accepted").first()
        if grant.assignment is None:
            if action == A.KEEP:
                raise Forbidden("Only the step's owner can say that.")
            if action == A.START:
                raise Forbidden("Only a member holding this step can prepare it.")
            # Only the owner can unpark an unstaffed review.
            if not (
                action == A.REOPEN_STEP
                and member.role == "owner"
                and step.status == "in_review"
                and not assignments.filter(status="accepted", membership__status="active").exists()
            ):
                raise Forbidden("Only an accepted owner can complete or reopen this step.")
        if action == A.START:
            if step.status not in {"open", "in_progress"}:
                raise BadRequest("Only an open step can be prepared.")
            grant.prep = (
                my_step_preps(member.tenant_id)
                .select_for_update(of=("self",))
                .filter(membership=member, step=step)
                .first()
            )
    elif action in {A.STOP, A.CHOOSE}:
        # Finished projects produce the same 404 as other stale holdings.
        rows = eligible_step_preps(member.tenant_id).select_related("step__shared_goal").select_for_update(of=("self",))
        grant.prep = rows.filter(membership=member, step=step).first()
        if grant.prep is None or str(scope.get("prep_id", grant.prep.pk)) != str(grant.prep.pk):
            raise NotFound(missing)
    elif action == A.CONFIRM:
        if step.status != "in_review":
            raise BadRequest("This step isn't waiting for a look.")
        if step.completed_by_id == member.tenant_id or mine.filter(status="accepted").exists():
            raise Forbidden("Someone who didn't do the step takes the second look.")
    elif action == A.SECOND_LOOK and scope.get("on") is False and step.needs_review:
        if step.review_set_by_id != member.tenant_id and (
            member.role != "owner" or mine.filter(status="accepted").exists()
        ):
            raise Forbidden("Whoever asked for the second look, or a project owner, can switch it off.")


def _bind_children(actor, action, scope, grant):
    goal, member = grant.goal, grant.member
    if action in OWNER_ACTIONS and not can_edit_project(member.role):
        raise Forbidden(OWNER_ACTIONS[action])
    if action == A.ASK_FINISH and can_edit_project(member.role):
        raise Forbidden("You can mark this project finished yourself.")
    if action in {A.CREATE_STEP, A.EDIT_STEP} and scope.get("milestone_id"):
        _item(project_milestones(goal), scope["milestone_id"])
    if action in STEP_ACTIONS:
        _step_grant(grant, action, scope)
    elif action in {A.EDIT_MILESTONE, A.DELETE_MILESTONE}:
        grant.target = _item(project_milestones(goal), scope.get("milestone_id"))
        if not can_edit_milestone(member.role, actor.id, grant.target.created_by_id):
            raise Forbidden("Ask the milestone's creator or a project owner to change it.")
    elif action == A.DEPENDENCY:
        grant.blocker = _item(project_steps(goal), scope.get("blocker_id"))
        grant.blocked = _item(project_steps(goal), scope.get("blocked_id"))
    elif action == A.UNLINK:
        grant.target = _item(project_dependencies(goal).select_related("blocked"), scope.get("dependency_id"))
        _step_editor(grant, grant.target.blocked)
    elif action == A.RELEASE:
        from .project_services import _uuid

        items = scope.get("steps")
        if scope.get("all") is not True or items:
            if not isinstance(items, list) or not 1 <= len(items) <= 60 or not all(isinstance(i, dict) for i in items):
                raise BadRequest("Choose the steps to let go of.")
            picks = {_uuid(item.get("step_id")): item.get("note") for item in items}
            # A pick may disappear while the picker is open. Only return local IDs.
            grant.target = {
                pk: picks[pk] for pk in project_steps(goal).filter(pk__in=picks).values_list("pk", flat=True)
            }
            if not grant.target:
                raise NotFound("No such project item.")
    elif action == A.PHOTO:
        grant.target = _item(project_note_photos(goal, viewer=actor), scope.get("photo_id"))
    elif action in {A.EDIT_NOTE, A.DELETE_NOTE, A.REPORT}:
        # Only identity and role are needed to authorize moderation or a repeat
        # report. The unfiltered content stays confined to the write functions.
        metadata = _note_write_metadata(actor).filter(shared_goal=goal)
        note = _item(metadata, scope.get("note_id"))
        grant.target = note["id"]
        if action == A.REPORT:
            if note["author_id"] == member.id:
                raise Forbidden("You cannot report your own note.")
        elif note["author_id"] != member.id:
            assert_project_writable(goal)
            if action == A.EDIT_NOTE:
                raise Forbidden("Only the author can edit this note.")
            if member.role != "owner" or (note["author__role"] == "owner" and note["author__status"] == "active"):
                raise Forbidden("You cannot delete this person's note.")
    elif action in {A.REMOVE, A.CANCEL, A.PROMOTE}:
        targets = mission_memberships().filter(shared_goal=goal)
        if action == A.PROMOTE:
            targets = targets.filter(status="active")
        target = grant.target = _item(targets, scope.get("membership_id"))
        if action == A.REMOVE and not can_remove_member(member.role, target.role, target.status):
            raise Forbidden("Only an active member who is not an owner can be removed.")
        if action == A.CANCEL and not can_cancel_invite(member.role, target.status):
            raise Forbidden("Only a pending invitation can be cancelled.")
        if action == A.PROMOTE and scope.get("role") == "member" and target.role != "member" and target.id != member.id:
            raise Forbidden("You can only step down yourself.")
    elif action == A.LINK and scope.get("goal_id"):
        from apps.journal.models import Goal

        grant.target = _item(Goal.objects.filter(tenant=actor), scope["goal_id"])
    if action == A.INVITE:
        grant.target = [assert_neighbors(actor, pk) for pk in scope["friendship_ids"]]


def bind_project_change(tenant, goal, change, *, steps=None) -> None:
    """Every id a change names must belong to THIS project (or to me, for goals)."""
    from .project_services import _uuid

    if steps is None:
        steps = set(project_steps(goal).values_list("id", flat=True))
    for field in ("step_id", "blocker_id", "blocked_id"):
        value = getattr(change, field)
        if value and _uuid(value) not in steps:
            raise BadRequest(f"{change.kind}: {field} isn't a step in this project")
    for step_id in change.waits_on:
        if _uuid(step_id) not in steps:
            raise BadRequest(f"{change.kind}: waits_on names a step outside this project")
    if change.milestone_id and not project_milestones(goal).filter(id=_uuid(change.milestone_id)).exists():
        raise BadRequest(f"{change.kind}: milestone isn't in this project")
    if change.dependency_id and not project_dependencies(goal).filter(id=_uuid(change.dependency_id)).exists():
        raise BadRequest(f"{change.kind}: dependency isn't in this project")
    if change.member_handle and project_member_by_handle(goal, change.member_handle) is None:
        raise BadRequest(f"{change.kind}: @{change.member_handle.lstrip('@')} isn't in this project")
    if change.goal_id:
        from apps.journal.models import Goal

        if not Goal.objects.filter(id=_uuid(change.goal_id), tenant=tenant).exists():
            raise BadRequest("link_goal: that isn't one of the user's goals")


def project_member_by_handle(goal, handle):
    handle = (handle or "").lstrip("@").lower()
    for member in mission_memberships().filter(shared_goal=goal, status__in=["active", "invited"]):
        profile = NeighborProfile.objects.filter(tenant_id=member.tenant_id).only("handle").first()
        if profile and (profile.handle or "").lower() == handle:
            return member
    return None


def _private_action(actor, action, scope, lock):
    legacy = action in {A.APPROVE_TASK, A.REJECT_TASK}
    if legacy:
        rows = pending_goal_actions().filter(tenant=actor, status="pending")
        pk = scope.get("action_id")
    else:
        rows = my_project_proposals(actor)
        pk = scope.get("proposal_id")
    # Finish/expiry takes the project first. Follow that same order, then
    # recheck the private row against both its author and the locked project.
    rows = rows.filter(pk=pk)
    if scope.get("mission_id"):
        rows = rows.filter(shared_goal_id=scope["mission_id"])
    grant = _project_grant(
        actor,
        action,
        Subquery(rows.values("shared_goal_id")[:1]),
        lock=lock,
        missing="No such proposal." if legacy else "No such mission.",
    )
    if lock:
        rows = rows.select_for_update()
    row = _item(
        rows.filter(shared_goal=grant.goal), pk, missing="No such proposal." if legacy else "No such project item."
    )
    if action == A.APPROVE and (row.status != "pending" or row.expires_at <= timezone.now()):
        raise BadRequest("This suggestion is no longer waiting.")
    if action == A.REJECT and row.status != "pending":
        raise NotFound("No such project item.")
    grant.target = row
    return grant


def _authorize_task(actor, action, scope, lock):
    from apps.journal.models import Task

    if "linked_task" in scope:
        task = scope["linked_task"]
        if task.tenant_id != actor.id:
            return None
        link = assignment_for_task(task)
        if link is None or not lock:
            return link
        goal = get_mission(link.step.shared_goal_id, lock=True)
        current = assignment_for_task(task)
        if (
            not goal
            or not current
            or current.id != link.id
            or current.step_id != link.step_id
            or current.membership_id != link.membership_id
        ):
            return None
        if action in {A.COMPLETE_TASK, A.NBHD_TASK_COMPLETE}:
            ref = task.related_ref or {}
            if not isinstance(ref, dict):
                return None
            expected = {("friends", "shared_goal"): goal.id, ("neighborhood", "SharedGoalStep"): current.step_id}
            target = expected.get((ref.get("pillar"), ref.get("object_type")))
            if target is None or str(target) != str(ref.get("object_id")):
                return None
            assert_project_writable(goal)
        current.step.shared_goal = goal
        return current
    if "step_ids" in scope:
        return _task_project_refs(actor, scope["step_ids"], scope["goal_ids"])
    if action in {A.NEW_TASK, A.NBHD_TASK_CREATE}:
        return actor
    tasks = Task.objects.filter(tenant=actor)
    if action in {A.TASKS, A.NBHD_TASK_LIST, A.HORIZONS}:
        return tasks
    return tasks.filter(pk=scope.get("task_id"))


def _authorize_prep_run(actor, scope):
    stop_ineligible_step_preps(actor)
    row = my_step_preps(actor).select_for_update(of=("self",)).filter(pk=scope["prep_id"]).first()
    if row is None:
        raise NotFound("No such preparation.")
    if row.status == "stopped":
        raise BadRequest("This preparation has stopped.")
    from django.core import signing

    try:
        snapshot = signing.loads(scope.get("run_token") or "", salt="step-prep-run", max_age=24 * 60 * 60)
    except signing.BadSignature as exc:
        raise BadRequest("Call next again before saving or reporting.") from exc
    expected = {"tenant": str(actor.id), "id": str(row.id), "version": row.updated_at.isoformat()}
    if not isinstance(snapshot, dict) or any(snapshot.get(key) != value for key, value in expected.items()):
        raise BadRequest("The preparation changed. Call next again.")
    return row, snapshot


def authorize_mission(actor: Tenant, action: A, scope: dict):
    """Resolve a trusted Tenant's authority. Scope contains server-selected IDs and options.

    Lists return scoped querysets, project actions return a MissionGrant,
    private actions return their own rows. Mixed surfaces receive only their
    authenticated tenant until each project reference is resolved.
    Write callers must hold an atomic block and
    repeat any preflight after external work, in Task -> project lock order.
    """
    action = A(action)
    if not getattr(actor, "user_id", None) or scope.get("user_id", actor.user_id) != actor.user_id:
        raise NotFound("No such mission.")
    if action in {A.NBHD_PROJECT_DRAFT, A.NBHD_PROJECT_PROPOSE_CHANGE, A.APPROVE}:
        from .project_flags import projects_v2_enabled

        if not projects_v2_enabled(actor):
            raise Forbidden("Shared projects aren't enabled for this account yet.")
    lock = action not in PROJECT_READS and not scope.get("preflight")
    if action == A.HOME:
        return _active_memberships(actor)
    if action in MIXED_ACTIONS:
        # No project data is authorized by the surrounding chat or tool call.
        # Surface $refs resolve through mission_summary inside tenant RLS.
        return actor
    if action in TASK_ACTIONS or action == A.HORIZONS:
        return _authorize_task(actor, action, scope, lock)
    if action == A.PROFILE_PHOTO:
        profile = NeighborProfile.objects.filter(pk=scope["profile_id"]).first()
        if not profile or not can_view_photo(actor, profile):
            raise NotFound("No photo.")
        return profile
    if action in {A.MISSIONS, A.INVITATIONS, A.NBHD_MISSION_CONTEXT}:
        return missions_for(actor, include_invited=action == A.INVITATIONS)
    if action in {A.LINKED, A.NBHD_PROJECT_CONTEXT}:
        return my_active_project_memberships(actor, include_finished=action == A.NBHD_PROJECT_CONTEXT)
    if action == A.CREATE:
        return [assert_neighbors(actor, pk) for pk in scope["friendship_ids"]]
    if action in {A.DRAFTS, A.NBHD_PROJECT_DRAFT}:
        return my_project_drafts(actor)
    if action in {A.DRAFT, A.EDIT_DRAFT, A.DELETE_DRAFT, A.PUBLISH}:
        rows = my_project_drafts(actor)
        if action != A.DRAFT and lock:
            rows = rows.select_for_update()
        return _item(rows, scope.get("draft_id"))
    if action in {A.ACTIONS, A.PROPOSALS, A.FILTERED}:
        if action == A.ACTIONS:
            rows = pending_goal_actions().filter(
                tenant=actor, shared_goal_id__in=_active_memberships(actor).values("shared_goal_id")
            )
        else:
            rows = my_project_proposals(actor)
        if action == A.FILTERED:
            rows = rows.filter(shared_goal_id=scope["mission_id"])
        return rows.filter(status="pending")
    if action in {A.APPROVE_TASK, A.REJECT_TASK, A.APPROVE, A.REJECT}:
        return _private_action(actor, action, scope, lock)
    if action in {A.PREPS, A.NBHD_STEP_PREP_NEXT, A.NBHD_STEP_PREP_UPDATE_NEXT}:
        if action == A.NBHD_STEP_PREP_UPDATE_NEXT:
            return step_preps_with_unseen_notes(actor)
        return eligible_step_preps(actor)
    if action in {A.NBHD_STEP_PREP_SAVE, A.NBHD_STEP_PREP_REPORT}:
        return _authorize_prep_run(actor, scope)
    mission_id = scope.get("mission_id")
    if action == A.REPORT and mission_id is None:
        # The report URL has no project ID. Lock its parent first, then
        # recheck the live note and author in that project.
        target = _note_write_metadata(actor).filter(pk=scope["note_id"])
        mission_id = Subquery(target.values("shared_goal_id")[:1])
    missing = "No such preparation." if action in {A.STOP, A.CHOOSE} else "No such mission."
    grant = _project_grant(actor, action, mission_id, lock=lock, missing=missing)
    if action == A.NBHD_PROJECT_PROPOSE_CHANGE:
        for change in scope.get("changes", ()):
            bind_project_change(actor, grant.goal, change)
    _bind_children(actor, action, scope, grant)
    return grant


def lock_project(tenant, mission_id, *, allow_finished=False):
    """Compatibility for callers needing just an active membership under lock."""
    grant = authorize_mission(tenant, A.SETTINGS if allow_finished else A.UPDATE, {"mission_id": mission_id})
    return grant.goal, grant.member


def project_steps(goal):
    from .models import SharedGoalStep

    return SharedGoalStep.objects.filter(shared_goal=goal)


def task_project_refs(tenant, step_ids, goal_ids):
    return authorize_mission(tenant, A.TASKS, {"step_ids": step_ids, "goal_ids": goal_ids})


def _task_project_refs(tenant, step_ids, goal_ids) -> tuple[dict, dict]:
    """Resolve task project pointers in one round trip, in the tenant's own context.

    ``SharedGoalStep`` is FORCE RLS for ``app_user`` (friends 0015). Over the
    transaction-mode pooler the request's session-scoped GUC is not present on
    later statements, so the step read and the membership/title read must share
    one transaction that re-asserts the tenant context and restores the caller's:
    ``fetch_together(..., as_tenant=tenant)``. Returns ``(step_goals, titles)``
    keyed by step id and goal id respectively.
    """
    from .models import SharedGoalStep

    step_ids = set(step_ids)
    goal_ids = set(goal_ids)
    if not step_ids and not goal_ids:
        return {}, {}
    memberships = _active_memberships(tenant).exclude(shared_goal__status=SharedGoal.Status.ABANDONED)
    steps = SharedGoalStep.objects.filter(
        id__in=step_ids, shared_goal_id__in=memberships.values("shared_goal_id")
    ).values("id", "shared_goal_id")
    titles = memberships.filter(
        Q(shared_goal_id__in=goal_ids) | Q(shared_goal_id__in=steps.values("shared_goal_id"))
    ).values("shared_goal_id", "shared_goal__title")
    fetch_together(steps, titles, as_tenant=tenant)
    return (
        {row["id"]: row["shared_goal_id"] for row in steps},
        {row["shared_goal_id"]: row["shared_goal__title"] for row in titles},
    )


def mission_summary(tenant, mission_id) -> dict | None:
    """Owner-facing mission summary on a transaction-pinned tenant backend.

    ``SharedGoal``, ``SharedGoalMembership`` and ``SharedGoalStep`` are FORCE RLS
    for ``app_user`` (friends 0015). Over the transaction-mode pooler the
    request's session-scoped GUC is not present on later statements, so the
    ownership check and the step read share one transaction that re-asserts the
    tenant context — the same discipline as ``task_project_refs``. Returns
    ``{id, title, next_step, steps_open}``, or ``None`` when the mission does not
    exist or this tenant is not an active member.
    """
    from apps.tenants.middleware import set_rls_context

    from .models import SharedGoalStep

    with transaction.atomic():
        previous_tenant = previous_service = ""
        if connection.vendor == "postgresql":
            # Nested atomic is a savepoint: remember the caller's GUC so the
            # SET LOCAL below never outlives this lookup.
            with connection.cursor() as cur:
                cur.execute("SELECT current_setting('app.tenant_id', true), current_setting('app.service_role', true)")
                previous_tenant, previous_service = cur.fetchone()
            set_rls_context(tenant_id=_tenant_id(tenant), as_tenant=True)
        summary = None
        try:
            grant = authorize_mission(tenant, A.PLAN, {"mission_id": mission_id})
        except NotFound:
            pass
        else:
            goal = grant.goal
            steps = list(
                SharedGoalStep.objects.filter(shared_goal=goal).values("id", "title", "status", "due_date", "order")
            )
            open_steps = [step for step in steps if step["status"] in ("open", "in_progress")]
            open_steps.sort(
                key=lambda step: (
                    step["due_date"] is None,
                    step["due_date"] or date.max,
                    step["order"],
                    step["title"],
                )
            )
            next_step = None
            if open_steps:
                step = open_steps[0]
                next_step = {
                    "id": str(step["id"]),
                    "title": step["title"],
                    "due_date": step["due_date"].isoformat() if step["due_date"] else None,
                }
            summary = {
                "id": str(goal.id),
                "title": goal.title,
                "next_step": next_step,
                "steps_open": len(open_steps),
            }
        # Same restore discipline as backstop_service_context: rollback already
        # undoes SET LOCAL, so never issue restoration SQL on a broken txn.
        if connection.vendor == "postgresql" and not connection.needs_rollback:
            with connection.cursor() as cur:
                cur.execute(
                    "SELECT set_config('app.tenant_id', %s, true), set_config('app.service_role', %s, true)",
                    [previous_tenant or "", previous_service or ""],
                )
    return summary


def project_notes_all(goal):
    """Live notes with redundant goal/step/author scoping as an application backstop.

    Unfiltered by reports: only for author/owner writes and existence checks —
    never use to show notes to a reader.
    """
    from .models import SharedGoalStepNote

    return SharedGoalStepNote.objects.filter(
        shared_goal=goal, step__shared_goal=goal, author__shared_goal=goal, deleted_at__isnull=True
    )


def project_notes_visible(goal, viewer):
    """Live notes, excluding reports by this viewer and blocks in either direction."""
    return (
        project_notes_all(goal)
        .exclude(author__tenant_id__in=blocked_counterpart_ids(viewer, as_subquery=True))
        .exclude(
            id__in=ContentReport.objects.filter(
                reporter_tenant_id=_tenant_id(viewer), target_kind="project_note", status="hidden"
            ).values("project_note_id")
        )
    )


def _note_write_metadata(actor):
    from .models import SharedGoalStepNote

    return SharedGoalStepNote.objects.filter(
        deleted_at__isnull=True,
        shared_goal_id__in=_active_memberships(actor).values("shared_goal_id"),
        step__shared_goal_id=F("shared_goal_id"),
        author__shared_goal_id=F("shared_goal_id"),
    ).values("id", "shared_goal_id", "author_id", "author__role", "author__status")


def project_note_photos_all(goal):
    from .models import SharedGoalStepNotePhoto

    return SharedGoalStepNotePhoto.objects.filter(note__in=project_notes_all(goal))


def project_note_photos(goal, *, viewer):
    from .models import SharedGoalStepNotePhoto

    return SharedGoalStepNotePhoto.objects.filter(note__in=project_notes_visible(goal, viewer))


def notes_for_display(goal, *, step, viewer):
    """Eager metadata only; listing notes must never load stored photo bytes."""
    return (
        project_notes_visible(goal, viewer)
        .filter(step=step)
        .select_related("author")
        .prefetch_related(Prefetch("photos", queryset=project_note_photos_all(goal).defer("image")))
    )


def note_profiles(notes):
    return {p.tenant_id: p for p in NeighborProfile.objects.filter(tenant_id__in={n.author.tenant_id for n in notes})}


def newest_shared_notes(goal, *, viewer, with_cursor=False):
    """Newest three per step in one metadata-only query, including the photo count."""
    return (
        project_notes_visible(goal, viewer)
        .annotate(
            photo_count=Count("photos"),
            position=Window(
                expression=RowNumber(),
                partition_by=[F("step_id")],
                order_by=[F("created_at").desc(), F("id").desc()],
            ),
        )
        .filter(position__lte=3)
        .order_by("step_id", "-created_at", "-id")
        .values(
            "step_id",
            "text",
            "author_id",
            "photo_count",
            *(["created_at", "author__tenant__neighbor_profile__handle"] if with_cursor else []),
        )
    )


def create_note(goal, step, author, text, prepared):
    from .models import SharedGoalStepNotePhoto

    note = project_notes_all(goal).create(shared_goal=goal, step=step, author=author, text=text)
    SharedGoalStepNotePhoto.objects.bulk_create(
        [
            SharedGoalStepNotePhoto(note=note, image=jpeg, width=width, height=height, order=order)
            for order, (jpeg, width, height) in enumerate(prepared)
        ]
    )
    return note


def project_milestones(goal):
    from .models import SharedGoalMilestone

    return SharedGoalMilestone.objects.filter(shared_goal=goal)


def project_assignments(goal):
    from .models import SharedGoalStepAssignment

    return SharedGoalStepAssignment.objects.filter(step__shared_goal=goal, membership__shared_goal=goal)


def my_open_project_asks(tenant):
    """Unanswered asks addressed to ``tenant`` on open steps of active projects it has
    joined (an invitee answers the invitation first)."""
    from .models import SharedGoalStepAssignment

    return SharedGoalStepAssignment.objects.filter(
        membership_id__in=authorize_mission(tenant, A.HOME, {}).values("pk"),
        membership__shared_goal_id=F("step__shared_goal_id"),
        status="asked",
        step__status__in=["open", "in_progress"],
        step__shared_goal__status="active",
    )


def due_nudge_candidates():
    """Accepted owners of open, dated steps in active projects (the hourly
    "due tomorrow" sweep narrows by each owner's local time)."""
    from .models import SharedGoalStepAssignment

    return (
        SharedGoalStepAssignment.objects.filter(
            status="accepted",
            membership__status="active",
            membership__muted=False,
            membership__user_id=F("membership__tenant__user_id"),
            membership__shared_goal_id=F("step__shared_goal_id"),
            step__status__in=["open", "in_progress"],
            step__due_date__isnull=False,
            step__shared_goal__status="active",
        )
        .select_related("step", "step__shared_goal", "membership", "membership__user", "membership__tenant")
        .defer("membership__tenant__cron_jobs_snapshot", "membership__tenant__openclaw_migration")
    )


def claim_due_nudge(tenant, assignment_id, due) -> bool:
    """Compare-and-set: True only for the one run that records this due date."""
    return bool(
        due_nudge_candidates()
        .filter(
            id=assignment_id, step__due_date=due, membership_id__in=authorize_mission(tenant, A.LINKED, {}).values("pk")
        )
        .exclude(due_nudged_for=due)
        .update(due_nudged_for=due)
    )


def still_yours_candidates(now):
    """Owners of open steps 2–16 days past due who haven't been asked "still yours?"
    for that due date (the sweep narrows to 3–14 days in each owner's local time)."""
    from datetime import timedelta

    from django.db.models import F

    today = now.date()
    return (
        due_nudge_candidates()
        .filter(step__due_date__lte=today - timedelta(days=2), step__due_date__gte=today - timedelta(days=16))
        .exclude(still_yours_nudged_for=F("step__due_date"))
        .order_by("step__due_date", "id")
    )


def claim_still_yours_nudge(tenant, assignment_id, due) -> bool:
    """Compare-and-set: True only for the one run that records this overdue date."""
    return bool(
        due_nudge_candidates()
        .filter(
            id=assignment_id, step__due_date=due, membership_id__in=authorize_mission(tenant, A.LINKED, {}).values("pk")
        )
        .exclude(still_yours_nudged_for=due)
        .update(still_yours_nudged_for=due)
    )


def _same_tenant_task_links(links):
    """Check persisted ownership even under service RLS. Never log private fields."""
    same_tenant = Q(task__tenant_id=F("membership__tenant_id"))
    if links.exclude(same_tenant).exists():
        logger.warning("project_task_tenant_mismatch")
    # The projection itself must enforce this, independently of the diagnostic.
    return links.filter(same_tenant)


def my_linked_step_tasks(membership):
    """This member's own accepted step assignments that carry a private journal Task."""
    from .models import SharedGoalStepAssignment

    links = SharedGoalStepAssignment.objects.filter(
        membership=membership,
        membership__tenant_id=membership.tenant_id,
        step__shared_goal_id=membership.shared_goal_id,
        status="accepted",
        task__isnull=False,
    )
    return _same_tenant_task_links(links)


def project_dependencies(goal):
    from .models import SharedGoalStepDependency

    return SharedGoalStepDependency.objects.filter(blocker__shared_goal=goal, blocked__shared_goal=goal)


def _own_goal_titles(viewer, goal_ids):
    """``(id, title)`` of the VIEWER's own journal Goals (never another tenant's)."""
    from apps.journal.models import Goal

    return Goal.objects.filter(id__in=goal_ids, tenant_id=_tenant_id(viewer)).values_list("id", "title")


def _step_snapshot_fields(row):
    fields = {key: row[key] for key in STEP_COLUMNS}
    if row["hide_proof"]:
        fields["done_note"] = fields["done_link"] = ""
    return fields


@planned
def project_snapshot(goal, *, viewer) -> ReadPlan:
    """Eager control-plane data; mute and archive preferences are private to the viewer.

    Pure projection cannot lazily read a Task. The caller has checked membership.
    """
    viewer_id = _tenant_id(viewer)
    blocked = blocked_counterpart_ids(viewer, as_subquery=True)
    visible_notes = Q(notes__id__in=project_notes_visible(goal, viewer).values("id"))
    memberships = mission_memberships().filter(shared_goal=goal)
    members = memberships.annotate(finish_asked=Exists(recent_finish_asks(goal, viewer_id))).values(
        "id", "tenant_id", "role", "status", "muted", "archived_at", "linked_goal_id", "finish_asked"
    )
    assignments = project_assignments(goal).values(*ASSIGNMENT_FIELDS, hide_note=Q(membership__tenant_id__in=blocked))
    milestone_rows = project_milestones(goal).values(*MILESTONE_COLUMNS, "created_by_id")
    profile_rows = NeighborProfile.objects.filter(tenant_id__in=memberships.values("tenant_id"))
    own_goal_titles = _own_goal_titles(viewer, memberships.filter(tenant_id=viewer_id).values("linked_goal_id"))
    step_rows = (
        project_steps(goal)
        .annotate(
            notes_count=Count("notes", filter=visible_notes),
            last_note_at=Max("notes__created_at", filter=visible_notes),
        )
        .values(
            *STEP_COLUMNS,
            "created_by_id",
            "completed_by_id",
            "review_set_by_id",
            "reviewed_by_id",
            hide_proof=Q(completed_by_id__in=blocked),
        )
    )
    edges = project_dependencies(goal).order_by("id").values(*EDGE_FIELDS)
    yield [members, assignments, milestone_rows, profile_rows, own_goal_titles, step_rows, edges]

    members, assignments = list(members), list(assignments)
    viewer_member = next((m for m in members if m["tenant_id"] == viewer_id and m["status"] == "active"), None)
    if viewer_member is None:
        raise NotFound("No such mission.")
    viewer_role, viewer_membership_id = viewer_member["role"], viewer_member["id"]
    assignments_by_step = {}
    for assignment in assignments:
        if assignment.pop("hide_note"):
            assignment["note"] = ""
        assignments_by_step.setdefault(assignment["step_id"], []).append(assignment)
    milestones = [
        {
            **{key: row[key] for key in MILESTONE_COLUMNS},
            "can_edit": goal.status != "achieved" and can_edit_milestone(viewer_role, viewer_id, row["created_by_id"]),
        }
        for row in milestone_rows
    ]
    profiles = {p.tenant_id: p for p in profile_rows}
    linked_goal_titles = dict(own_goal_titles)
    membership_by_tenant = {m["tenant_id"]: m["id"] for m in members}
    roster = []
    for member in members:
        profile = profiles.get(member["tenant_id"])
        person = {
            "id": member["id"],
            "role": member["role"],
            "status": member["status"],
            "can_remove": goal.status != "achieved"
            and can_remove_member(viewer_role, member["role"], member["status"]),
            "can_cancel_invite": goal.status != "achieved" and can_cancel_invite(viewer_role, member["status"]),
            "handle": profile.handle if profile else None,
            "display_name": profile.display_name if profile else "Neighbor",
            "hue": profile.avatar_hue if profile else 210,
            "photo_url": photo_url(profile),
        }
        if member["id"] == viewer_membership_id:
            person.update(
                muted=member["muted"],
                archived=member["archived_at"] is not None,
                finish_asked=bool(member["finish_asked"]),
                linked_goal_id=member["linked_goal_id"],
                linked_goal_title=linked_goal_titles.get(member["linked_goal_id"]),
            )
        roster.append(person)
    return {
        "mission_id": goal.id,
        "title": goal.title,
        "description": goal.description,
        "status": "finished" if goal.status == "achieved" else goal.status,
        "finished_at": goal.achieved_at,
        "version": goal.version,
        "target_date": goal.target_date,
        "viewer_membership_id": viewer_membership_id,
        "members": roster,
        "milestones": milestones,
        # Tenant ids never leave the server: who completed a step is reported as their
        # membership id in this project.
        "steps": [
            {
                **_step_snapshot_fields(row),
                "can_edit": editable,
                "can_delete": editable,
                "completed_by_membership_id": membership_by_tenant.get(row["completed_by_id"]),
                "reviewed_by_membership_id": membership_by_tenant.get(row["reviewed_by_id"]),
                "review_set_by_membership_id": membership_by_tenant.get(row["review_set_by_id"]),
            }
            for row in step_rows
            for editable in [
                goal.status != "achieved"
                and can_edit_step(
                    viewer_role,
                    viewer_id,
                    viewer_membership_id,
                    row["created_by_id"],
                    assignments_by_step.get(row["id"], []),
                )
            ]
        ],
        "assignments": assignments,
        "edges": list(edges),
    }


def assignment_for_task(task):
    """Trusted receiver lookup: exact task link AND accepted active tenant owner."""
    from .models import SharedGoalStepAssignment

    links = SharedGoalStepAssignment.objects.filter(
        task_id=task.id,
        membership__user_id=F("membership__tenant__user_id"),
        task__tenant_id=task.tenant_id,
        membership__shared_goal_id=F("step__shared_goal_id"),
        membership__status="active",
        status="accepted",
    ).exclude(step__shared_goal__status=SharedGoal.Status.ABANDONED)
    return _same_tenant_task_links(links).select_related("step", "membership").first()


def milestone_completion_rows(goal):
    """One aggregate read for all milestone completion counts (bounded at eight)."""
    return project_milestones(goal).annotate(
        step_count=Count("steps"),
        open_count=Count("steps", filter=~Q(steps__status__in=["done", "skipped"])),
    )


# ── Projects v2 assistant (P1c): the user's PRIVATE drafts + proposals ──────────


def my_project_drafts(tenant):
    from django.utils import timezone

    from .models import ProjectDraft

    return ProjectDraft.objects.filter(
        tenant_id=_tenant_id(tenant), published_goal__isnull=True, expires_at__gt=timezone.now()
    )


def my_project_proposals(tenant):
    from .models import PendingProjectAction

    return PendingProjectAction.objects.filter(tenant_id=_tenant_id(tenant), shared_goal__in=missions_for(tenant))


def expire_project_proposals(goal):
    """A finished or deleted project's pending suggestions (every member's) expire."""
    from .models import PendingProjectAction

    PendingProjectAction.objects.filter(shared_goal=goal, status="pending").update(
        status="expired", resolved_at=timezone.now()
    )


def create_project_draft(tenant, **fields):
    from .models import ProjectDraft

    return ProjectDraft.objects.create(tenant_id=_tenant_id(tenant), **fields)


def create_project_proposal(tenant, goal, **fields):
    from .models import PendingProjectAction

    return PendingProjectAction.objects.create(tenant_id=_tenant_id(tenant), shared_goal=goal, **fields)


def my_active_project_memberships(tenant, *, include_finished=False):
    """Projects I have joined that are still active (for the assistant's context)."""
    return (
        mission_memberships()
        .filter(
            tenant_id=_tenant_id(tenant),
            user_id=F("tenant__user_id"),
            status="active",
            shared_goal__status__in=["active", "achieved"] if include_finished else ["active"],
        )
        .select_related("shared_goal")
    )


def my_neighbor_edges_by_handle(tenant) -> dict:
    """``{lowercase @handle: accepted Friendship}`` for the tenant's neighbors."""
    from django.db.models import Q

    viewer = _tenant_id(tenant)
    edges = list(
        Friendship.objects.filter(Q(requester_id=viewer) | Q(addressee_id=viewer), status=Friendship.Status.ACCEPTED)
    )
    other = {str(e.addressee_id if str(e.requester_id) == str(viewer) else e.requester_id): e for e in edges}
    out = {}
    for profile in NeighborProfile.objects.filter(tenant_id__in=list(other)):
        if profile.handle:
            out[profile.handle.lower()] = other[str(profile.tenant_id)]
    return out


# ── Profile photos — NeighborPhoto.objects confined here ────────────────────


def photo_url(profile) -> str | None:
    """The versioned URL clients fetch a person's photo from, or None (no photo).
    A new photo is a new version, so each URL is safe to cache forever."""
    version = getattr(profile, "photo_version", None)
    if not profile or not version:
        return None
    return f"/api/v1/friends/photos/{profile.id}/?v={version}"


def save_photo(profile, jpeg: bytes) -> int:
    """Store (or replace) my photo and bump the version. Returns the new version."""
    with transaction.atomic():
        NeighborPhoto.objects.update_or_create(profile=profile, defaults={"image": jpeg, "content_type": "image/jpeg"})
        profile.photo_version = (profile.photo_version or 0) + 1
        profile.save(update_fields=["photo_version", "updated_at"])
    return profile.photo_version


def delete_photo(profile) -> None:
    """Remove my photo (the bytes too, not just the pointer)."""
    with transaction.atomic():
        NeighborPhoto.objects.filter(profile=profile).delete()
        profile.photo_version = None
        profile.save(update_fields=["photo_version", "updated_at"])


def photo_bytes(profile_id):
    return NeighborPhoto.objects.filter(profile_id=profile_id).values_list("image", "content_type").first()


def _blocked_between(a_id, b_id) -> bool:
    return Friendship.objects.filter(pair_key=compute_pair_key(a_id, b_id), status=Friendship.Status.BLOCKED).exists()


def can_view_photo(viewer, profile) -> bool:
    """Who sees a person's photo: themselves; an accepted neighbor; or someone who
    shares an active circle or project with them. Never after a block (either way)
    and never once the viewer has reported that person's photo."""
    viewer_id, owner_id = _tenant_id(viewer), profile.tenant_id
    if viewer_id == owner_id:
        return True
    if _blocked_between(viewer_id, owner_id):
        return False
    if ContentReport.objects.filter(
        reporter_tenant_id=viewer_id, target_kind="profile_photo", photo_profile=profile
    ).exists():
        return False
    if are_neighbors(viewer_id, owner_id):
        return True
    my_circles = CircleMembership.objects.filter(tenant_id=viewer_id, status="active").values_list(
        "circle_id", flat=True
    )
    if CircleMembership.objects.filter(tenant_id=owner_id, status="active", circle_id__in=my_circles).exists():
        return True
    my_projects = SharedGoalMembership.objects.filter(
        tenant_id=viewer_id, user_id=F("tenant__user_id"), status="active", shared_goal__status="active"
    ).values_list("shared_goal_id", flat=True)
    return SharedGoalMembership.objects.filter(
        tenant_id=owner_id, status__in=["active", "invited"], shared_goal_id__in=my_projects
    ).exists()


# Private StepPrep access: even fellow project members cannot read these rows.
def _tenant_step_preps(tenant):
    """Cleanup must still reach former holders' pages and deleted projects."""
    from .models import StepPrep

    return StepPrep.objects.filter(
        tenant_id=_tenant_id(tenant),
        membership__tenant_id=_tenant_id(tenant),
        membership__user_id=F("membership__tenant__user_id"),
        membership__shared_goal_id=F("step__shared_goal_id"),
    )


def _active_prep_holder():
    from .models import SharedGoalStepAssignment

    accepted = SharedGoalStepAssignment.objects.filter(
        membership_id=OuterRef("membership_id"), step_id=OuterRef("step_id"), status="accepted"
    )
    return Q(Exists(accepted), membership__status="active")


def my_step_preps(tenant):
    return _tenant_step_preps(tenant).filter(_active_prep_holder(), step__shared_goal__in=_available_missions())


def create_step_prep(tenant, membership, step, brief):
    from rest_framework.exceptions import NotFound

    from .models import StepPrep

    if membership.tenant_id != _tenant_id(tenant) or membership.shared_goal_id != step.shared_goal_id:
        raise NotFound("No such project item.")
    return StepPrep.objects.create(tenant_id=_tenant_id(tenant), membership=membership, step=step, brief=brief)


def step_preps_with_unseen_notes(tenant):
    """Select due rows in SQL, without reading every idle preparation's notes."""
    newest = (
        project_notes_visible(OuterRef("step__shared_goal_id"), tenant)
        .filter(step_id=OuterRef("step_id"))
        .order_by("-created_at")
        .values("created_at")[:1]
    )
    return (
        eligible_step_preps(tenant)
        .alias(_newest_note_at=Subquery(newest))
        .filter(
            Q(last_seen_note_at__isnull=True, _newest_note_at__isnull=False)
            | Q(_newest_note_at__gt=F("last_seen_note_at"))
        )
    )


def update_step_prep(tenant, prep, **fields):
    from rest_framework.exceptions import NotFound

    fields["updated_at"] = timezone.now()
    if not my_step_preps(tenant).filter(id=prep.id).update(**fields):
        raise NotFound("No such preparation.")
    for key, value in fields.items():
        setattr(prep, key, value)
    return prep


def publish_step_prep_page(tenant, prep, slug):
    # Keep the signed run version valid for the report following this save.
    my_step_preps(tenant).filter(pk=prep.pk).update(doc_slug=slug)


def delete_step_prep_written_page(tenant, doc):
    from apps.journal.models import Document

    Document.objects.filter(
        tenant_id=_tenant_id(tenant), pk=doc.pk, kind=Document.Kind.PREP, updated_at=doc.updated_at
    ).delete()


def delete_step_prep_pages(tenant, prep_ids):
    from apps.journal.models import Document

    Document.objects.filter(
        tenant_id=_tenant_id(tenant), kind=Document.Kind.PREP, slug__in=[f"step-prep-{pk}" for pk in prep_ids]
    ).delete()


def _step_prep_eligibility():
    return _active_prep_holder() & Q(
        step__status__in=["open", "in_progress"],
        step__shared_goal__status="active",
    )


def eligible_step_preps(tenant):
    """Check current holding independently of whether a prep was manually stopped."""
    return _tenant_step_preps(tenant).filter(_step_prep_eligibility())


def _stop_step_preps(rows):
    """Lock the selected preps and retire only their tenant-scoped pages."""
    from .models import StepPrep

    rows = rows.order_by("id").select_for_update(of=("self",))
    pages = defaultdict(list)
    for prep_id, tenant_id in rows.values_list("id", "tenant_id"):
        pages[tenant_id].append(prep_id)
    if not pages:
        return 0
    # A previous stop may have cleared doc_slug while RLS hid the page.
    # The prep ID is the last way to find it before a step deletion cascades.
    for tenant_id, ids in pages.items():
        delete_step_prep_pages(tenant_id, ids)
    locked = StepPrep.objects.filter(pk__in=[pk for ids in pages.values() for pk in ids])
    return locked.exclude(status="stopped", doc_slug="").update(
        status="stopped", doc_slug="", updated_at=timezone.now()
    )


@transaction.atomic(savepoint=False)
def retire_step_preps(goal, step_ids, *, membership=None):
    """After authorization, retire selected holdings. None selects every step in the project."""
    from .models import StepPrep

    rows = StepPrep.objects.filter(
        step__shared_goal=goal, membership__shared_goal=goal, tenant_id=F("membership__tenant_id")
    )
    if step_ids is not None:
        rows = rows.filter(step_id__in=step_ids)
    if membership is not None:
        rows = rows.filter(membership=membership)
    # A project owner can end another tenant's holding. Elevate only this
    # cleanup, deriving the private page coordinates from the locked rows.
    with backstop_service_context():
        return _stop_step_preps(rows)


@transaction.atomic
def stop_ineligible_step_preps(tenant):
    """Stop ineligible rows and remove their owner-only pages in bulk."""
    live = _tenant_step_preps(tenant).exclude(status="stopped")
    return _stop_step_preps(live.exclude(_step_prep_eligibility()))
