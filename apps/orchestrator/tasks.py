"""Tasks for async provisioning/deprovisioning (executed via QStash)."""

import time
from datetime import UTC, datetime

import httpx

from .services import (
    bump_openclaw_version_for_tenant,
    deprovision_tenant,
    provision_tenant,
    repair_stale_tenant_provisioning,
    seed_cron_jobs,
    update_tenant_config,
)


def close_expired_helpers() -> dict:
    """Recover undelivered helpers even when their runtime container is gone."""
    from apps.router.helper_runs import close_expired_helpers as sweep

    return sweep()


def provision_tenant_task(tenant_id: str) -> None:
    """Provision an OpenClaw instance for a tenant."""
    provision_tenant(tenant_id)


def deprovision_tenant_task(tenant_id: str) -> None:
    """Deprovision a tenant's OpenClaw instance."""
    deprovision_tenant(tenant_id)


def update_tenant_config_task(tenant_id: str) -> None:
    """Update an active tenant's OpenClaw container config."""
    update_tenant_config(tenant_id)


def bump_openclaw_atomic_per_tenant_task(tenant_id: str, target_version: str, image_tag: str) -> None:
    """Atomic per-tenant OC version bump (config + image + DB) for fleet rollout.

    QStash fan-out target for the rollout-atomic-bump endpoint. Each task
    runs in <30s wall-time so it stays well within the gunicorn 300s
    request budget — unlike a sequential management command call which
    would time out for any fleet >10 tenants.

    Idempotent: skips if tenant is already at target_version (the most
    likely cause is a duplicate QStash delivery from retry).
    """
    from django.conf import settings

    from apps.tenants.models import Tenant

    try:
        tenant = Tenant.objects.get(id=tenant_id)
    except Tenant.DoesNotExist:
        return  # Tenant deprovisioned between endpoint and task — no-op.

    if tenant.openclaw_version == target_version and tenant.container_image_tag == image_tag:
        return  # Already at target; QStash retry or stale enqueue.

    if tenant.status != Tenant.Status.ACTIVE or not tenant.container_id:
        return  # Suspended / deprovisioning — out of scope.

    registry = getattr(settings, "AZURE_ACR_SERVER", "nbhdunited.azurecr.io")
    bump_openclaw_version_for_tenant(tenant, target_version, image_tag, registry)


def seed_cron_jobs_task(tenant_id: str) -> None:
    """Seed cron job definitions into a tenant's running OpenClaw container."""
    seed_cron_jobs(tenant_id)


def repair_stale_tenant_provisioning_task(limit: int = 50) -> dict:
    """Repair stale tenant provisioning states in a safe, idempotent sweep."""
    return repair_stale_tenant_provisioning(limit=limit, dry_run=False)


def hibernate_suspended_task() -> dict:
    """Hibernate all suspended tenant containers (deactivate revisions)."""
    from apps.orchestrator.azure_client import hibernate_container_app
    from apps.tenants.models import Tenant

    tenants = Tenant.objects.filter(
        status=Tenant.Status.SUSPENDED,
    ).exclude(container_id="")

    hibernated = 0
    failed = 0
    for tenant in tenants:
        try:
            hibernate_container_app(tenant.container_id)
            hibernated += 1
        except Exception:
            failed += 1

    return {"hibernated": hibernated, "failed": failed, "total": tenants.count()}


def resume_tenant_crons_task(tenant_id: str) -> dict:
    """Re-enable a reactivated tenant's crons after the container has woken.

    Enqueued (delayed ~30s) by ``handle_checkout_completed`` so the freshly
    woken container's gateway has time to boot before we hit
    ``cron.list`` / ``cron.update``. QStash retries handle any residual
    cold-start. Running this synchronously from the Stripe webhook was the
    original shape of issue #540 — the gateway is reliably not ready
    inside the webhook's ~10s budget.

    Idempotent: ``resume_tenant_crons`` only flips crons where
    ``enabled=False`` to ``True``, so duplicate QStash deliveries
    (signature retries, reactivation re-fire) are no-ops on the second
    call.
    """
    import logging

    from apps.cron.suspension import resume_tenant_crons
    from apps.tenants.models import Tenant

    logger = logging.getLogger(__name__)

    tenant = Tenant.objects.filter(id=tenant_id).first()
    if not tenant:
        return {"enabled": 0, "already_enabled": 0, "errors": 0, "job_names": []}
    if not tenant.container_fqdn:
        return {"enabled": 0, "already_enabled": 0, "errors": 0, "job_names": []}

    result = resume_tenant_crons(tenant)
    logger.info(
        "resume_tenant_crons_task: tenant %s — enabled=%d already_enabled=%d errors=%d",
        str(tenant_id)[:8],
        result.get("enabled", 0),
        result.get("already_enabled", 0),
        result.get("errors", 0),
    )
    return result


def _stamp_config_applied(tenant_id: str) -> bool:
    """Advance ``config_version`` to ``pending_config_version`` + stamp applied_model.

    Shared by ``apply_single_tenant_config_task`` and, after the image bump,
    ``apply_single_tenant_image_task``. Stamps only when the tenant is still
    ACTIVE with a container — mirroring the write guard in
    ``update_tenant_config``, which silently skips the file-share write
    otherwise. Advancing ``config_version`` when no write happened would falsely
    mark the change applied and strand it, since every re-queue path
    (apply_pending_configs, billing reactivation, idle-wake reconcile, manual
    force_apply) gates on ``pending > config``.

    Returns ``True`` when the stamp landed (a real write is presumed to have
    happened), ``False`` when it was skipped so the caller can leave
    ``pending_config_version`` ahead for the natural re-queue paths to retry.
    A no-op advance when ``pending == config`` (image-stale but config-current
    tenants) is harmless.
    """
    from django.db import models as db_models
    from django.utils import timezone as tz

    from apps.tenants.models import Tenant

    tenant = Tenant.objects.filter(id=tenant_id).first()
    if not tenant or tenant.status != Tenant.Status.ACTIVE or not tenant.container_id:
        return False

    Tenant.objects.filter(id=tenant_id).update(
        config_version=db_models.F("pending_config_version"),
        config_refreshed_at=tz.now(),
        applied_model=tenant.preferred_model,
        applied_model_at=tz.now(),
    )
    return True


def apply_single_tenant_config_task(tenant_id: str, _is_followup_retry: bool = False) -> None:
    """Apply pending config for a single tenant (enqueued by apply-pending-configs).

    Only tenants whose image is ALREADY current reach this task — a plain
    file-share config write (model swap, cron-prompt edit) that the running
    image already understands. Tenants that also need an image bump are routed
    to ``apply_single_tenant_image_task`` instead, which updates the image
    FIRST and writes the config afterwards (see that task for why the order
    matters).

    Two-stage flow:
      1. Regenerate ``openclaw.json`` and write it to the file share.
      2. Advance ``config_version`` and stamp ``applied_model`` — but only when
         a real write happened (``_stamp_config_applied`` mirrors the
         ACTIVE/container guard in ``update_tenant_config``).

    Config takes effect on the container's next read of the share. Contrary to
    the original 2026.5.7 assumption that a changed config was inert until the
    next restart, the fleet now runs OpenClaw 2026.5.28, which re-reads the
    changed ``openclaw.json`` on the share and validates it live. That is
    exactly why a config referencing image-version-specific plugin dirs must
    never be written ahead of the image that provides them (incident
    2026-07-03) — the routing above keeps such configs out of this task.
    Hibernated tenants pick up the file at wake.

    The ``_is_followup_retry`` arg is kept for compatibility with any
    in-flight QStash deliveries enqueued by the previous reload-loop
    code path; it is accepted but no longer drives any retry behavior.
    """
    import logging

    from apps.tenants.models import Tenant

    logger = logging.getLogger(__name__)

    tenant = Tenant.objects.filter(id=tenant_id).first()
    if not tenant:
        return

    if tenant.config_version >= tenant.pending_config_version:
        return

    try:
        update_tenant_config(tenant_id)
    except Exception:
        logger.exception("apply_single_tenant_config failed for %s", tenant_id)
        return

    tenant.refresh_from_db()

    # Stamp config_version only when a real write happened. update_tenant_config
    # silently skips the file-share write when the tenant is no longer ACTIVE or
    # has lost its container; stamping anyway would falsely mark the change
    # applied and strand it.
    if not _stamp_config_applied(tenant_id):
        logger.info(
            "Config write skipped for tenant %s (not ACTIVE / no container) — "
            "leaving pending_config_version ahead for retry",
            str(tenant_id)[:8],
        )
        return

    if tenant.hibernated_at:
        logger.info(
            "Config written for hibernated tenant %s — wake will pick it up",
            str(tenant_id)[:8],
        )
    else:
        logger.info(
            "Config written for tenant %s — next container read picks it up",
            str(tenant_id)[:8],
        )


