"""Tenant serializers."""

from zoneinfo import available_timezones

from django.conf import settings
from django.utils import timezone
from rest_framework import serializers
from rest_framework.exceptions import AuthenticationFailed
from rest_framework_simplejwt.serializers import TokenObtainPairSerializer

from apps.common.db_batch import fetch_together

from .models import Tenant, User

_VALID_TIMEZONES = available_timezones()
ONBOARDING_INTERESTS_MAX_CHARS = 400


def _validate_timezone(value: str) -> str:
    if value not in _VALID_TIMEZONES:
        raise serializers.ValidationError(f"Invalid timezone: {value}")
    return value


class UserSerializer(serializers.ModelSerializer):
    apple_linked = serializers.SerializerMethodField()
    # Stored in ``preferences["onboarding_interests"]`` (shared with the
    # Telegram/LINE onboarding flow) and rendered into USER.md's Profile block.
    onboarding_interests = serializers.CharField(required=False, allow_blank=True, write_only=True)

    class Meta:
        model = User
        fields = (
            "id",
            "username",
            "email",
            "display_name",
            "language",
            "timezone",
            "telegram_chat_id",
            "telegram_username",
            "line_user_id",
            "line_display_name",
            "preferred_channel",
            "location_city",
            "location_lat",
            "location_lon",
            "apple_linked",
            "onboarding_interests",
        )
        read_only_fields = (
            "id",
            "username",
            "email",
            "telegram_chat_id",
            "telegram_username",
            "line_user_id",
            "line_display_name",
        )

    def validate_preferred_channel(self, value):
        from apps.router.telegram_availability import TELEGRAM_UNAVAILABLE_DETAIL, telegram_inbound_enabled

        if value == "telegram" and not telegram_inbound_enabled():
            raise serializers.ValidationError(TELEGRAM_UNAVAILABLE_DETAIL, code="telegram_unavailable")
        return value

    def validate_timezone(self, value):
        return _validate_timezone(value)

    def validate_onboarding_interests(self, value):
        from apps.friends.project_hygiene import clean_text

        return clean_text(value, limit=ONBOARDING_INTERESTS_MAX_CHARS)

    def to_representation(self, instance):
        data = super().to_representation(instance)
        interests = (instance.preferences or {}).get("onboarding_interests", "")
        if isinstance(interests, list):
            interests = ", ".join(str(item).strip() for item in interests if str(item).strip())
        data["onboarding_interests"] = interests if isinstance(interests, str) else ""
        return data

    def update(self, instance, validated_data):
        if "onboarding_interests" in validated_data:
            interests = validated_data.pop("onboarding_interests")
            preferences = dict(instance.preferences or {})
            if interests:
                preferences["onboarding_interests"] = interests
            else:
                preferences.pop("onboarding_interests", None)
            instance.preferences = preferences
        return super().update(instance, validated_data)

    def get_apple_linked(self, obj):
        if "external_identities" in getattr(obj, "_prefetched_objects_cache", {}):
            return any(identity.provider == "apple" for identity in obj.external_identities.all())
        return obj.external_identities.filter(provider="apple").exists()

    def validate_location_lat(self, value):
        if value is not None and not (-90 <= value <= 90):
            raise serializers.ValidationError("Latitude must be between -90 and 90.")
        return value

    def validate_location_lon(self, value):
        if value is not None and not (-180 <= value <= 180):
            raise serializers.ValidationError("Longitude must be between -180 and 180.")
        return value


class _AccountReads:
    """Everything the account payload needs from the database, in one round trip.

    The subscription and sign-in rows are lent to ``tenant`` and its user as prefetched
    relations, which ``entitlement`` and ``UserSerializer`` look for. They are taken
    back on exit, so later code using the same objects never sees an old answer."""

    def __init__(self, tenant):
        from datetime import date

        from apps.billing.entitlement import app_store_subscriptions
        from apps.billing.model_offers import offer_health
        from apps.billing.models import FreeModelOffer, MonthlyBudget

        offers = FreeModelOffer.objects.filter(pk=1)
        self.budgets = MonthlyBudget.objects.filter(month=date.today().replace(day=1))
        health = offer_health(offers.values("model_id"))
        subscriptions = app_store_subscriptions(tenant)
        identities = tenant.user.external_identities.all()
        fetch_together(offers, health, self.budgets, subscriptions, identities)
        self.offer = next(iter(offers), None)  # None: the offer helpers create the row and look up its health
        self.offer_health = health if self.offer else None
        self._lent = [
            (tenant, "app_store_subscriptions", subscriptions),
            (tenant.user, "external_identities", identities),
        ]

    def __enter__(self):
        for instance, relation, rows in self._lent:
            instance.__dict__.setdefault("_prefetched_objects_cache", {})[relation] = rows
        return self

    def __exit__(self, *exc_info):
        for instance, relation, _rows in self._lent:
            instance._prefetched_objects_cache.pop(relation, None)


