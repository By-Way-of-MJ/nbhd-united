"""DRF authentication classes that set RLS context."""

import logging

from django.utils import timezone
from rest_framework import exceptions
from rest_framework.authentication import BaseAuthentication
from rest_framework_simplejwt.authentication import JWTAuthentication
from rest_framework_simplejwt.exceptions import AuthenticationFailed as JWTAuthenticationFailed
from rest_framework_simplejwt.exceptions import InvalidToken
from rest_framework_simplejwt.settings import api_settings as jwt_settings

from apps.crypto import audit

from .auth_lookup import attach_name_lists, auth_queryset, fetch_auth_row, rls_context_already_set
from .middleware import _tenant_context, set_rls_context

logger = logging.getLogger(__name__)


class JWTAuthenticationWithRLS(JWTAuthentication):
    """Wrap SimpleJWT to set Postgres RLS session variables on success
    and to enforce password-rotation-based force-logout.

    Force-logout protocol: tokens carry a ``pw_iat`` claim (set by
    ``EmailTokenObtainPairSerializer.get_token``) holding the unix
    timestamp of the user's ``password_last_changed_at`` at issue time.
    On every request, we compare it against the current
    ``user.password_last_changed_at`` and reject if the password has
    been rotated since the token was minted. Both access and refresh
    tokens carry the claim, so a rotation invalidates every outstanding
    session without needing the simplejwt token_blacklist app.

    Legacy tokens (issued before this code shipped) carry no claim;
    we treat that as ``pw_iat=0`` and only reject if the user has a
    non-null ``password_last_changed_at`` — meaning a rotation has
    happened since the token's issue.
    """

    def get_user(self, validated_token):
        """SimpleJWT's ``get_user`` with the tenant preloaded.

        The stock implementation fetches the User alone; ``authenticate()``
        then touches ``user.tenant``, costing a second cross-region query on
        every request. ``select_related`` folds both into one round trip.
        The same statement sets the RLS session variables and leaves the large
        tenant JSON columns behind; see ``auth_lookup``.
        Mirrors rest_framework_simplejwt 5.5.1 semantics otherwise.
        """
        try:
            user_id = validated_token[jwt_settings.USER_ID_CLAIM]
        except KeyError as e:
            raise InvalidToken("Token contained no recognizable user identification") from e

        try:
            user = fetch_auth_row(
                auth_queryset(self.user_model.objects.all()),
                **{jwt_settings.USER_ID_FIELD: user_id},
            )
        except self.user_model.DoesNotExist as e:
            raise JWTAuthenticationFailed("User not found", code="user_not_found") from e

        if jwt_settings.CHECK_USER_IS_ACTIVE and not user.is_active:
            raise JWTAuthenticationFailed("User is inactive", code="user_inactive")

        if jwt_settings.CHECK_REVOKE_TOKEN:
            from rest_framework_simplejwt.utils import get_md5_hash_password

            if validated_token.get(jwt_settings.REVOKE_TOKEN_CLAIM) != get_md5_hash_password(user.password):
                raise JWTAuthenticationFailed("The user's password has been changed.", code="password_changed")

        return user

    def authenticate(self, request):
        result = super().authenticate(request)
        if result is None:
            return None

        user, token = result

        # Force-logout enforcement.
        pw_changed_at = getattr(user, "password_last_changed_at", None)
        if pw_changed_at is not None:
            token_pw_iat = int(token.get("pw_iat") or 0)
            if token_pw_iat < int(pw_changed_at.timestamp()):
                logger.info(
                    "Rejecting JWT for user %s — token pw_iat=%d < password_last_changed_at=%s",
                    user.id,
                    token_pw_iat,
                    pw_changed_at.isoformat(),
                )
                raise exceptions.AuthenticationFailed(
                    "Session expired due to a security update. Please sign in again.",
                    code="password_rotated",
                )

        tenant = getattr(user, "tenant", None)
        if tenant:
            _tenant_context.tenant = tenant
            if rls_context_already_set(user):
                attach_name_lists(user, tenant)
            else:
                set_rls_context(tenant_id=tenant.id, user_id=user.id, as_tenant=True)
            # Subscriber authenticated: any synchronous decrypt under this
            # request is an owner reading their own data. Upgrades the "system"
            # the middleware set at request entry.
            audit.set_principal("owner_request")

        return result


class PersonalAccessTokenAuthentication(BaseAuthentication):
    """Authenticate requests bearing a ``pat_…`` token.

    Reads ``Authorization: Bearer pat_<secret>``, SHA-256 hashes it,
    looks up the matching PersonalAccessToken row, checks validity,
    sets RLS context, and stamps ``last_used_at``.
    """

    keyword = "Bearer"

    def authenticate_header(self, request):
        return 'Bearer realm="api"'

    def authenticate(self, request):
        auth_header = request.META.get("HTTP_AUTHORIZATION", "")
        if not auth_header.startswith(f"{self.keyword} pat_"):
            return None  # Not a PAT — let the next auth class try

        raw_token = auth_header[len(self.keyword) + 1 :]  # strip "Bearer "

        from .pat_models import PersonalAccessToken, hash_token

        token_hash = hash_token(raw_token)
        try:
            pat = fetch_auth_row(
                auth_queryset(PersonalAccessToken.objects.all(), user="user", tenant="user__tenant"),
                token_hash=token_hash,
            )
        except PersonalAccessToken.DoesNotExist:
            raise exceptions.AuthenticationFailed("Invalid token.")

        if not pat.is_valid:
            if pat.revoked_at is not None:
                raise exceptions.AuthenticationFailed("Token has been revoked.")
            raise exceptions.AuthenticationFailed("Token has expired.")

        user = pat.user
        tenant = getattr(user, "tenant", None)
        if tenant:
            _tenant_context.tenant = tenant
            if rls_context_already_set(pat):
                attach_name_lists(pat, tenant)
            else:
                set_rls_context(tenant_id=tenant.id, user_id=user.id, as_tenant=True)
            # PAT authenticates the subscriber; a synchronous decrypt under it
            # is an owner-initiated read. Same upgrade as the JWT path.
            audit.set_principal("owner_request")

        # Stamp last_used_at, throttled to once a minute — the unconditional
        # UPDATE added a cross-region write round trip to every PAT request.
        if pat.last_used_at is None or (timezone.now() - pat.last_used_at).total_seconds() > 60:
            pat.touch()

        # Stash the PAT on the request for downstream scope checks
        request.auth_pat = pat
        return (user, pat)