def apply_single_tenant_image_task(tenant_id: str, desired_tag: str) -> None:
    """Update a single tenant's container image (enqueued by apply-pending-configs).

    Ordered flow — IMAGE BEFORE CONFIG:
      1. Snapshot current crons from the running container → PostgreSQL
      2. Update the container image (triggers restart, wipes SQLite)
      3. Write the tenant's config against the NEW image's schema + stamp
         ``config_version``
      4. Schedule a delayed cron restore from the snapshot

    Why image before config (incident 2026-07-03): the regenerated config can
    reference plugin dirs / features that exist ONLY in the new image. The
    fleet runs OpenClaw 2026.5.28, which re-reads a changed ``openclaw.json``
    on the share live (not only at restart), so writing the new config while
    the OLD image is still the active revision makes that image reject it
    ("plugin path not found") and swap in ``openclaw.json.last-good`` — leaving
    even the new image booting on stale config. ``apply_pending_configs`` routes
    config-pending image-stale tenants here (skipping the immediate config
    write) precisely so this task can order the two writes correctly.
    """
    import logging

    from django.conf import settings as django_settings
    from django.utils import timezone

    from apps.orchestrator.azure_client import update_container_image
    from apps.tenants.models import Tenant

    logger = logging.getLogger(__name__)

    tenant = Tenant.objects.filter(id=tenant_id).select_related("user").first()
    if not tenant or not tenant.container_id:
        return

    if tenant.hibernated_at:
        logger.info("Skipping image update for hibernated tenant %s", tenant_id[:8])
        return

    # Idempotency: a duplicate QStash delivery (signature retry, re-enqueue)
    # must not re-push an image the tenant is already running. Re-bumping the
    # same tag derives the same Azure revision suffix and can wedge a
    # single-revision Container App ("revision with suffix already exists").
    # The caller already filters to container_image_tag != desired_tag; this is
    # the defense-in-depth guard at the task boundary.
    if tenant.container_image_tag == desired_tag:
        logger.info(
            "apply_single_tenant_image: tenant %s already on %s — skipping (idempotent)",
            tenant_id[:8],
            desired_tag,
        )
        return

    # A tag whose refresh already failed its boot health check (and was
    # reverted) is not retried automatically; see verify_wake_image_refresh_task.
    if desired_tag == (tenant.image_refresh_blocked_tag or ""):
        logger.info("apply_single_tenant_image: %s is blocked for tenant %s — skipping", desired_tag, tenant_id[:8])
        return

    # Phase 1: Snapshot current cron state before the restart wipes SQLite.
    # 9.4 skips it: the gateway list is gated and the post-image restore
    # republishes the signed file instead of replaying a snapshot.
    from apps.cron.share_cron_sync import tenant_uses_file_cron_sync

    if not tenant_uses_file_cron_sync(tenant):
        try:
            from apps.cron.gateway_client import invoke_gateway_tool
            from apps.orchestrator.services import _extract_cron_jobs

            result = invoke_gateway_tool(tenant, "cron.list", {"includeDisabled": True})
            jobs = _extract_cron_jobs(result)
            if jobs is not None:
                Tenant.objects.filter(id=tenant_id).update(
                    cron_jobs_snapshot={
                        "jobs": jobs,
                        "snapshot_at": timezone.now().isoformat(),
                        "trigger": "pre-image-update",
                        "image_tag": desired_tag,
                    },
                )
                logger.info(
                    "Pre-image cron snapshot saved for tenant %s (%d jobs)",
                    tenant_id[:8],
                    len(jobs),
                )
        except Exception:
            logger.warning(
                "Pre-image cron snapshot failed for tenant %s (proceeding — will fall back to seed)",
                tenant_id[:8],
                exc_info=True,
            )

    # Phase 2: Update the container image.
    desired_image = f"{django_settings.AZURE_ACR_SERVER}/nbhd-openclaw:{desired_tag}"
    version_changed = False
    # The image Azure is serving now, for the boot health check's revert.
    try:
        from apps.orchestrator.hibernation import _live_openclaw_image

        previous_image = _live_openclaw_image(tenant.container_id)
    except Exception:
        previous_image = None
    try:
        update_container_image(tenant.container_id, desired_image)
        # Keep openclaw_version (config SCHEMA) in lockstep with the image we
        # just deployed. The config generator keys schema off openclaw_version;
        # moving the image without moving the version leaves the tenant on a
        # stale-schema config the new image rejects ("agents.defaults: Invalid
        # input") → crash loop. Mirrors bump_openclaw_version_for_tenant /
        # the wake path (incident 2026-06-17).
        from apps.orchestrator.tool_policy import openclaw_version_for_image_tag

        new_version = openclaw_version_for_image_tag(desired_tag)
        image_update = {"container_image_tag": desired_tag}
        version_changed = bool(new_version) and tenant.openclaw_version != new_version
        if version_changed:
            image_update["openclaw_version"] = new_version
        Tenant.objects.filter(id=tenant_id).update(**image_update)
    except Exception:
        logger.exception("apply_single_tenant_image failed for %s", tenant_id)
        return
    finally:
        # The idle sweep can finish after our initial awake check. A new
        # single-mode revision auto-activates, even if the LRO later raises.
        # Follow Azure conservatively: leave this tenant eligible for normal
        # idle hibernation, and let a successful image prove readiness. No
        # transaction/lock spans Azure; do not overwrite wake bookkeeping.
        overlapped_hibernation = Tenant.objects.filter(pk=tenant.pk, hibernated_at__isnull=False).update(
            hibernated_at=None
        )
        if overlapped_hibernation:
            logger.warning(
                "apply_single_tenant_image: tenant %s hibernated during image push — cleared hibernated_at",
                tenant_id[:8],
            )
            # Hibernation disabled legacy gateway jobs. Snapshot restore alone
            # skips existing names, so explicitly resume them after boot, also
            # on partial Azure failure. File-sync tenants resume from their file.
            from apps.cron.publish import publish_task as publish_qstash_task

            try:
                publish_qstash_task(
                    "restore_crons_after_image_update",
                    tenant_id,
                    resume_hibernated_crons=True,
                    delay_seconds=90,
                    idempotency_key=f"post-image-restore-{tenant_id}-{desired_tag}",
                )
            except Exception:
                logger.warning("Failed to schedule post-image cron resume for %s", tenant_id[:8], exc_info=True)

    # Now that the container is running the new image, (re)generate the
    # tenant's config against the new schema and write it to the file share.
    # This is deliberately AFTER update_container_image — see the incident note
    # in this task's docstring. We regenerate UNCONDITIONALLY (not just when
    # openclaw_version changed) because a same-version image rebuild can still
    # add plugin dirs the config now references.
    config_written = False
    try:
        from apps.orchestrator.services import update_tenant_config

        update_tenant_config(tenant_id)
        config_written = True
        logger.info(
            "apply_single_tenant_image: wrote config for %s after image -> %s",
            tenant_id[:8],
            desired_tag,
        )
    except Exception:
        logger.exception("apply_single_tenant_image: config write failed for %s", tenant_id)

    # Stamp config_version only after a real write, mirroring
    # apply_single_tenant_config_task — so a config the operator queued
    # alongside this image bump is marked applied here and not re-written by
    # the next apply_pending_configs cycle. If the write raised, leave
    # pending_config_version ahead for the natural re-queue to retry.
    if config_written:
        _stamp_config_applied(tenant_id)

    # Phase 3: Schedule post-restart cron restore (90s for container startup).
    from apps.cron.publish import publish_task as publish_qstash_task

    # Same-family bumps must prove the new revision boots, or go back to the
    # previous image (2026-09-28: Kiho's traffic moved to a revision that never
    # started). A family change is a migration with its own rollback.
    if previous_image and not version_changed:
        from apps.orchestrator.hibernation import WAKE_IMAGE_VERIFY_DELAY_SECONDS

        try:
            publish_qstash_task(
                "verify_wake_image_refresh",
                tenant_id,
                desired_tag,
                previous_image,
                1,
                delay_seconds=WAKE_IMAGE_VERIFY_DELAY_SECONDS,
            )
        except Exception:
            logger.warning("Failed to schedule image health check for %s", tenant_id[:8], exc_info=True)

    if overlapped_hibernation:
        return  # The overlap path already scheduled the restore, including resume.

    try:
        publish_qstash_task(
            "restore_crons_after_image_update",
            tenant_id,
            delay_seconds=90,
            idempotency_key=f"post-image-restore-{tenant_id}-{desired_tag}",
        )
        logger.info("Scheduled post-image cron restore for tenant %s (90s delay)", tenant_id[:8])
    except Exception:
        logger.warning(
            "Failed to schedule post-image cron restore for %s (non-fatal)",
            tenant_id[:8],
            exc_info=True,
        )


# Cap on per-restore missed-fire triggers. A 24h gap on hourly crons would
# otherwise stampede the gateway; users want the latest of each cron, not
# every back-fire, so we dedupe to "latest missed fire per name" and then
# cap total. 5 covers multiple distinct crons (morning briefing + heartbeat
# + personal question + …) without flooding.
_MAX_MISSED_FIRES_PER_RESTORE = 5


def _compute_missed_cron_fires(
    snapshot_jobs: list[dict],
    snapshot_at,
    now,
) -> dict:
    """For each enabled cron-kind job, return {name: latest_missed_fire_dt}.

    A fire is "missed" if its scheduled time falls in (snapshot_at, now].
    We keep only the latest per cron — users want the most recent morning
    briefing, not 24 of them. Skips ``at`` / ``every`` kinds: ``at`` is
    one-shot (the kind-"at" wake sweep covers it separately — see PR #513)
    and ``every`` lacks the fixed-time semantics that make "missed fire"
    meaningful. Skips agent-managed prefixes (``_sync:``, ``_fuel:``) —
    those are one-shots whose schedule expressions encode specific dates;
    re-firing them after the originating session is over would be wrong.
    """
    from datetime import datetime
    from zoneinfo import ZoneInfo

    try:
        from croniter import croniter
    except ImportError:
        return {}

    missed: dict[str, datetime] = {}

    for job in snapshot_jobs:
        if not isinstance(job, dict) or not job.get("enabled", True):
            continue
        name = job.get("name", "")
        if not name or name.startswith(("_sync:", "_fuel:")):
            continue
        schedule = job.get("schedule")
        if not isinstance(schedule, dict) or schedule.get("kind") != "cron":
            continue
        expr = schedule.get("expr")
        if not isinstance(expr, str) or not expr.strip():
            continue
        tz_name = schedule.get("tz") or "UTC"
        try:
            zone = ZoneInfo(tz_name)
        except Exception:
            continue
        try:
            anchor = snapshot_at.astimezone(zone)
            ceiling = now.astimezone(zone)
            cron = croniter(expr, anchor)
            latest = None
            # croniter has no built-in "latest fire before X"; iterate
            # forward and remember the last fire that lands inside the
            # window. Bounded by the window's actual fire density.
            while True:
                next_dt = cron.get_next(datetime)
                if next_dt > ceiling:
                    break
                if next_dt > anchor:
                    latest = next_dt
        except Exception:
            continue
        if latest is not None:
            missed[name] = latest

    return missed


def _fire_missed_crons_after_restore(*, tenant, snapshot: dict, snapshot_jobs: list[dict]) -> int:
    """Re-fire cron-kind jobs that should have run between snapshot and now.

    OpenClaw 5.7's startup catch-up (``planStartupCatchup`` in
    ``server-cron-*.js``) only fires missed crons when ``lastRunAtMs`` is
    set on the job (via ``allowCronMissedRunByLastRun``). The pre-image
    snapshot strips the entire ``state`` block (see ``_STRIP_FIELDS`` in
    ``restore_crons_after_image_update_task``) so the restored job has no
    ``lastRunAtMs`` — catch-up falls through and the missed fire is
    silently dropped. We compute "what should have fired" from each cron
    expression + ``snapshot_at`` and call ``cron.run`` for the latest one
    per cron, capped to avoid gateway flood.

    See ``project_openclaw_cron_payload_shape.md`` and the 2026-05-11
    evening-check-in incident (cron registered, container awake 59 min,
    but the agent turn never fired because lastRunAtMs was missing).

    Returns the number of missed fires actually triggered.
    """
    import logging
    from datetime import datetime

    from django.utils import timezone as django_tz

    logger = logging.getLogger(__name__)
    tid = str(tenant.id)[:8]

    snapshot_at_str = snapshot.get("snapshot_at")
    if not snapshot_at_str or not snapshot_jobs:
        return 0

    try:
        snapshot_at = datetime.fromisoformat(snapshot_at_str)
    except (ValueError, TypeError):
        logger.warning("Missed-cron catch-up: invalid snapshot_at %r for tenant %s", snapshot_at_str, tid)
        return 0

    if snapshot_at.tzinfo is None:
        # Legacy snapshots may have stored naive ISO strings; interpret as
        # UTC since that's what ``timezone.now().isoformat()`` produces today.

        snapshot_at = snapshot_at.replace(tzinfo=UTC)

    now = django_tz.now()
    if snapshot_at >= now:
        return 0

    missed = _compute_missed_cron_fires(snapshot_jobs, snapshot_at, now)
    if not missed:
        return 0

    # Map name → fresh gateway job id (restore generated new UUIDs).
    # Local re-import keeps test mocks of ``apps.cron.gateway_client.invoke_gateway_tool``
    # working (the patch hits the source module; module-level aliases bind at import time
    # and would shadow the mock).
    from apps.cron.gateway_client import GatewayError, invoke_gateway_tool
    from apps.orchestrator.services import _extract_cron_jobs

    try:
        result = invoke_gateway_tool(tenant, "cron.list", {"includeDisabled": True})
        current_jobs = _extract_cron_jobs(result) or []
    except GatewayError:
        logger.warning(
            "Missed-cron catch-up: cron.list failed for tenant %s — skipping",
            tid,
            exc_info=True,
        )
        return 0

    name_to_id: dict[str, str] = {}
    for j in current_jobs:
        if not isinstance(j, dict):
            continue
        name = j.get("name", "")
        job_id = j.get("id") or j.get("jobId", "")
        if name and job_id and name not in name_to_id:
            name_to_id[name] = job_id

    fired = 0
    for name, fire_time in list(missed.items())[:_MAX_MISSED_FIRES_PER_RESTORE]:
        job_id = name_to_id.get(name)
        if not job_id:
            logger.warning(
                "Missed-cron catch-up: '%s' not in gateway after restore (tenant %s) — skipping",
                name,
                tid,
            )
            continue
        try:
            invoke_gateway_tool(tenant, "cron.run", {"jobId": job_id})
            fired += 1
            logger.info(
                "Missed-cron catch-up: fired '%s' for tenant %s (was due %s)",
                name,
                tid,
                fire_time.isoformat(),
            )
        except GatewayError:
            logger.warning(
                "Missed-cron catch-up: cron.run failed for '%s' on tenant %s",
                name,
                tid,
                exc_info=True,
            )

    if len(missed) > _MAX_MISSED_FIRES_PER_RESTORE:
        logger.info(
            "Missed-cron catch-up: capped at %d of %d for tenant %s (older missed fires dropped)",
            _MAX_MISSED_FIRES_PER_RESTORE,
            len(missed),
            tid,
        )

    return fired