class TenantSerializer(serializers.ModelSerializer):
    user = UserSerializer(read_only=True)
    has_active_subscription = serializers.SerializerMethodField()
    trial_days_remaining = serializers.SerializerMethodField()
    platform_budget_exceeded = serializers.SerializerMethodField()
    telegram_available = serializers.SerializerMethodField()
    gravity_available = serializers.SerializerMethodField()
    effective_model = serializers.SerializerMethodField()
    free_model_offer = serializers.SerializerMethodField()
    friends_agent_propose_enabled = serializers.SerializerMethodField()
    web_redesign = serializers.SerializerMethodField()
    keep_chatting = serializers.SerializerMethodField()
    projects_v2_enabled = serializers.SerializerMethodField()
    subscription = serializers.SerializerMethodField()

    class Meta:
        model = Tenant
        fields = (
            "id",
            "user",
            "status",
            "model_tier",
            "has_active_subscription",
            "subscription",
            "trial_days_remaining",
            "trial_started_at",
            "trial_ends_at",
            "is_trial",
            "is_synthetic",
            "is_eval_sink",
            "container_id",
            "container_fqdn",
            "messages_today",
            "messages_this_month",
            "tokens_this_month",
            "estimated_cost_this_month",
            "monthly_token_budget",
            "monthly_cost_budget",
            "last_message_at",
            "provisioned_at",
            "config_refreshed_at",
            "config_version",
            "pending_config_version",
            "hibernated_at",
            "created_at",
            "pending_deletion",
            "deletion_scheduled_at",
            "preferred_model",
            "applied_model",
            "applied_model_at",
            "effective_model",
            "free_model_offer",
            "task_model_preferences",
            "platform_budget_exceeded",
            "finance_enabled",
            "telegram_available",
            "gravity_available",
            "fuel_enabled",
            "datebook_enabled",
            "core_enabled",
            "constellation_enabled",
            "neighborhood_enabled",
            "friends_enabled",
            "friends_agent_propose_enabled",
            "byo_models_enabled",
            "web_redesign",
            "keep_chatting",
            "projects_v2_enabled",
        )
        read_only_fields = fields

    def to_representation(self, instance):
        with _AccountReads(instance) as self._reads:
            return super().to_representation(instance)

    def get_projects_v2_enabled(self, obj):
        from apps.friends.project_flags import projects_v2_enabled

        return projects_v2_enabled(obj)

    def get_keep_chatting(self, obj):
        from apps.router.chat_gates import keep_chatting_enabled

        return keep_chatting_enabled(obj)

    def get_web_redesign(self, obj):
        """Open Sky web console gate (WEB_REDESIGN_TENANT_IDS, fail-closed)."""
        from apps.router.chat_gates import web_redesign_enabled

        return web_redesign_enabled(obj)

    def get_friends_agent_propose_enabled(self, obj):
        """Whether the assistant may PROPOSE shares/mission-tasks (PR9). Read via
        getattr so this serializer is correct whether or not the PR9 model field
        has landed yet (default False = absorb-only)."""
        return bool(getattr(obj, "friends_agent_propose_enabled", False))

    def get_telegram_available(self, obj):
        from apps.router.telegram_availability import telegram_inbound_enabled

        return telegram_inbound_enabled()

    def get_gravity_available(self, obj):
        """Platform-level availability of the Gravity (finance) module. When
        False (the production default — see GRAVITY_ENABLED in settings),
        Gravity is paused for privacy and the frontend hides the tab + the
        enable toggle regardless of the tenant's stored ``finance_enabled``."""
        return bool(getattr(settings, "GRAVITY_ENABLED", False))

    def get_effective_model(self, obj):
        """The model the tenant is actually on right now — the rolling free-offer
        default included. The UI uses this (not a static DEFAULT_MODEL) to render
        the Active badge when the user hasn't explicitly picked a model."""
        from apps.orchestrator.config_generator import effective_primary_model

        try:
            return effective_primary_model(obj, self._reads.offer)
        except Exception:  # noqa: BLE001 — never break the settings payload over this
            return obj.preferred_model or ""

    def get_free_model_offer(self, obj):
        """State of the limited-time free-model promotion + its health, so the
        settings page can show the banner and switch-back status."""
        from apps.billing.model_offers import offer_state

        try:
            return offer_state(self._reads.offer, self._reads.offer_health)
        except Exception:  # noqa: BLE001
            return {"active": False}

    def get_subscription(self, obj):
        """Source-neutral plan state for the apps (Stripe or App Store)."""
        from apps.billing.apple_iap import subscription_summary

        try:
            return subscription_summary(obj)
        except Exception:  # noqa: BLE001 — never break the profile over this
            return {"active": bool(obj.has_entitlement), "source": "", "status": ""}

    def get_has_active_subscription(self, obj):
        from apps.billing.entitlement import is_paying

        has_real_subscription = is_paying(obj) and obj.status != Tenant.Status.DELETED
        on_trial = bool(obj.is_trial) and obj.trial_ends_at and obj.trial_ends_at > timezone.now()
        return has_real_subscription or on_trial

    def get_trial_days_remaining(self, obj):
        if not obj.is_trial or not obj.trial_ends_at:
            return None

        days = (obj.trial_ends_at - timezone.now()).days
        return max(0, days)

    def get_platform_budget_exceeded(self, obj):
        return any(budget.is_over_budget for budget in self._reads.budgets)


