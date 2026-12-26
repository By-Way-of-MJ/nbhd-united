"""The one answer to "is this person paying?" — a Stripe subscription OR an Apple
in-app subscription that currently entitles them.

Every check that used to read ``stripe_subscription_id`` to mean "paying" goes
through here (DIRECTIVE_ios_in_app_purchase.md §2.4). Stripe-specific code (price
lookup, donations, cancel-on-delete) still reads the Stripe fields directly.
"""

from __future__ import annotations

import uuid

from django.db.models import F, Q

STRIPE = "stripe"
APPLE = "apple"


def app_store_subscriptions(tenant):
    """This tenant's App Store subscriptions, the one to show the person first."""
    from .models import AppStoreSubscription

    return AppStoreSubscription.objects.filter(tenant_id=tenant.pk).order_by(
        "-entitles", F("expires_at").desc(nulls_last=True)
    )


def preloaded_app_store_subscriptions(tenant):
    """The rows a caller has already prefetched onto ``tenant``, else ``None``."""
    prefetched = getattr(tenant, "_prefetched_objects_cache", None)
    return prefetched.get("app_store_subscriptions") if isinstance(prefetched, dict) else None


def has_apple_subscription(tenant) -> bool:
    pk = getattr(tenant, "pk", None)
    if not isinstance(pk, (uuid.UUID, str)):  # unsaved, or a test double
        return False
    preloaded = preloaded_app_store_subscriptions(tenant)
    if preloaded is not None:
        return any(subscription.entitles for subscription in preloaded)
    from .models import AppStoreSubscription

    return AppStoreSubscription.objects.filter(tenant_id=tenant.pk, entitles=True).exists()


def is_paying(tenant) -> bool:
    """A live Stripe subscription or an entitling Apple subscription."""
    if tenant is None:
        return False
    return bool(getattr(tenant, "stripe_subscription_id", "")) or has_apple_subscription(tenant)


def ai_paused(tenant) -> bool:
    """The assistant is paused for this person: suspended, not on a trial, nobody paying.

    The same predicate the Telegram/LINE channels inline at their five refusal sites
    (``status == SUSPENDED and not is_trial and not is_paying``), plus the budget-exempt
    exclusion: canary/internal accounts sit outside the billing lifecycle and are never
    paused. Status, trial and exemption are checked first, so only a suspended,
    non-trial, non-exempt tenant without a Stripe id reaches the one query (the
    entitling Apple-subscription ``exists()``): an active tenant costs none, a paused
    one costs exactly one.
    """
    if tenant is None:
        return False
    from apps.tenants.models import Tenant

    if getattr(tenant, "status", None) != Tenant.Status.SUSPENDED:
        return False
    if getattr(tenant, "is_trial", False) or getattr(tenant, "is_budget_exempt", False):
        return False
    return not is_paying(tenant)


def lapsed_unpaid(tenant) -> bool:
    """The account's paid assistant has lapsed and nothing entitles it now.

    Status SUSPENDED, DEPROVISIONING or DELETED, and none of: paying (Stripe or an
    entitling Apple subscription), an unexpired trial, budget-exempt. That is the
    negation of ``Tenant.has_entitlement`` (what ``subscription.active`` reports),
    limited to those three statuses, so on ``/tenants/me/`` ``paywall`` is never true
    beside a fresh ``active`` true.

    Wider than ``ai_paused`` on purpose; only the iOS paywall reads it. It covers a
    churned Stripe user (cancellation goes DEPROVISIONING then DELETED) and a
    SUSPENDED tenant whose ``is_trial`` is still true but whose trial has ended.
    ``ai_paused`` stays the narrower Telegram/LINE predicate.

    Never lapsed: PENDING/PROVISIONING (a new signup or a re-provision under way) and
    ACTIVE (an ACTIVE tenant whose trial ran out is served until the daily
    ``expire_trials`` sweep suspends it). Exemption and trial are checked before the
    one query (the entitling Apple-subscription ``exists()``), so only a lapsed
    tenant without a Stripe id costs it.
    """
    if tenant is None:
        return False
    from django.utils import timezone

    from apps.tenants.models import Tenant

    if getattr(tenant, "status", None) not in (
        Tenant.Status.SUSPENDED,
        Tenant.Status.DEPROVISIONING,
        Tenant.Status.DELETED,
    ):
        return False
    if getattr(tenant, "is_budget_exempt", False):
        return False
    if getattr(tenant, "is_trial", False):
        trial_ends_at = getattr(tenant, "trial_ends_at", None)
        if trial_ends_at is not None and trial_ends_at > timezone.now():
            return False
    return not is_paying(tenant)


def paying_q(prefix: str = "") -> Q:
    """``is_paying`` as a queryset filter on Tenant (``prefix`` for related lookups,
    e.g. ``"tenant__"``). ``Exists`` rather than a join, so a tenant with several App
    Store rows is never returned more than once."""
    from django.db.models import Exists, OuterRef

    from .models import AppStoreSubscription

    apple = Exists(AppStoreSubscription.objects.filter(tenant_id=OuterRef(f"{prefix}pk"), entitles=True))
    return Q(**{f"{prefix}stripe_subscription_id__gt": ""}) | Q(apple)


def billing_source(tenant) -> str:
    """Who bills this person right now: "apple", "stripe" or "" (nobody). Apple wins
    when both are live — Apple has already charged and can't be cancelled by us."""
    if has_apple_subscription(tenant):
        return APPLE
    if tenant is not None and getattr(tenant, "stripe_subscription_id", ""):
        return STRIPE
    return ""