def restore_crons_after_image_update_task(tenant_id: str, *, resume_hibernated_crons: bool = False) -> None:
    """Restore cron jobs from snapshot after a container image update.

    Called ~90s after apply_single_tenant_image_task to give the container
    time to start. Restores every job from the pre-image snapshot with full
    fidelity. Falls back to seed_cron_jobs if the snapshot is missing.
    An image push overlapping hibernation also resumes disabled gateway jobs,
    provided the tenant is still active and awake when this task arrives.
    """
    import logging

    # Deferred import (re-importing names also available at module level) so
    # tests that patch ``apps.cron.gateway_client.invoke_gateway_tool`` /
    # ``GatewayError`` keep working — the local rebind happens at call time
    # and picks up the patched object.
    from apps.cron.gateway_client import GatewayError, invoke_gateway_tool  # noqa: F811
    from apps.orchestrator.config_generator import build_cron_seed_jobs
    from apps.orchestrator.services import _extract_cron_jobs, seed_cron_jobs
    from apps.tenants.models import Tenant

    logger = logging.getLogger(__name__)

    tenant = Tenant.objects.filter(id=tenant_id).select_related("user").first()
    if not tenant or not tenant.container_id:
        return

    if resume_hibernated_crons:
        if tenant.hibernated_at or tenant.status != Tenant.Status.ACTIVE:
            return
        from apps.cron.suspension import resume_tenant_crons

        resume_tenant_crons(tenant)

    # 9.4 gates every gateway cron.* call below. The new container rebuilds its
    # crons at boot from the signed file (Postgres rows + the Fuel set), so
    # republish it once. Not covered: firing crons missed while the container
    # was down — 9.4 has no Django-reachable run-now (see CONTINUITY_oc94_*).
    from apps.cron.share_cron_sync import tenant_uses_file_cron_sync, write_tenant_crons_file

    if tenant_uses_file_cron_sync(tenant):
        count = write_tenant_crons_file(tenant)
        logger.info("Post-image cron restore for tenant %s: republished %d crons (9.4)", tenant_id[:8], count)
        return

    snapshot = getattr(tenant, "cron_jobs_snapshot", None)
    if not snapshot or not isinstance(snapshot, dict) or not snapshot.get("jobs"):
        logger.warning(
            "No cron snapshot for tenant %s — falling back to seed_cron_jobs",
            tenant_id[:8],
        )
        seed_cron_jobs(tenant)
        return

    snapshot_jobs = snapshot["jobs"]

    # Check what's already on the container (may not be empty if the container
    # restored some jobs from its own persistence layer).
    try:
        result = invoke_gateway_tool(tenant, "cron.list", {"includeDisabled": True})
        existing_jobs = _extract_cron_jobs(result) or []
    except GatewayError:
        logger.warning(
            "cron.list failed for tenant %s — container may still be starting, falling back to seed",
            tenant_id[:8],
            exc_info=True,
        )
        seed_cron_jobs(tenant)
        return

    existing_names = {j.get("name", "").lower() for j in existing_jobs if isinstance(j, dict)}

    # System crons live in postgres (CronJob rows) for postgres-canonical
    # tenants. We rely on the signal-driven ``regenerate_tenant_crons`` task
    # (enqueued at the end of this function) to push them to the gateway
    # with current seed shape — restoring them from the snapshot here would
    # re-propagate whatever stale payload OC had at snapshot time (the
    # 2026-05-13 canary incident: snapshot captured stale ``anthropic-cli/...``
    # model on Morning Briefing and we kept pushing it back across image swaps).
    system_cron_names = {j["name"].lower() for j in build_cron_seed_jobs(tenant) if j.get("name")}

    # Gateway-internal fields that cron.add rejects
    _STRIP_FIELDS = {"id", "jobId", "createdAt", "state", "createdAtMs", "updatedAtMs", "nextRunAtMs", "runningAtMs"}

    # Deduplicate within snapshot (dirty snapshots may have duplicate names).
    # Skip system crons — postgres is canonical for those.
    seen_names: set[str] = set()
    jobs_to_restore: list[dict] = []
    for job in snapshot_jobs:
        if not isinstance(job, dict) or not job.get("name"):
            continue
        name = job["name"]
        # Never restore _fuel:* from the snapshot. The fuel reconciler
        # (regenerate_fuel_crons, called right after this) is the source of
        # truth for the _fuel: namespace and rebuilds it from Postgres — so a
        # snapshot captured while stale rename/duplicate orphans were present
        # would otherwise re-inject them on every wake, fighting the reconciler.
        # (_sync:* IS restored here on purpose — it's agent-owned, not reconciled.)
        if name.startswith("_fuel:"):
            continue
        lower_name = name.lower()
        if lower_name in system_cron_names:
            continue
        if lower_name in seen_names or lower_name in existing_names:
            continue
        seen_names.add(lower_name)
        jobs_to_restore.append(job)

    restored = 0
    errors = 0
    for job in jobs_to_restore:
        clean_job = {k: v for k, v in job.items() if k not in _STRIP_FIELDS}
        if resume_hibernated_crons:
            # The pre-image snapshot may itself have raced cron suspension.
            # Match resume_tenant_crons for jobs lost in the revision swap too.
            clean_job["enabled"] = True
        try:
            invoke_gateway_tool(tenant, "cron.add", {"job": clean_job})
            restored += 1
        except GatewayError as exc:
            logger.warning(
                "Failed to restore cron '%s' for tenant %s: %s",
                job.get("name"),
                tenant_id[:8],
                exc,
            )
            errors += 1

    # System cron convergence: explicitly enqueue a reconcile so the new
    # container picks up the postgres-canonical state right away. Without
    # this, system crons would fire from whatever OC loaded from jobs.json
    # on the share until the next signal-driven sweep — a 22:00 UTC
    # morning briefing could fire stale during the post-boot window.
    # Idempotency key dedup'd with the signal-driven reconcile that fires
    # at the next CronJob.save.
    if getattr(tenant, "postgres_cron_canonical", False):
        try:
            from apps.cron.publish import publish_task

            publish_task(
                "regenerate_tenant_crons",
                tenant_id,
                idempotency_key=f"regen-cron-post-image-{tenant_id}",
                delay_seconds=5,
            )
        except Exception:
            logger.warning(
                "Failed to enqueue post-image reconcile for %s (non-fatal)",
                tenant_id[:8],
                exc_info=True,
            )

    # Re-fire any cron-kind jobs that should have run while the container
    # was down between snapshot capture and now. The pre-image snapshot
    # strips ``state`` (including ``lastRunAtMs``), so OpenClaw 5.7's
    # startup catch-up — gated by ``lastRunAtMs`` via ``allowCronMissedRunByLastRun``
    # in ``planStartupCatchup`` — silently skips the missed fire. Closing the
    # gap manually here is the smallest correct fix. See
    # ``project_openclaw_cron_payload_shape.md`` and the 2026-05-11 evening
    # check-in incident: cron registered in runtime, container awake 59 min,
    # but the agent turn never fired because the missed window was dropped.
    missed_fired = _fire_missed_crons_after_restore(
        tenant=tenant,
        snapshot=snapshot,
        snapshot_jobs=snapshot_jobs,
    )

    # Rebuild _fuel:* from Postgres truth for ANY fuel tenant. The session
    # flow's crons aren't in the snapshot (filtered by prefix at capture); the
    # legacy flow's may be, but regenerate_fuel_crons owns the whole namespace
    # now and reaps whatever the restore loop above re-added that isn't the
    # canonical desired set — so this both rebuilds and de-dupes on every wake.
    if getattr(tenant, "fuel_enabled", False):
        try:
            from apps.orchestrator.fuel_cron import regenerate_fuel_crons

            regenerate_fuel_crons(tenant)
        except Exception:
            logger.warning(
                "Post-image Fuel cron regen failed for %s (non-fatal)",
                tenant_id[:8],
                exc_info=True,
            )

    logger.info(
        "Post-image cron restore for tenant %s: %d restored, %d errors, %d already present, "
        "%d missed-fires triggered (snapshot had %d)",
        tenant_id[:8],
        restored,
        errors,
        len(existing_names),
        missed_fired,
        len(snapshot_jobs),
    )