class TenantRegistrationSerializer(serializers.Serializer):
    """Used during onboarding — Telegram linking happens later via QR flow."""

    display_name = serializers.CharField(max_length=255, required=False, default="Friend")
    language = serializers.CharField(max_length=10, required=False, default="en")
    timezone = serializers.CharField(max_length=63, required=False, default="UTC")
    agent_persona = serializers.CharField(max_length=30, required=False, default="neighbor")
    # Optional Neighborhood invite token (from a /friends/invite/<token> landing).
    # Claimed after provisioning; a bad/expired token never blocks the signup.
    invite_token = serializers.CharField(max_length=64, required=False, allow_blank=True, default="")

    def validate_timezone(self, value):
        return _validate_timezone(value)

    def validate_agent_persona(self, value):
        from apps.orchestrator.personas import PERSONAS

        if value not in PERSONAS:
            raise serializers.ValidationError(f"Unknown persona: {value}")
        return value


class HeartbeatConfigSerializer(serializers.Serializer):
    """Serializer for heartbeat window and proactive assistant settings."""

    enabled = serializers.BooleanField(required=False)
    start_hour = serializers.IntegerField(required=False, min_value=0, max_value=23)
    window_hours = serializers.IntegerField(
        required=False,
        min_value=1,
        max_value=6,
    )
    feature_tips = serializers.BooleanField(required=False)

    def validate_window_hours(self, value):
        if value > 6:
            raise serializers.ValidationError("Heartbeat window cannot exceed 6 hours.")
        return value


class EmailTokenObtainPairSerializer(TokenObtainPairSerializer):
    username_field = "email"

    @classmethod
    def get_token(cls, user):
        """Inject a ``pw_iat`` claim so the auth class can invalidate
        tokens issued before a password rotation. The claim is the
        user's ``password_last_changed_at`` as a unix timestamp, or 0
        when never set (legacy users — any token is accepted).

        Paired with ``JWTAuthenticationWithRLS.authenticate`` which
        rejects tokens where ``pw_iat`` is older than the current
        ``password_last_changed_at`` on the user row.
        """
        token = super().get_token(user)
        pw_changed_at = getattr(user, "password_last_changed_at", None)
        token["pw_iat"] = int(pw_changed_at.timestamp()) if pw_changed_at else 0
        return token

    def validate(self, attrs):
        # Resolve the account by EMAIL, not by the ``username`` column. The
        # stock ``authenticate(username=email)`` only matched users whose
        # ``username`` happened to equal their email, so any account created
        # with a different username — the Telegram path's ``tg_<chat_id>``, an
        # admin-made user, or anyone who later changes their email — was
        # silently locked out of web login with this exact "no active account"
        # error (indistinguishable from a wrong password). Looking up by
        # ``email__iexact`` removes that whole class of footgun and makes the
        # match case-insensitive, consistent with signup's dupe check and the
        # password-reset flow.
        email = (attrs.get("email") or "").strip()
        password = attrs.get("password") or ""
        # email is app-unique but carries no DB constraint, so order
        # deterministically — a stray duplicate must never make *which* account
        # logs in depend on arbitrary row order.
        user = User.objects.filter(email__iexact=email).order_by("date_joined", "id").first() if email else None
        # Always run one password hash for an existing user *before* the
        # is_active gate (and a dummy hash when the user is missing) so response
        # timing never reveals whether an email is unregistered, registered, or
        # merely deactivated. Mirrors Django's ModelBackend, which hashes first
        # and checks is_active second; a naive ``is_active or check_password``
        # short-circuits the hash for inactive accounts and leaks them by timing.
        if user is None:
            User().set_password(password)
            raise AuthenticationFailed(self.error_messages["no_active_account"], "no_active_account")
        password_ok = user.check_password(password)
        if not password_ok or not user.is_active:
            raise AuthenticationFailed(self.error_messages["no_active_account"], "no_active_account")
        self.user = user
        refresh = self.get_token(self.user)
        return {"refresh": str(refresh), "access": str(refresh.access_token)}