def broadcast_single_tenant_task(tenant_id: str, message: str) -> None:
    """Send a one-off agent-driven message to a single tenant's user.

    Posts directly to the container's /v1/chat/completions endpoint —
    the same path used by the Telegram poller and LINE webhook.
    The agent processes the prompt and messages the user via
    nbhd_send_to_user.
    """
    import logging

    from apps.tenants.models import Tenant

    logger = logging.getLogger(__name__)

    tenant = Tenant.objects.filter(id=tenant_id).select_related("user").first()
    if not tenant or not tenant.container_fqdn:
        return

    if not tenant.has_entitlement or tenant.status != Tenant.Status.ACTIVE:
        logger.info("Broadcast skipped for tenant %s (no entitlement)", tenant_id[:8])
        return

    url = f"https://{tenant.container_fqdn}/v1/chat/completions"
    from apps.cron.gateway_client import get_gateway_token_for_tenant

    gateway_token = get_gateway_token_for_tenant(tenant)

    user_tz = getattr(tenant.user, "timezone", None) or "UTC"

    try:
        resp = httpx.post(
            url,
            json={
                "model": "openclaw",
                "messages": [{"role": "user", "content": message}],
            },
            headers={
                "Authorization": f"Bearer {gateway_token}",
                "X-User-Timezone": user_tz,
            },
            timeout=120.0,
        )
        resp.raise_for_status()
        logger.info("Broadcast sent to tenant %s", tenant_id[:8])
    except httpx.TimeoutException:
        logger.error("Broadcast timeout for tenant %s", tenant_id[:8])
    except httpx.HTTPStatusError as e:
        logger.error(
            "Broadcast failed for tenant %s: %s %s", tenant_id[:8], e.response.status_code, e.response.text[:200]
        )
    except Exception as e:
        logger.error("Broadcast failed for tenant %s: %s", tenant_id[:8], e)


def hibernate_idle_tenants_task() -> dict:
    """Find active tenants past the configured idle cutoff and hibernate them.

    Excludes tenants with a recent ``cron_wake_at`` so this ten-minute sweep
    doesn't race with ``wake_for_cron_task`` and kill a container right
    when its scheduled cron is about to fire. Without this guard, a
    morning briefing scheduled at the top of the hour was silently killed
    by the same-minute hibernate sweep (canary 2026-05-11 07:00 JST
    incident — wake_for_cron at :56, hibernate-idle at :00 → ManuallyStopped
    at :00:47, briefing never delivered). Cron-wake re-hibernation belongs
    to ``check_cron_wake_idle_task``, which knows about upcoming crons and
    decides correctly. If ``cron_wake_at`` ever gets stuck (QStash drop,
    etc.), the configured idle cutoff still lets us reclaim the container
    — we just defer to the cron-aware path while it's fresh.
    """
    import logging
    from datetime import timedelta

    from django.conf import settings
    from django.db.models import Q
    from django.utils import timezone

    from apps.orchestrator.hibernation import hibernate_idle_tenant, hibernation_exempt_ids, wake_hibernated_tenant
    from apps.tenants.models import Tenant

    logger = logging.getLogger(__name__)

    from django.db import transaction

    cutoff = timezone.now() - timedelta(minutes=settings.TENANT_IDLE_HIBERNATE_MINUTES)

    # Keep-awake list (App Review demo account): never put these to sleep, and
    # wake any that are already asleep so the list takes effect within a sweep.
    exempt_ids = hibernation_exempt_ids()
    exempt_woken = 0
    sleeping_exempt = (
        Tenant.objects.filter(
            id__in=exempt_ids, status=Tenant.Status.ACTIVE, container_id__gt="", hibernated_at__isnull=False
        )
        if exempt_ids
        else []
    )
    for sleeping in sleeping_exempt:
        try:
            if wake_hibernated_tenant(sleeping):
                exempt_woken += 1
                logger.info("hibernate_idle_tenants: woke keep-awake tenant %s", str(sleeping.id)[:8])
        except Exception:
            logger.exception("hibernate_idle_tenants: failed to wake keep-awake tenant %s", str(sleeping.id)[:8])

    hibernated = 0
    failed = 0
    skipped_cron_wake = 0
    skipped_imminent_cron = 0
    # Claim the idle candidates under a SHORT transaction — ``list(...)`` forces
    # the queryset to evaluate while the ``FOR UPDATE`` lock is held, then the
    # lock is released at the ``with`` exit, BEFORE any external work. Holding
    # ``select_for_update`` across the per-tenant Azure / gateway calls would pin
    # a Supavisor (transaction-pooler) backend for the whole sweep and, now that
    # ``app_user`` has ``idle_in_transaction_session_timeout`` set, risk the
    # transaction being reaped mid-sweep on a slow/cold container. Correctness is
    # unchanged: the wake-for-cron race is closed by the live
    # ``_cron_active_or_imminent`` lookahead (300s window ≫ the seconds-long
    # hibernate), not the row lock; the per-tenant ``refresh_from_db`` +
    # ``hibernated_at`` guard prevent double-hibernation across concurrent sweeps.
    with transaction.atomic():
        idle_tenants = list(
            Tenant.objects.filter(
                status=Tenant.Status.ACTIVE,
                container_id__gt="",
                hibernated_at__isnull=True,
            )
            .filter(Q(last_message_at__lt=cutoff) | Q(last_message_at__isnull=True, provisioned_at__lt=cutoff))
            .filter(Q(cron_wake_at__isnull=True) | Q(cron_wake_at__lt=cutoff))
            .select_for_update(skip_locked=True)
        )

    from apps.orchestrator import openclaw_auto_upgrade
    from apps.orchestrator.hibernation import _cron_active_or_imminent

    auto_upgrading = 0
    try:
        openclaw_auto_upgrade.reap_stale_run()
    except Exception:
        logger.exception("hibernate_idle_tenants: auto-upgrade recovery check failed")

    idle_tenants = [t for t in idle_tenants if str(t.id).lower() not in exempt_ids]

    for tenant in idle_tenants:
        # Re-check last_message_at + cron_wake_at to avoid TOCTOU race
        # with wake_for_cron_task (which sets cron_wake_at) and inbound
        # user messages.
        tenant.refresh_from_db(fields=["last_message_at", "hibernated_at", "cron_wake_at"])
        if tenant.hibernated_at:
            continue
        if tenant.last_message_at and tenant.last_message_at >= cutoff:
            continue
        if tenant.cron_wake_at and tenant.cron_wake_at >= cutoff:
            # A cron wake landed between the queryset and the refresh
            # — let check_cron_wake_idle handle it.
            skipped_cron_wake += 1
            continue

        # Forward-looking guard: ``cron_wake_at`` only catches tenants
        # we just woke for a cron. Long-running awake tenants miss
        # that signal entirely, so the in-flight + lookahead check
        # below covers the canary 2026-05-12 12:00 case (continuously
        # awake since the morning deploy, killed mid-evening-check-in).
        defer_reason = _cron_active_or_imminent(tenant)
        if defer_reason:
            skipped_imminent_cron += 1
            logger.info(
                "hibernate_idle_tenants: deferring tenant %s (%s)",
                str(tenant.id)[:8],
                defer_reason,
            )
            continue

        # An idle 5.28 tenant upgrades to 9.4 first; the upgrade task
        # hibernates it when done. A tenant mid-upgrade is never hibernated.
        try:
            intercepted = openclaw_auto_upgrade.intercept_idle_tenant(tenant)
        except Exception:
            logger.exception("hibernate_idle_tenants: auto-upgrade check failed for %s", str(tenant.id)[:8])
            intercepted = openclaw_auto_upgrade.in_flight(tenant.id)
        if intercepted:
            auto_upgrading += 1
            continue

        if hibernate_idle_tenant(tenant):
            hibernated += 1
        else:
            failed += 1

    suspended_hibernated, suspended_failed = _hibernate_idle_suspended_tenants(cutoff)

    logger.info(
        "hibernate_idle_tenants: hibernated=%d failed=%d skipped_cron_wake=%d skipped_imminent_cron=%d "
        "auto_upgrading=%d suspended_hibernated=%d suspended_failed=%d",
        hibernated,
        failed,
        skipped_cron_wake,
        skipped_imminent_cron,
        auto_upgrading,
        suspended_hibernated,
        suspended_failed,
    )
    return {
        "hibernated": hibernated,
        "failed": failed,
        "skipped_cron_wake": skipped_cron_wake,
        "skipped_imminent_cron": skipped_imminent_cron,
        "auto_upgrading": auto_upgrading,
        "suspended_hibernated": suspended_hibernated,
        "suspended_failed": suspended_failed,
        "exempt_woken": exempt_woken,
    }


def rehibernate_drifted_tenants_task() -> dict:
    """Re-sleep active Azure revisions whose tenant row still says asleep.

    Leave hibernated_at, gateway state, crons and QStash bookings untouched:
    the row already says asleep, so wake-on-message and cron wakes retain
    their existing claims and schedules. Use the normal idle cutoff as a
    grace period (default 30 minutes), allowing recent deactivations to settle.

    No transaction or row lock spans Azure calls. Refresh after the Azure
    check so a wake's committed NULL claim or a new sleep supersedes this
    snapshot; also defer to an in-flight auto-upgrade. These checks narrow,
    but cannot atomically exclude, a wake starting during deactivation.
    skipped_in_flight counts changed lifecycle state and auto-upgrades.
    """
    import logging
    from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
    from datetime import timedelta

    from django.conf import settings
    from django.utils import timezone

    from apps.orchestrator import openclaw_auto_upgrade
    from apps.orchestrator.azure_client import container_app_has_active_revision, hibernate_container_app
    from apps.tenants.models import Tenant

    logger = logging.getLogger(__name__)
    started = time.monotonic()
    deadline = started + settings.REHIBERNATE_DRIFT_BUDGET_SECONDS
    cutoff = timezone.now() - timedelta(minutes=settings.TENANT_IDLE_HIBERNATE_MINUTES)
    candidates = Tenant.objects.filter(hibernated_at__lt=cutoff, container_id__gt="").only(
        "id", "hibernated_at", "container_id"
    )
    counts = {
        "checked": 0,
        "awake_drifted": 0,
        "rehibernated": 0,
        "skipped_in_flight": 0,
        "failed": 0,
        "timed_out": False,
    }
    # Materialize on the caller: no queryset, ORM or DB connections in workers.
    candidates = list(candidates)
    # Eight concurrent reads keep the ~50-tenant sweep small without an
    # unbounded Azure burst. Only replenish after processing completed reads.
    pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="rehibernate-drift")
    pending = {}
    next_candidate = 0

    def check_revision(container_id):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None  # Queued work must not start Azure after the budget.
        return container_app_has_active_revision(container_id, timeout_seconds=min(15.0, remaining))

    try:
        while pending or next_candidate < len(candidates):
            if time.monotonic() >= deadline:
                counts["timed_out"] = True
                break
            while len(pending) < 8 and next_candidate < len(candidates) and time.monotonic() < deadline:
                tenant = candidates[next_candidate]
                pending[pool.submit(check_revision, tenant.container_id)] = tenant
                next_candidate += 1
            done, _ = wait(pending, timeout=max(0.0, deadline - time.monotonic()), return_when=FIRST_COMPLETED)
            for future in done:
                if time.monotonic() >= deadline:
                    counts["timed_out"] = True
                    break
                tenant = pending.pop(future)
                tid = str(tenant.id)[:8]
                container_id = tenant.container_id
                hibernated_at = tenant.hibernated_at
                # checked counts consumed results, including read failures;
                # timed_out signals that some work was left for the next run.
                counts["checked"] += 1
                try:
                    if not future.result():
                        continue
                    counts["awake_drifted"] += 1
                    tenant.refresh_from_db(fields=["hibernated_at", "container_id"])
                    if (
                        tenant.hibernated_at is None
                        or tenant.hibernated_at != hibernated_at
                        or tenant.container_id != container_id
                        or openclaw_auto_upgrade.in_flight(tenant.id)
                    ):
                        counts["skipped_in_flight"] += 1
                        continue
                    if time.monotonic() >= deadline:
                        counts["timed_out"] = True
                        break
                    # This existing synchronous mutation cannot be interrupted;
                    # its transport timeout is outside the read-pool budget.
                    hibernate_container_app(container_id)
                    counts["rehibernated"] += 1
                    logger.warning("rehibernate_drifted_tenants: re-slept tenant %s container %s", tid, container_id)
                except Exception:
                    logger.exception(
                        "rehibernate_drifted_tenants: failed for tenant %s container %s", tid, container_id
                    )
                    counts["failed"] += 1
            if counts["timed_out"]:
                break
    finally:
        # Same deadline shutdown pattern as smoke_external_deps: a slow read
        # must not hold the HTTP request open. Running reads cannot be killed;
        # they own no DB connection and can never deactivate a container.
        pool.shutdown(wait=False, cancel_futures=True)
    logger.info(
        "rehibernate_drifted_tenants: checked=%d awake_drifted=%d rehibernated=%d "
        "skipped_in_flight=%d failed=%d timed_out=%s elapsed_seconds=%.2f",
        counts["checked"],
        counts["awake_drifted"],
        counts["rehibernated"],
        counts["skipped_in_flight"],
        counts["failed"],
        counts["timed_out"],
        time.monotonic() - started,
    )
    return counts


def _hibernate_idle_suspended_tenants(cutoff) -> tuple[int, int]:
    """Put idle, awake SUSPENDED tenants' containers back to sleep.

    Suspension deactivates revisions once but leaves ``hibernated_at`` NULL,
    so any later wake (e.g. a message from the suspended user) left the box
    running forever — the active-only pass above never looks at it. Seen in
    prod 2026-09-29: four suspended tenants up 168/168h, some since July.

    No cron capture, gateway call, or cron-aware wake here: suspension
    already disabled the tenant's crons, and ``wake_for_cron_task`` refuses
    non-ACTIVE tenants anyway. Stamping ``hibernated_at`` puts the tenant on
    the normal wake-on-message path; reactivation clears it.
    """
    import logging

    from django.db import transaction
    from django.db.models import Q
    from django.utils import timezone

    from apps.orchestrator.azure_client import hibernate_container_app
    from apps.tenants.models import Tenant

    logger = logging.getLogger(__name__)

    with transaction.atomic():
        candidates = list(
            Tenant.objects.filter(
                status=Tenant.Status.SUSPENDED,
                container_id__gt="",
                hibernated_at__isnull=True,
            )
            .filter(Q(last_message_at__lt=cutoff) | Q(last_message_at__isnull=True, provisioned_at__lt=cutoff))
            .select_for_update(skip_locked=True)
        )

    hibernated = failed = 0
    for tenant in candidates:
        tid = str(tenant.id)[:8]
        # Re-check after the lock is released: a reactivation or fresh message
        # may have landed since the claim.
        tenant.refresh_from_db(fields=["status", "hibernated_at", "last_message_at"])
        if tenant.status != Tenant.Status.SUSPENDED or tenant.hibernated_at:
            continue
        if tenant.last_message_at and tenant.last_message_at >= cutoff:
            continue
        try:
            hibernate_container_app(tenant.container_id)
        except Exception:
            logger.exception("hibernate_idle_tenants: failed to hibernate suspended tenant %s", tid)
            failed += 1
            continue
        # Compare-and-set so a concurrent reactivation (status → ACTIVE) wins.
        Tenant.objects.filter(pk=tenant.pk, status=Tenant.Status.SUSPENDED, hibernated_at__isnull=True).update(
            hibernated_at=timezone.now(),
            cron_wake_at=None,
        )
        logger.info("hibernate_idle_tenants: hibernated suspended tenant %s", tid)
        hibernated += 1
    return hibernated, failed


def refresh_user_md_fleet_task() -> dict:
    """Re-render and push USER.md for every active tenant.

    Bounds the staleness of the ``_Current local time: ..._`` line that
    ``render_managed_region`` writes into USER.md. Signal-driven refreshes
    cover state changes (goal saved, fuel logged, etc.) but a tenant who
    sits quietly all afternoon would otherwise see their cron-fired
    Heartbeat read a USER.md whose local-time stamp is from this morning.
    Hourly fleet push keeps that bounded to ≤1h.

    Mirrors the loop shape of ``nightly_extraction_task`` — per-tenant
    failures are logged and skipped so one bad share doesn't gate the
    fleet. Hibernated tenants are included (Azure File Share is always
    mounted; the next wake-fired turn sees the freshly-pushed USER.md
    without any extra wake-time work).

    Idempotent — ``push_user_md`` is called with ``force=True`` to bypass
    the 60s leading-edge debounce, and writes the same content if no
    underlying state changed. Cost per tenant: one file-share read + one
    file-share write, ~150-400ms typical.
    """
    import logging

    from apps.orchestrator.workspace_envelope import TRIGGER_FLEET_SWEEP, push_user_md
    from apps.tenants.models import Tenant

    logger = logging.getLogger(__name__)

    tenants = Tenant.objects.filter(status=Tenant.Status.ACTIVE).exclude(container_id="").select_related("user")

    attempted = returned_true = returned_false = raised = 0
    for tenant in tenants:
        attempted += 1
        try:
            # Keep the sweep on the public single-flight seam so it coalesces
            # safely with signal-driven pushes for the same tenant.
            result = push_user_md(tenant, force=True, debounce_seconds=0, trigger=TRIGGER_FLEET_SWEEP)
            if result:
                returned_true += 1
            else:
                returned_false += 1
        except Exception:
            logger.warning(
                "refresh_user_md_fleet: USER.md push failed for tenant %s",
                str(tenant.id)[:8],
                exc_info=True,
            )
            raised += 1

    logger.info(
        "refresh_user_md_fleet: attempted=%d returned_true=%d returned_false=%d raised=%d",
        attempted,
        returned_true,
        returned_false,
        raised,
    )
    return {
        "attempted": attempted,
        "returned_true": returned_true,
        "returned_false": returned_false,
        "raised": raised,
        "pushed": returned_true,
        "failed": raised,
    }


NIGHTLY_EXTRACTION_LOCAL_HOUR = 21


def _is_nightly_extraction_window_local(tenant, *, now, hour: int = NIGHTLY_EXTRACTION_LOCAL_HOUR) -> bool:
    """True when ``now`` in the tenant's local timezone falls in the ``hour``:xx window.

    Mirrors ``apps.insights.tasks._is_sunday_morning_local`` — we match on
    the local hour only (not the minute) so the hourly dispatcher has a
    full 60-minute acceptance window and tenants in half-hour-offset
    timezones (IST, IRST, NPT) still get a clean hit once per local day.
    """
    from zoneinfo import ZoneInfo

    tz_name = (str(getattr(tenant.user, "timezone", "") or "UTC")).strip()
    try:
        tz = ZoneInfo(tz_name)
    except Exception:
        tz = ZoneInfo("UTC")
    return now.astimezone(tz).hour == hour


def _already_ran_today_local(tenant, *, now) -> bool:
    """True when nightly extraction has already completed for this tenant's local today.

    Uses ``Tenant.last_nightly_extraction_at`` as the source of truth so we
    skip even runs that emitted zero items (which leave no PendingExtraction
    trace). Comparison is on local *date*, not wall-clock, so the entire
    local-21 hour can hit without re-firing.
    """
    last = getattr(tenant, "last_nightly_extraction_at", None)
    if not last:
        return False
    from zoneinfo import ZoneInfo

    tz_name = (str(getattr(tenant.user, "timezone", "") or "UTC")).strip()
    try:
        tz = ZoneInfo(tz_name)
    except Exception:
        tz = ZoneInfo("UTC")
    return last.astimezone(tz).date() == now.astimezone(tz).date()


def nightly_extraction_task() -> dict:
    """Hourly dispatcher: run nightly extraction for any tenant in their local 21:xx slot.

    The QStash cron fires every hour at :00 UTC (see ``register_system_crons``).
    For each active tenant we check whether *their* local time falls in the
    21:xx window — only then do we call ``run_extraction_for_tenant``. The
    ``Tenant.last_nightly_extraction_at`` guard makes the inner call
    idempotent per local day so a transient duplicate fire doesn't pay
    for two LLM calls or send two morning summaries.

    Returns counts the QStash trigger log surfaces so we can see, per
    hourly tick, how many tenants matched / skipped / errored.
    """
    import logging

    from apps.journal.extraction import run_extraction_for_tenant
    from apps.tenants.models import Tenant
    from apps.tenants.trip_check import run_trip_check

    logger = logging.getLogger(__name__)
    now = datetime.now(UTC)

    counts = {
        "considered": 0,
        "fired": 0,
        "skipped_window": 0,
        "skipped_already_ran": 0,
        "errored": 0,
    }

    tenants = Tenant.objects.filter(status=Tenant.Status.ACTIVE).select_related("user")

    for tenant in tenants.iterator():
        counts["considered"] += 1
        if not _is_nightly_extraction_window_local(tenant, now=now):
            counts["skipped_window"] += 1
            continue
        if _already_ran_today_local(tenant, now=now):
            counts["skipped_already_ran"] += 1
            continue
        try:
            run_extraction_for_tenant(tenant)
            counts["fired"] += 1
        except Exception:
            counts["errored"] += 1
            logger.exception("nightly_extraction: failed for tenant %s", str(tenant.id)[:8])
        # On its own: a night with nothing to extract can still name a city.
        try:
            outcome = run_trip_check(tenant)
            logger.info("trip_check tenant=%s outcome=%s", str(tenant.id)[:8], outcome)
        except Exception:
            logger.exception("trip_check: failed for tenant %s", str(tenant.id)[:8])

    logger.info(
        "nightly_extraction: considered=%d fired=%d skipped_window=%d skipped_already_ran=%d errored=%d",
        counts["considered"],
        counts["fired"],
        counts["skipped_window"],
        counts["skipped_already_ran"],
        counts["errored"],
    )
    return counts


# nightly_task_propagation_task removed 2026-05-24 — was a half-stub
# (imported apps.journal.propagation, never written) that was never
# registered as a cron. Task / Goal reconciliation now happens inline in
# nightly_extraction_task via apps.journal.reconciliation.


def dedup_cron_jobs_task(tenant_id: str) -> None:
    """Remove duplicate cron jobs from a tenant's container.

    Groups by name, keeps newest (by createdAt), deletes rest.
    """
    import logging

    from apps.orchestrator.services import dedup_tenant_cron_jobs
    from apps.tenants.models import Tenant

    logger = logging.getLogger(__name__)

    tenant = Tenant.objects.filter(id=tenant_id).first()
    if not tenant or not tenant.container_fqdn:
        return

    result = dedup_tenant_cron_jobs(tenant)
    logger.info(
        "dedup_task: tenant %s — kept %d, deleted %d, errors %d",
        tenant_id[:8],
        result["kept"],
        result["deleted"],
        result["errors"],
    )


def regenerate_fuel_crons_task(tenant_id: str) -> dict:
    """Reconcile a tenant's _fuel:* crons with the derived set (Postgres truth).

    Enqueued (debounced 30s) by ``apps/fuel/signals.py`` on Workout writes;
    also runnable on demand or from the hourly reconcile.
    """
    import logging

    from apps.orchestrator.fuel_cron import _empty_summary, regenerate_fuel_crons
    from apps.tenants.models import Tenant

    logger = logging.getLogger(__name__)

    tenant = Tenant.objects.filter(id=tenant_id).select_related("user").first()
    if not tenant or not tenant.container_fqdn:
        return _empty_summary()
    # Hibernated (scale 0/0) or suspended containers can't serve gateway
    # calls — background HealthKit syncs would otherwise generate recurring
    # GatewayError noise for idle tenants. Reconcile-on-wake catches up.
    if tenant.hibernated_at is not None or tenant.status == Tenant.Status.SUSPENDED:
        logger.info("regenerate_fuel_crons: skipping %s (hibernated/suspended)", tenant_id[:8])
        return {**_empty_summary(), "skipped": True}
    return regenerate_fuel_crons(tenant)


def reconcile_fuel_crons_task() -> dict:
    """Hourly fleet-wide reconcile of the ``_fuel:*`` namespace.

    Covers EVERY fuel-enabled tenant — both the session flow and the legacy
    flow — because ``regenerate_fuel_crons`` is now the single owner of the
    prefix for both. This is the durable backstop that seals the duplicate
    accumulation: any orphaned ``_fuel:{plan_name}`` or same-name duplicate is
    reaped within the hour, regardless of which write path created it.
    ``regenerate_fuel_crons`` itself skips hibernated/suspended containers.
    """
    import logging

    from apps.orchestrator.fuel_cron import regenerate_fuel_crons
    from apps.tenants.models import Tenant

    logger = logging.getLogger(__name__)

    tenants = Tenant.objects.filter(fuel_enabled=True).exclude(container_fqdn="").select_related("user")
    totals = {
        "tenants": 0,
        "added": 0,
        "removed": 0,
        "duplicates_reaped": 0,
        "legacy_reaped": 0,
        "stale_reaped": 0,
        "errors": 0,
    }
    for tenant in tenants:
        try:
            res = regenerate_fuel_crons(tenant)
            totals["tenants"] += 1
            totals["added"] += res["added"]
            totals["removed"] += res["removed"]
            totals["duplicates_reaped"] += res["duplicates_reaped"]
            totals["legacy_reaped"] += res["legacy_reaped"]
            totals["stale_reaped"] += res["stale_reaped"]
            totals["errors"] += res["errors"]
        except Exception:
            logger.exception("reconcile_fuel_crons: tenant %s failed", tenant.id)
            totals["errors"] += 1
    logger.info("reconcile_fuel_crons: %s", totals)
    return totals


def complete_elapsed_plans_task() -> dict:
    """Daily sweep: mark active plans whose duration has fully elapsed as
    COMPLETED, so ``active`` means "currently running", not "never archived".

    A plan runs from ``start_date`` for ``weeks`` weeks; once
    ``start_date + weeks*7`` is on or before the tenant-local today, the program
    is over. Leaving finished plans ``active`` accumulates stale plans — the
    "which active plan is the real one?" ambiguity that fed the duplicate-plan
    problem. Completing a plan also drops its prep cron via the per-tenant
    reconcile below (which skips hibernated/suspended containers).
    """
    import logging
    from datetime import timedelta

    from apps.common.llm_contracts import today_in_tenant_tz
    from apps.fuel.models import PlanStatus, WorkoutPlan
    from apps.orchestrator.fuel_cron import regenerate_fuel_crons

    logger = logging.getLogger(__name__)
    totals = {"plans_completed": 0, "tenants_reconciled": 0, "errors": 0}

    affected_tenants = {}
    active = WorkoutPlan.objects.filter(status=PlanStatus.ACTIVE).select_related("tenant", "tenant__user")
    for plan in active:
        try:
            today = today_in_tenant_tz(plan.tenant)
            end_date = plan.start_date + timedelta(days=plan.weeks * 7)
            if end_date <= today:
                plan.status = PlanStatus.COMPLETED
                plan.save(update_fields=["status", "updated_at"])
                totals["plans_completed"] += 1
                affected_tenants[plan.tenant_id] = plan.tenant
                logger.info(
                    "complete_elapsed_plans: completed plan %s (%s) for tenant %s — ended %s",
                    plan.id,
                    plan.name,
                    str(plan.tenant_id)[:8],
                    end_date,
                )
        except Exception:
            logger.exception("complete_elapsed_plans: failed for plan %s", plan.id)
            totals["errors"] += 1

    for tenant in affected_tenants.values():
        try:
            regenerate_fuel_crons(tenant)
            totals["tenants_reconciled"] += 1
        except Exception:
            logger.exception("complete_elapsed_plans: reconcile failed for tenant %s", tenant.id)
            totals["errors"] += 1

    logger.info("complete_elapsed_plans: %s", totals)
    return totals


def regenerate_tenant_crons_task(tenant_id: str, *, recovery: bool = False) -> dict:
    """Reconcile a tenant's managed crons against the Postgres CronJob table.

    Enqueued (debounced 30s) by ``apps/cron/signals.py`` on CronJob writes
    and by the container-start hook; also runnable on demand or from the
    hourly fleet reconcile.

    No-op for tenants where ``postgres_cron_canonical=False``.
    """
    import logging

    from apps.orchestrator.cron_reconcile import regenerate_tenant_crons
    from apps.tenants.models import Tenant

    logger = logging.getLogger(__name__)

    tenant = Tenant.objects.filter(id=tenant_id).select_related("user").first()
    if not tenant or not tenant.container_fqdn:
        return {"added": 0, "removed": 0, "unchanged": 0, "errors": 0}
    return regenerate_tenant_crons(tenant, recovery=recovery)


def reconcile_tenant_crons_task() -> dict:
    """Hourly fleet-wide reconcile for all tenants on the Postgres-canonical flow.

    Catches drift between Postgres ``CronJob`` rows and the container's SQLite
    registry. Skips tenants whose ``postgres_cron_canonical`` flag is False.
    """
    import logging

    from apps.orchestrator.cron_reconcile import regenerate_tenant_crons
    from apps.tenants.models import Tenant

    logger = logging.getLogger(__name__)

    tenants = (
        Tenant.objects.filter(postgres_cron_canonical=True, status="active")
        .exclude(container_fqdn="")
        .select_related("user")
    )
    totals = {"tenants": 0, "added": 0, "removed": 0, "errors": 0}
    for tenant in tenants:
        try:
            res = regenerate_tenant_crons(tenant)
            totals["tenants"] += 1
            totals["added"] += res["added"]
            totals["removed"] += res["removed"]
            totals["errors"] += res["errors"]
        except Exception:
            logger.exception("reconcile_tenant_crons: tenant %s failed", tenant.id)
            totals["errors"] += 1
    logger.info("reconcile_tenant_crons: %s", totals)
    return totals


def reconcile_welcomes_task() -> dict:
    """Daily fleet-wide reconcile for missing or stale welcome crons.

    Watchdog backstop for the welcome flow. Walks active tenants and,
    for each enabled feature (Fuel, Gravity), re-invokes the scheduler.
    The schedulers are self-healing: they replace stale one-shots whose
    fire date already passed without successful self-removal, skip
    tenants whose welcome was confirmed delivered, and surface
    transport failures as a "failed" tally.

    The original Phase 1 design relied on the deploy-time backfill plus
    the live toggle path to deliver welcomes, with no recovery path
    when both failed (e.g. agent crashed mid-turn during the original
    fire). This task closes that gap — a tenant whose welcome got
    orphaned will be re-queued within 24h.
    """
    import logging
    from collections import Counter

    from apps.orchestrator.welcome_scheduler import WelcomeStatus
    from apps.tenants.models import Tenant

    logger = logging.getLogger(__name__)

    tenants = list(Tenant.objects.select_related("user").filter(status=Tenant.Status.ACTIVE).exclude(container_id=""))
    per_feature: dict[str, Counter] = {"fuel": Counter(), "finance": Counter()}

    for tenant in tenants:
        if tenant.fuel_enabled:
            from apps.fuel.views import _schedule_fuel_welcome

            _tally_welcome(_schedule_fuel_welcome, tenant, per_feature["fuel"], "fuel", logger)
        if tenant.finance_active:
            from apps.finance.views import _schedule_finance_welcome

            _tally_welcome(_schedule_finance_welcome, tenant, per_feature["finance"], "finance", logger)

    totals = {
        "tenants": len(tenants),
        "fuel": dict(per_feature["fuel"]),
        "finance": dict(per_feature["finance"]),
        "statuses": [s.value for s in WelcomeStatus],
    }
    logger.info("reconcile_welcomes: %s", totals)
    return totals


def _tally_welcome(helper, tenant, counts, feature: str, logger) -> None:
    try:
        status = helper(tenant)
    except Exception:
        counts["failed"] += 1
        logger.warning("reconcile_welcomes: %s failed for %s", feature, str(tenant.id)[:8], exc_info=True)
        return
    key = getattr(status, "value", str(status))
    counts[key] += 1


def remove_zombie_heartbeats_task() -> dict:
    """Remove Heartbeat Check-in cron jobs from tenants with heartbeat disabled."""
    import logging

    from apps.cron.gateway_client import GatewayError, invoke_gateway_tool
    from apps.tenants.models import Tenant

    logger = logging.getLogger(__name__)

    tenants = Tenant.objects.filter(
        status=Tenant.Status.ACTIVE,
        container_id__gt="",
        heartbeat_enabled=False,
    ).select_related("user")

    removed = 0
    skipped = 0
    errors = 0

    for tenant in tenants:
        tid = str(tenant.id)[:8]
        if not tenant.container_fqdn:
            skipped += 1
            continue

        try:
            list_result = invoke_gateway_tool(tenant, "cron.list", {"includeDisabled": True})
        except GatewayError:
            logger.warning("zombie_heartbeats: tenant %s — cannot list jobs", tid)
            errors += 1
            time.sleep(1)
            continue

        jobs = []
        if isinstance(list_result, dict):
            inner = list_result.get("details", list_result)
            if isinstance(inner, dict):
                jobs = inner.get("jobs", [])
            else:
                jobs = list_result.get("jobs", [])
        elif isinstance(list_result, list):
            jobs = list_result

        heartbeat = next(
            (j for j in jobs if isinstance(j, dict) and j.get("name") == "Heartbeat Check-in"),
            None,
        )
        if not heartbeat:
            skipped += 1
            time.sleep(0.5)
            continue

        job_id = heartbeat.get("id") or heartbeat.get("jobId")
        if not job_id:
            logger.error("zombie_heartbeats: tenant %s — heartbeat is missing its gateway job ID", tid)
            errors += 1
            time.sleep(1)
            continue
        try:
            invoke_gateway_tool(tenant, "cron.remove", {"jobId": job_id})
            removed += 1
            logger.info("zombie_heartbeats: tenant %s — removed heartbeat (id=%s)", tid, job_id)
        except GatewayError:
            logger.exception("zombie_heartbeats: tenant %s — failed to remove", tid)
            errors += 1

        time.sleep(1)

    return {"removed": removed, "skipped": skipped, "errors": errors}


# ---------------------------------------------------------------------------
# At-cron wake sweep
# ---------------------------------------------------------------------------


# Look-ahead window for proactive wake scheduling. An at-cron firing more than
# this far in the future doesn't need a wake task yet — the next sweep will
# pick it up. Bounding the window keeps QStash scheduled-task count proportional
# to imminent work rather than the tenant's full reminder queue.
_AT_WAKE_LOOKAHEAD_SECONDS = 2 * 60 * 60  # 2 hours

# Hibernated tenants get one QStash wake at hibernation time from the cron list
# the container reported then. A CronJob row created or re-enabled in Postgres
# while the tenant sleeps gets no wake, so this sweep also checks the canonical
# rows for hibernated tenants and schedules the earliest fire inside this window.
_HIBERNATED_WAKE_LOOKAHEAD_SECONDS = 20 * 60


def _next_fire_ms_from_row_data(data: dict, now_ms: int) -> int | None:
    """Return a CronJob row's next fire after ``now_ms``, or ``None``.

    Only ``cron`` and ``at`` schedules have a predictable next fire. ``every``
    is relative to the container's last run and cannot be computed from the row,
    so it stays on the hibernation-time wake path.
    """
    if not isinstance(data, dict):
        return None
    schedule = data.get("schedule")
    if not isinstance(schedule, dict):
        return None

    kind = schedule.get("kind")
    fire_ms = None
    if kind == "cron":
        expr = schedule.get("expr")
        if not isinstance(expr, str) or not expr.strip():
            return None
        from .hibernation import _next_run_from_expr

        fire_ms = _next_run_from_expr(expr, schedule.get("tz") or "UTC")
    elif kind == "at":
        at = schedule.get("at")
        if not isinstance(at, str) or not at.strip():
            return None
        try:
            from datetime import UTC, datetime

            parsed = datetime.fromisoformat(at.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=UTC)
            fire_ms = int(parsed.timestamp() * 1000)
        except (TypeError, ValueError):
            return None
    else:
        return None

    if not isinstance(fire_ms, int) or fire_ms <= now_ms:
        return None
    return fire_ms


def ensure_at_cron_wakes_task() -> dict:
    """Backstop wake scheduling for one-off ``kind:"at"`` crons.

    Background: Django only schedules ``wake_for_cron`` tasks via
    ``hibernate_idle_tenants`` — i.e. when it cleanly hibernates a tenant.
    For an ``at`` cron created mid-conversation, that path doesn't run
    until the next ten-minute idle sweep, and even then only if the tenant is
    actually idle. If the container goes down out-of-band (Azure replica
    recycle, OOM, crash) between cron creation and fire time, the fire
    is missed because nothing wakes the tenant.

    This task runs every 5 minutes. For each active tenant on the
    postgres-cron-canonical flow it asks the gateway for current
    ``kind:"at"`` jobs, computes the fire time, and publishes a
    ``wake_for_cron`` task idempotency-keyed on ``(tenant, fire_time_ms)``
    so duplicates collapse.

    Hibernated tenants are handled by a second, DB-only pass: their CronJob
    rows remain ``enabled=True`` while asleep, and rows created or re-enabled
    after the hibernation snapshot had no QStash wake. For each such tenant we
    read the canonical rows, compute the earliest ``cron``/``at`` fire inside
    the short look-ahead window, and publish one ``wake_for_cron`` using the
    same key format so it dedupes with the hibernation-time wake. No gateway
    calls are made — the container is asleep.

    Worst-case window: 5 minutes between cron creation and wake
    registration. Acceptable for ``at`` reminders, which typically have
    horizons of minutes-to-hours; a sub-5-minute reminder is firing while
    the user is still in conversation and the container is awake anyway.
    """
    import logging
    import time as _time
    from datetime import timedelta

    from django.core.cache import cache
    from django.db.models import Q
    from django.utils import timezone

    from apps.cron.gateway_client import GatewayError, list_tenant_crons
    from apps.cron.models import CronJob
    from apps.cron.pending_at_views import _at_fires_at_ms
    from apps.cron.publish import publish_task
    from apps.orchestrator.hibernation import _CRON_WAKE_LEAD_SECONDS
    from apps.orchestrator.services import _extract_cron_jobs
    from apps.tenants.models import Tenant

    logger = logging.getLogger(__name__)

    now_ms = int(_time.time() * 1000)
    cutoff_ms = now_ms + _AT_WAKE_LOOKAHEAD_SECONDS * 1000
    totals = {
        "tenants": 0,
        "scheduled": 0,
        "errors": 0,
        "skipped": 0,
        "hibernated_tenants": 0,
        "hibernated_scheduled": 0,
        "lost_wakes_rebooked": 0,
    }

    tenants = (
        Tenant.objects.filter(status="active")
        .exclude(container_fqdn="")
        .exclude(hibernated_at__isnull=False)  # hibernated path is owned by hibernate_idle_tenants
        .select_related("user")
    )
    for tenant in tenants:
        totals["tenants"] += 1
        try:
            list_result = list_tenant_crons(tenant)
        except GatewayError:
            totals["skipped"] += 1
            continue

        # Iterate the raw gateway response — we don't need the dashboard
        # decoration from ``_extract_at_jobs``, just fire times.
        for job in _extract_cron_jobs(list_result) or []:
            if not isinstance(job, dict):
                continue
            schedule = job.get("schedule")
            if not isinstance(schedule, dict) or schedule.get("kind") != "at":
                continue
            if job.get("enabled") is False:
                continue
            fires_at_ms = _at_fires_at_ms(job)
            if not isinstance(fires_at_ms, int):
                continue
            if fires_at_ms <= now_ms or fires_at_ms > cutoff_ms:
                continue
            delay = max(60, (fires_at_ms - now_ms) // 1000 - _CRON_WAKE_LEAD_SECONDS)
            try:
                publish_task(
                    "wake_for_cron",
                    str(tenant.id),
                    delay_seconds=delay,
                    idempotency_key=f"wake-cron-{tenant.id}-{fires_at_ms}",
                )
                totals["scheduled"] += 1
            except Exception:
                logger.exception(
                    "ensure_at_cron_wakes: publish_task failed for tenant %s",
                    str(tenant.id)[:8],
                )
                totals["errors"] += 1

    # Second pass: hibernated tenants. Their CronJob rows stay enabled in
    # Postgres while asleep, but no gateway call is possible. A row created or
    # re-enabled after the hibernation snapshot never got a wake, so schedule
    # one from the DB and use the same idempotency key as the snapshot path.
    hibernated_cutoff_ms = now_ms + _HIBERNATED_WAKE_LOOKAHEAD_SECONDS * 1000
    hibernated_tenants = Tenant.objects.filter(status="active", hibernated_at__isnull=False).exclude(container_fqdn="")
    from apps.orchestrator.hibernation import _CRON_WAKE_OVERDUE_GRACE, cron_wake_rearm_allowed

    overdue_before = timezone.now() - _CRON_WAKE_OVERDUE_GRACE
    for tenant in hibernated_tenants:
        totals["hibernated_tenants"] += 1
        try:
            earliest_ms = None
            # Normally only rows changed after the hibernation snapshot: rows
            # that existed then already got their wake at sleep time. But that
            # sleep-time publish can fail (2026-11-24, 13fa39df) or the wake can
            # fail — then ``cron_wake_armed_for`` is missing or long overdue and
            # nothing else re-books, so the tenant sleeps through every
            # reminder. For those, consider ALL enabled rows. Over-budget
            # tenants are left asleep: a wake can't run their crons anyway.
            lost_booking = (
                (tenant.cron_wake_armed_for is None or tenant.cron_wake_armed_for < overdue_before)
                and cron_wake_rearm_allowed(tenant.id)
                and tenant.has_spendable_budget
            )
            rows = CronJob.objects.filter(tenant=tenant, enabled=True)
            if not lost_booking:
                rows = rows.filter(Q(created_at__gt=tenant.hibernated_at) | Q(updated_at__gt=tenant.hibernated_at))
            for row in rows:
                try:
                    fire_ms = _next_fire_ms_from_row_data(row.data, now_ms)
                except Exception:
                    logger.exception(
                        "ensure_at_cron_wakes: failed to read cron row %s for tenant %s",
                        row.pk,
                        str(tenant.id)[:8],
                    )
                    totals["errors"] += 1
                    continue
                if fire_ms is None or fire_ms > hibernated_cutoff_ms:
                    continue
                if earliest_ms is None or fire_ms < earliest_ms:
                    earliest_ms = fire_ms

            if earliest_ms is None:
                continue

            idempotency_key = f"wake-cron-{tenant.id}-{earliest_ms}"
            cache_key = f"hib-wake-sent:{idempotency_key}"
            # Skip only on an explicit False (key already set). django-redis returns None on outage (IGNORE_EXCEPTIONS) — fail open.
            try:
                if cache.add(cache_key, 1, timeout=3600) is False:
                    continue
            except Exception:
                # Fail open: a duplicate wake beats a missed cron.
                logger.warning(
                    "ensure_at_cron_wakes: cache.add failed for hibernated tenant %s",
                    str(tenant.id)[:8],
                    exc_info=True,
                )

            delay = max(60, (earliest_ms - now_ms) // 1000 - _CRON_WAKE_LEAD_SECONDS)
            try:
                publish_task(
                    "wake_for_cron",
                    str(tenant.id),
                    delay_seconds=delay,
                    idempotency_key=idempotency_key,
                )
                totals["hibernated_scheduled"] += 1
                Tenant.objects.filter(id=tenant.id).update(
                    cron_wake_armed_for=timezone.now() + timedelta(seconds=delay),
                )
                if lost_booking:
                    totals["lost_wakes_rebooked"] += 1
                    logger.warning(
                        "ensure_at_cron_wakes: tenant %s was asleep with no booked wake (armed_for=%s) — re-booked",
                        str(tenant.id)[:8],
                        tenant.cron_wake_armed_for.isoformat() if tenant.cron_wake_armed_for else None,
                    )
            except Exception:
                try:
                    cache.delete(cache_key)
                except Exception:
                    pass
                logger.exception(
                    "ensure_at_cron_wakes: publish_task failed for hibernated tenant %s",
                    str(tenant.id)[:8],
                )
                totals["errors"] += 1
        except Exception:
            logger.exception(
                "ensure_at_cron_wakes: hibernated pass failed for tenant %s",
                str(tenant.id)[:8],
            )
            totals["errors"] += 1

    logger.info("ensure_at_cron_wakes: %s", totals)
    return totals


def backfill_tenant_deks_dry_run_task() -> dict:
    """Encryption-at-rest Phase 1 activation — dry-run DEK backfill.

    One-off operator fire. Zero-arg by contract (the QStash publish path we
    use can't carry a body), registered in apps/cron/views.py TASK_MAP, and
    triggered by a no-body QStash publish to
    ``/api/cron/trigger/backfill_tenant_deks_dry_run/``. Wraps the
    ``backfill_tenant_deks`` management command with ``--dry-run`` so it lists
    the candidate tenants (expect ~35) without any Azure or DB writes. Read-only
    by construction, so QStash retries are harmless.

    Output is tenant UUIDs / container ids only (no user content) — safe to log,
    which we do so the result is visible in Log Analytics even when the QStash
    response body is hard to retrieve.
    """
    import logging
    from io import StringIO

    from django.core.management import call_command

    logger = logging.getLogger(__name__)

    buf = StringIO()
    call_command("backfill_tenant_deks", dry_run=True, stdout=buf)
    tail = buf.getvalue()[-4000:]
    logger.info("backfill_tenant_deks (dry-run): %s", tail)
    return {"output": tail}


def backfill_tenant_deks_task() -> dict:
    """Encryption-at-rest Phase 1 activation — real DEK backfill.

    One-off operator fire. Zero-arg by contract (the QStash publish path we
    use can't carry a body), registered in apps/cron/views.py TASK_MAP, and
    triggered by a no-body QStash publish to
    ``/api/cron/trigger/backfill_tenant_deks/``. Wraps the
    ``backfill_tenant_deks`` management command (real run) to mint a DEK for
    every ACTIVE/SUSPENDED tenant lacking one. The command is idempotent and
    per-tenant error-isolated, so QStash retries are harmless.

    Captures ``stderr`` as well as ``stdout`` — the command writes per-tenant
    failures to stderr. Output is tenant UUIDs / container ids only (no user
    content) — safe to log, which we do so the result is visible in Log
    Analytics even when the QStash response body is hard to retrieve.
    """
    import logging
    from io import StringIO

    from django.core.management import call_command

    logger = logging.getLogger(__name__)

    buf = StringIO()
    call_command("backfill_tenant_deks", stdout=buf, stderr=buf)
    tail = buf.getvalue()[-4000:]
    logger.info("backfill_tenant_deks: %s", tail)
    return {"output": tail}


def crypto_roundtrip_smoke_task() -> dict:
    """Encryption-at-rest Phase 1->2 bridge — prove the full encrypt/decrypt path.

    One-off operator smoke. Zero-arg by contract (the QStash publish path we
    use can't carry a body), registered in apps/cron/views.py TASK_MAP, and
    fired by a no-body QStash publish to
    ``/api/cron/trigger/crypto_roundtrip_smoke/``. The broker gate (prewarm)
    only ever proved DEK *unwrap*; this proves the whole box path — envelope
    codec + AAD binding + per-process DEK cache + broker unwrap — end-to-end
    against a REAL tenant DEK, before Phase 2 wires the first content column
    through it.

    Picks ONE deterministic tenant that already has an epoch-0 ``TenantDek``
    row (oldest by tenant ``created_at``) and does a pure in-memory round-trip
    with a THROWAWAY, non-sensitive sentinel: ``box.encrypt`` -> ``box.decrypt``
    -> assert equality. NO DB writes, no user data anywhere near it — the
    sentinel is a fixed constant and the table/column names are synthetic
    (``smoke_test``/``smoke``), so nothing touches a real row. Emits exactly one
    log line (PASS with tenant + epoch, or FAIL with the exception class +
    message; never any key material or plaintext beyond the fixed sentinel) so
    the result is visible in ``ContainerAppConsoleLogs_CL``.

    Safe to re-fire anytime — read-only and idempotent. On FAIL it RAISES so
    QStash marks the delivery failed (surfaces in the DLQ); a silent-green
    failure would defeat the purpose.
    """
    import logging

    from apps.crypto import box
    from apps.tenants.models import TenantDek

    logger = logging.getLogger(__name__)

    sentinel = "crypto-roundtrip-smoke"
    table = "smoke_test"
    column = "smoke"

    # Deterministic pick: oldest keyed tenant. Phase 1 only ever mints epoch 0,
    # and box.encrypt targets epoch 0, so filter to that epoch to guarantee the
    # chosen tenant can actually be encrypted for. tenant_id breaks created_at
    # ties so the pick is stable across runs.
    dek_row = (
        TenantDek.objects.filter(dek_epoch=0)
        .select_related("tenant")
        .order_by("tenant__created_at", "tenant_id")
        .first()
    )
    if dek_row is None:
        # No keyed tenant to exercise the path against — surface loudly (DLQ)
        # rather than passing vacuously.
        raise RuntimeError("crypto_roundtrip_smoke: no epoch-0 TenantDek row found — nothing to round-trip")

    tenant_id = dek_row.tenant_id
    epoch = dek_row.dek_epoch

    try:
        envelope = box.encrypt(tenant_id, table, column, sentinel)
        revealed = box.decrypt(tenant_id, table, column, envelope).reveal()
        if revealed != sentinel:
            raise ValueError("round-trip mismatch: decrypted value != sentinel")
    except Exception as exc:
        logger.error(
            "crypto_roundtrip_smoke: FAIL tenant=%s epoch=%s %s: %s",
            tenant_id,
            epoch,
            type(exc).__name__,
            exc,
        )
        # Re-raise so QStash marks the delivery failed (DLQ-visible). A
        # silent-green failure would defeat the purpose of the smoke.
        raise

    logger.info("crypto_roundtrip_smoke: PASS tenant=%s epoch=%s", tenant_id, epoch)
    return {"result": "pass", "tenant": str(tenant_id), "epoch": epoch}


def encrypt_chat_history_dry_run_task() -> dict:
    """Encryption-at-rest Phase 2 PR-3 — dry-run chat backfill.

    One-off operator fire. Zero-arg by contract (the QStash publish path we
    use can't carry a body), registered in apps/cron/views.py TASK_MAP, and
    triggered by a no-body QStash publish to
    ``/api/cron/trigger/encrypt_chat_history_dry_run/``. Wraps the
    ``encrypt_chat_history`` management command with ``--dry-run`` so it reports
    the COUNT of rows that would be sealed (never content), making no writes.
    Read-only, so QStash retries are harmless.

    Output is counts + tenant-id prefixes only (no user content) — safe to log,
    which we do so the result is visible in Log Analytics even when the QStash
    response body is hard to retrieve.
    """
    import logging
    from io import StringIO

    from django.core.management import call_command

    logger = logging.getLogger(__name__)

    buf = StringIO()
    call_command("encrypt_chat_history", dry_run=True, stdout=buf)
    tail = buf.getvalue()[-4000:]
    logger.info("encrypt_chat_history (dry-run): %s", tail)
    return {"output": tail}


def encrypt_chat_history_task() -> dict:
    """Encryption-at-rest Phase 2 PR-3 — real chat backfill.

    One-off operator fire. Zero-arg by contract (the QStash publish path we
    use can't carry a body), registered in apps/cron/views.py TASK_MAP, and
    triggered by a no-body QStash publish to
    ``/api/cron/trigger/encrypt_chat_history/``. Wraps the
    ``encrypt_chat_history`` management command (real run) to seal the legacy
    ``user_text`` / ``title`` plaintext into the ``*_enc`` sidecars for every
    write-flag-ON tenant's not-yet-encrypted rows. Idempotent (only ``_enc IS
    NULL`` rows) and per-tenant isolated, so QStash retries are harmless.

    Captures ``stderr`` as well as ``stdout`` — the command writes per-row
    failures to stderr. Output is counts + tenant-id prefixes only (no user
    content) — safe to log, which we do so the result is visible in Log
    Analytics even when the QStash response body is hard to retrieve.
    """
    import logging
    from io import StringIO

    from django.core.management import call_command

    logger = logging.getLogger(__name__)

    buf = StringIO()
    call_command("encrypt_chat_history", stdout=buf, stderr=buf)
    tail = buf.getvalue()[-4000:]
    logger.info("encrypt_chat_history: %s", tail)
    return {"output": tail}


def converge_unencrypted_chat_tenants_dry_run_task() -> dict:
    """Encryption-at-rest Phase 2 — dry-run of the post-flip convergence.

    One-off operator fire. Zero-arg by contract (the QStash publish path we
    use can't carry a body), registered in apps/cron/views.py TASK_MAP, and
    triggered by a no-body QStash publish to
    ``/api/cron/trigger/converge_unencrypted_chat_tenants_dry_run/``. Wraps the
    ``converge_unencrypted_chat_tenants`` command with ``--dry-run`` so it reports
    the cohort of tenants still writing+reading plaintext chat and the COUNT of
    rows that WOULD be sealed (never content), flipping no flag and making no
    write. Read-only, so QStash retries are harmless.

    Output is counts + tenant-id prefixes only (no user content) — safe to log,
    which we do so the result is visible in Log Analytics even when the QStash
    response body is hard to retrieve.
    """
    import logging
    from io import StringIO

    from django.core.management import call_command

    logger = logging.getLogger(__name__)

    buf = StringIO()
    call_command("converge_unencrypted_chat_tenants", dry_run=True, stdout=buf)
    tail = buf.getvalue()[-4000:]
    logger.info("converge_unencrypted_chat_tenants (dry-run): %s", tail)
    return {"output": tail}


def converge_unencrypted_chat_tenants_task() -> dict:
    """Encryption-at-rest Phase 2 — converge the post-flip plaintext-chat cohort.

    One-off, MJ-gated operator fire. Zero-arg by contract (the QStash publish
    path we use can't carry a body), registered in apps/cron/views.py TASK_MAP,
    and triggered by a no-body QStash publish to
    ``/api/cron/trigger/converge_unencrypted_chat_tenants/``. Wraps the
    ``converge_unencrypted_chat_tenants`` command (real run): for every
    ACTIVE/SUSPENDED tenant that still writes+reads plaintext chat it flips
    ``encrypt_chat_writes`` ON, seals the pre-flip plaintext into the ``*_enc``
    sidecars, verifies zero plaintext-only rows remain, then flips
    ``read_encrypted_chat`` ON — the fleet rollout ladder compressed per-tenant.

    Idempotent and no-op safe: a fully-converged tenant is skipped untouched, so
    a re-fire after convergence does nothing; a tenant whose backfill left rows
    unsealed keeps reads OFF and is retried on the next fire. QStash retries are
    therefore harmless.

    Captures ``stderr`` as well as ``stdout`` — the underlying sealer writes
    per-row failures to stderr. Output is counts + tenant-id prefixes only (no
    user content) — safe to log, which we do so the result is visible in Log
    Analytics even when the QStash response body is hard to retrieve.
    """
    import logging
    from io import StringIO

    from django.core.management import call_command

    logger = logging.getLogger(__name__)

    buf = StringIO()
    call_command("converge_unencrypted_chat_tenants", stdout=buf, stderr=buf)
    tail = buf.getvalue()[-4000:]
    logger.info("converge_unencrypted_chat_tenants: %s", tail)
    return {"output": tail}
