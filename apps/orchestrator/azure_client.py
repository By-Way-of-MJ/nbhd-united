"""Azure Container Apps SDK client for provisioning OpenClaw instances.

This module wraps the Azure SDK calls. In development/testing, set
AZURE_MOCK=true to skip real Azure calls.
"""

from __future__ import annotations

import logging
import os
import tempfile
from typing import Any

from django.conf import settings

from .local_test import local_root, mock_kek, share_path

logger = logging.getLogger(__name__)


def _is_mock() -> bool:
    return os.environ.get("AZURE_MOCK", "false").lower() == "true"


def is_mock() -> bool:
    """Public alias for `_is_mock()`.

    Callers outside this module that need to refuse outright under mock
    mode (rather than silently letting a `[MOCK] ...` no-op fall through
    to a "success" message) should use this instead of importing the
    private name.
    """
    return _is_mock()


# Credential and container client are cached per process. Both are
# thread-safe and cache/refresh their AAD tokens internally; constructing
# them per call re-ran the IMDS token exchange (1-3s) inside request-path
# operations like wake_container_app.
_provisioner_credential = None
_container_client = None

_OPENCLAW_PROXY_PORT = 8080
_OPENCLAW_READINESS_PATH = "/proxy-health"


def _gateway_readiness_probe_payload() -> dict[str, Any]:
    """Return the readiness-only probe used by new tenant containers."""
    return {
        "type": "Readiness",
        "httpGet": {
            "path": _OPENCLAW_READINESS_PATH,
            "port": _OPENCLAW_PROXY_PORT,
            "scheme": "HTTP",
        },
        "initialDelaySeconds": 3,
        "periodSeconds": 5,
        "timeoutSeconds": 2,
        "failureThreshold": 3,
        "successThreshold": 1,
    }


# Explicit TCP startup + liveness probes on the proxy port. Without them Azure
# supplies defaults whose liveness budget (~20 s) is shorter than a cold boot's
# pre-proxy work, so a slow `openclaw doctor --fix` got the container killed
# forever (oc-13fa39df, 2026-10-14). The startup probe allows 5 s + 48 x 5 s
# (~4 min) before liveness takes over, covering the entrypoint's own 3-minute
# gateway guard.
_OPENCLAW_TCP_PROBE_SETTINGS: dict[str, dict[str, int]] = {
    "Startup": {"initialDelaySeconds": 5, "periodSeconds": 5, "timeoutSeconds": 3, "failureThreshold": 48},
    "Liveness": {"initialDelaySeconds": 5, "periodSeconds": 10, "timeoutSeconds": 5, "failureThreshold": 3},
}


def _gateway_tcp_probe_payloads() -> list[dict[str, Any]]:
    """Return the explicit TCP startup + liveness probes for tenant containers."""
    return [
        {"type": probe_type, "tcpSocket": {"port": _OPENCLAW_PROXY_PORT}, **timings}
        for probe_type, timings in _OPENCLAW_TCP_PROBE_SETTINGS.items()
    ]


def _get_provisioner_credential():
    """Get credential for the provisioning identity (elevated permissions).

    In production, uses the dedicated user-assigned managed identity.
    In local dev, falls back to DefaultAzureCredential (Azure CLI login).
    """
    global _provisioner_credential
    if _provisioner_credential is None:
        from azure.identity import DefaultAzureCredential, ManagedIdentityCredential

        client_id = str(getattr(settings, "AZURE_PROVISIONER_CLIENT_ID", "") or "").strip()
        if client_id:
            _provisioner_credential = ManagedIdentityCredential(client_id=client_id)
        else:
            _provisioner_credential = DefaultAzureCredential()
    return _provisioner_credential


_decrypt_broker_credential = None


def _get_decrypt_broker_credential():
    """Get credential for the decrypt-broker identity (unwrap-only).

    Deliberately a SEPARATE cached identity from `_get_provisioner_credential`.
    The provisioner's Azure RBAC role (`nbhd-kek-provisioner`) can create,
    wrap, rotate, and soft-delete KEKs but is never granted `keys/unwrap/
    action`; only the broker's role (`nbhd-kek-decrypt-broker`) can unwrap.
    A compromised provisioner token can therefore mint or destroy keys but
    can never read plaintext DEKs — that split is the whole point (T3
    guarantee, encryption-at-rest directive). `unwrap_dek` is the only
    caller; every other KEK operation uses `_get_provisioner_credential`.

    In production, uses the dedicated `mi-nbhd-decrypt` managed identity via
    `AZURE_DECRYPT_BROKER_CLIENT_ID`. In local dev, falls back to
    DefaultAzureCredential (Azure CLI login) — same fallback shape as the
    provisioner, but cached in its own module-level global so the two are
    always distinct objects even when both fall back.
    """
    global _decrypt_broker_credential
    if _decrypt_broker_credential is None:
        from azure.identity import DefaultAzureCredential, ManagedIdentityCredential

        client_id = str(getattr(settings, "AZURE_DECRYPT_BROKER_CLIENT_ID", "") or "").strip()
        if client_id:
            _decrypt_broker_credential = ManagedIdentityCredential(client_id=client_id)
        else:
            _decrypt_broker_credential = DefaultAzureCredential()
    return _decrypt_broker_credential


def get_container_client():
    """Get Azure Container Apps API client (cached per process)."""
    if _is_mock():
        return None

    global _container_client
    if _container_client is None:
        from azure.mgmt.appcontainers import ContainerAppsAPIClient

        _container_client = ContainerAppsAPIClient(_get_provisioner_credential(), settings.AZURE_SUBSCRIPTION_ID)
    return _container_client


def get_identity_client():
    """Get Azure Managed Identity client."""
    if _is_mock():
        return None

    from azure.mgmt.msi import ManagedServiceIdentityClient

    return ManagedServiceIdentityClient(_get_provisioner_credential(), settings.AZURE_SUBSCRIPTION_ID)


def _build_container_secret(
    secret_name: str,
    *,
    plain_value: str,
    key_vault_secret_name: str,
    identity_id: str,
) -> dict[str, str]:
    """Build Container Apps secret payload using Key Vault by default."""
    backend = str(getattr(settings, "OPENCLAW_CONTAINER_SECRET_BACKEND", "keyvault") or "keyvault").strip().lower()
    if backend == "keyvault":
        vault_name = str(getattr(settings, "AZURE_KEY_VAULT_NAME", "") or "").strip()
        kv_secret_name = str(key_vault_secret_name or "").strip()
        if vault_name and kv_secret_name and identity_id:
            return {
                "name": secret_name,
                "keyVaultUrl": f"https://{vault_name}.vault.azure.net/secrets/{kv_secret_name}",
                "identity": identity_id,
            }

        logger.warning(
            "Key Vault secret reference disabled for %s due to missing vault/secret/identity; "
            "falling back to inline secret value",
            secret_name,
        )

    return {"name": secret_name, "value": plain_value}


def create_managed_identity(tenant_id: str) -> dict[str, str]:
    """Create a User-Assigned Managed Identity for a tenant.

    Returns dict with 'id', 'client_id', 'principal_id'.
    """
    if _is_mock():
        logger.info("[MOCK] Created managed identity for tenant %s", tenant_id)
        return {
            "id": f"/mock/identity/{tenant_id}",
            "client_id": f"mock-client-{tenant_id}",
            "principal_id": f"mock-principal-{tenant_id}",
        }

    client = get_identity_client()
    identity = client.user_assigned_identities.create_or_update(
        resource_group_name=settings.AZURE_RESOURCE_GROUP,
        resource_name=f"mi-nbhd-{str(tenant_id)[:20]}",
        parameters={
            "location": settings.AZURE_LOCATION,
            "tags": {"tenant_id": str(tenant_id), "service": "nbhd-united"},
        },
    )
    return {
        "id": identity.id,
        "client_id": identity.client_id,
        "principal_id": identity.principal_id,
    }


def get_authorization_client():
    """Get Azure Authorization Management client."""
    if _is_mock():
        return None

    from azure.mgmt.authorization import AuthorizationManagementClient

    return AuthorizationManagementClient(_get_provisioner_credential(), settings.AZURE_SUBSCRIPTION_ID)


# Platform-shared secrets every tenant MI needs read access to. The
# tenant-specific internal API key (`tenant-<uuid>-internal-key`, Phase 1b)
# is added per-call by `provision_tenant`. Vault-scope grants used to let
# any tenant MI read cross-cutting secrets (database-url, stripe-live-
# secret-key, storage-account-key, qstash-*); per-secret RBAC keeps the
# blast radius of an MI-token leak to just the names listed here plus the
# tenant's own internal key.
DEFAULT_TENANT_KV_SECRETS: tuple[str, ...] = (
    "openrouter-api-key",
    "brave-api-key",
)


def assign_key_vault_role(
    principal_id: str,
    secret_names: tuple[str, ...] | list[str] | None = None,
) -> None:
    """Grant 'Key Vault Secrets User' to identity, scoped per-secret.

    `secret_names` defaults to `DEFAULT_TENANT_KV_SECRETS`. Pass an explicit
    tuple/list to override (e.g. fleet migration that needs to cover legacy
    bindings like `telegram-bot-token`). Each name gets its own role
    assignment at `.../vaults/<vault>/secrets/<name>` scope.

    Idempotent: deterministic uuid5 assignment names mean re-running on
    already-granted secrets is a no-op (Azure returns 409, swallowed).
    """
    if _is_mock():
        logger.info("[MOCK] Assigned Key Vault Secrets User to %s", principal_id)
        return

    import uuid

    client = get_authorization_client()

    vault_name = str(getattr(settings, "AZURE_KEY_VAULT_NAME", "") or "").strip()
    if not vault_name:
        raise ValueError("AZURE_KEY_VAULT_NAME is not configured")

    # Well-known Azure built-in role ID for Key Vault Secrets User
    KV_SECRETS_USER_ROLE = "4633458b-17de-408a-b874-0445c86b69e6"

    if secret_names is None:
        secret_names = DEFAULT_TENANT_KV_SECRETS

    vault_scope = (
        f"/subscriptions/{settings.AZURE_SUBSCRIPTION_ID}"
        f"/resourceGroups/{settings.AZURE_RESOURCE_GROUP}"
        f"/providers/Microsoft.KeyVault/vaults/{vault_name}"
    )

    from azure.mgmt.authorization.models import RoleAssignmentCreateParameters

    for secret_name in secret_names:
        scope = f"{vault_scope}/secrets/{secret_name}"
        role_def_id = f"{scope}/providers/Microsoft.Authorization/roleDefinitions/{KV_SECRETS_USER_ROLE}"

        # Deterministic UUID → idempotent (same identity + role + scope = same assignment name)
        assignment_name = str(
            uuid.uuid5(
                uuid.NAMESPACE_URL,
                f"{principal_id}:{KV_SECRETS_USER_ROLE}:{scope}",
            )
        )

        try:
            client.role_assignments.create(
                scope=scope,
                role_assignment_name=assignment_name,
                parameters=RoleAssignmentCreateParameters(
                    role_definition_id=role_def_id,
                    principal_id=principal_id,
                    principal_type="ServicePrincipal",
                ),
            )
            logger.info("Assigned KV Secrets User to %s on %s/secrets/%s", principal_id, vault_name, secret_name)
        except Exception as exc:
            if hasattr(exc, "status_code") and exc.status_code == 409:
                logger.info("KV role already assigned to %s for %s (idempotent)", principal_id, secret_name)
            else:
                raise


def assign_acr_pull_role(principal_id: str) -> None:
    """Assign 'AcrPull' to identity on the project container registry."""
    if _is_mock():
        logger.info("[MOCK] Assigned AcrPull to %s", principal_id)
        return

    import uuid

    client = get_authorization_client()

    acr_server = str(getattr(settings, "AZURE_ACR_SERVER", "") or "").strip()
    if not acr_server:
        raise ValueError("AZURE_ACR_SERVER is not configured")
    # Extract registry name from server FQDN (e.g. "nbhdunited.azurecr.io" -> "nbhdunited")
    acr_name = acr_server.split(".")[0]

    # Well-known Azure built-in role ID for AcrPull
    ACR_PULL_ROLE = "7f951dda-4ed3-4680-a7ca-43fe172d538d"

    scope = (
        f"/subscriptions/{settings.AZURE_SUBSCRIPTION_ID}"
        f"/resourceGroups/{settings.AZURE_RESOURCE_GROUP}"
        f"/providers/Microsoft.ContainerRegistry/registries/{acr_name}"
    )
    role_def_id = f"{scope}/providers/Microsoft.Authorization/roleDefinitions/{ACR_PULL_ROLE}"

    assignment_name = str(
        uuid.uuid5(
            uuid.NAMESPACE_URL,
            f"{principal_id}:{ACR_PULL_ROLE}:{scope}",
        )
    )

    from azure.mgmt.authorization.models import RoleAssignmentCreateParameters

    try:
        client.role_assignments.create(
            scope=scope,
            role_assignment_name=assignment_name,
            parameters=RoleAssignmentCreateParameters(
                role_definition_id=role_def_id,
                principal_id=principal_id,
                principal_type="ServicePrincipal",
            ),
        )
        logger.info("Assigned AcrPull to %s on %s", principal_id, acr_name)
    except Exception as exc:
        if hasattr(exc, "status_code") and exc.status_code == 409:
            logger.info("AcrPull role already assigned to %s (idempotent)", principal_id)
        else:
            raise


def store_tenant_internal_key_in_key_vault(tenant_id: str, plaintext_key: str) -> str:
    """Store a tenant's internal API key in Azure Key Vault.

    Uses naming convention: tenant-<uuid>-internal-key
    Returns the KV secret name.
    """
    secret_name = f"tenant-{tenant_id}-internal-key"

    if _is_mock():
        logger.info("[MOCK] Stored tenant internal key in KV: %s", secret_name)
        return secret_name

    from azure.keyvault.secrets import SecretClient

    vault_name = str(getattr(settings, "AZURE_KEY_VAULT_NAME", "") or "").strip()
    if not vault_name:
        raise ValueError("AZURE_KEY_VAULT_NAME is not configured")

    vault_url = f"https://{vault_name}.vault.azure.net"
    client = SecretClient(vault_url=vault_url, credential=_get_provisioner_credential())
    client.set_secret(secret_name, plaintext_key)

    logger.info("Stored tenant internal key in Key Vault: %s", secret_name)
    return secret_name


def read_key_vault_secret(secret_name: str, *, metadata_only: bool = False) -> str | None:
    """Read a secret value from Azure Key Vault.

    Returns the secret value or None if not found / not configured.
    """
    if _is_mock():
        logger.info("[MOCK] Read KV secret: %s", secret_name)
        return None

    from azure.keyvault.secrets import SecretClient

    vault_name = str(getattr(settings, "AZURE_KEY_VAULT_NAME", "") or "").strip()
    if not vault_name:
        logger.warning("AZURE_KEY_VAULT_NAME not configured, cannot read secret %s", secret_name)
        return None

    try:
        vault_url = f"https://{vault_name}.vault.azure.net"
        client = SecretClient(vault_url=vault_url, credential=_get_provisioner_credential())
        secret = client.get_secret(secret_name)
        return secret.value
    except Exception as exc:
        if metadata_only:
            logger.warning("Key Vault failure reason=secret_read_failed")
        else:
            logger.warning("Failed to read KV secret %s: %s", secret_name, exc)
        return None


# ---------------------------------------------------------------------------
# Encryption-at-rest (Phase 1, dark): tenant KEK lifecycle.
#
# Lives in a SEPARATE vault (AZURE_KEY_VAULT_NAME) from the platform's
# operational secrets (AZURE_KEY_VAULT_NAME) — AZURE_KEK_VAULT_NAME. Every
# tenant gets one RSA-3072 key named ``kek-<tenant_id>`` (the tenant's own
# UUID makes the name deterministic — no separate name↔tenant mapping needs
# to be persisted by this module; PR2's ``tenant_deks`` table is the actual
# system of record for wrapped DEKs + kek_version).
#
# Credential split is load-bearing: every operation here except `unwrap_dek`
# uses `_get_provisioner_credential()` (create/wrap/rotate/delete — never
# unwrap). Only `unwrap_dek` uses `_get_decrypt_broker_credential()`. This
# means a compromised provisioner token can mint or destroy tenant keys but
# can never read a plaintext DEK (T3 guarantee).
# ---------------------------------------------------------------------------

# Stateful mock KEK registry (AZURE_MOCK=true only) — real Key Vault is never
# touched when mocked. Deliberately STATEFUL (not a deterministic derivation
# from tenant_id) so tests can prove the T4 shred invariant end-to-end:
# create -> wrap/unwrap round-trip -> begin_delete (soft delete, STILL
# unwrappable — Key Vault's own recovery window) -> purge (irreversibly
# removed) -> unwrap raises. A deterministic mock has no state to destroy and
# cannot exercise that path at all.
#
# Shape: {tenant_id: {"key": bytes, "kek_version": str, "deleted": bool}}
_MOCK_KEK_REGISTRY: dict[str, dict[str, Any]] = {}


def _mock_kek_xor(data: bytes, key: bytes) -> bytes:
    """Reversible XOR standing in for RSA wrap/unwrap in mock mode.

    XOR is its own inverse, so `wrap_dek`/`unwrap_dek` can share this one
    helper and round-trip without touching real Key Vault. `key` is the
    tenant's mock KEK material from `_MOCK_KEK_REGISTRY`; repeating it over
    `data` keeps this correct even if a future caller wraps something longer
    than the key (Phase 1 DEKs are a fixed 32 bytes, so no repeat is
    actually exercised today).
    """
    if not key:
        return data
    return bytes(b ^ key[i % len(key)] for i, b in enumerate(data))


def create_tenant_kek(tenant_id: str) -> str:
    """Create a tenant's RSA-3072 Key Encryption Key in the KEK vault.

    Returns the kek_version. Uses the provisioner credential — creating a
    key is a management operation, not a decrypt, so the provisioner (which
    can never unwrap) is the right identity.
    """
    tid = str(tenant_id)

    if _is_mock():
        kek_version = "mock-v1"
        _MOCK_KEK_REGISTRY[tid] = {"key": mock_kek(tid) or os.urandom(32), "kek_version": kek_version, "deleted": False}
        logger.info("[MOCK] Created tenant KEK for tenant %s (version=%s)", tid, kek_version)
        return kek_version

    from azure.keyvault.keys import KeyClient

    vault_name = str(getattr(settings, "AZURE_KEK_VAULT_NAME", "") or "").strip()
    if not vault_name:
        raise ValueError("AZURE_KEK_VAULT_NAME is not configured")

    vault_url = f"https://{vault_name}.vault.azure.net"
    key_name = f"kek-{tid}"
    client = KeyClient(vault_url=vault_url, credential=_get_provisioner_credential())
    created = client.create_rsa_key(key_name, size=3072)
    kek_version = created.properties.version
    logger.info("Created tenant KEK %s for tenant %s (version=%s)", key_name, tid, kek_version)
    return kek_version


def wrap_dek(tenant_id: str, dek: bytes) -> tuple[bytes, str]:
    """Wrap a plaintext DEK under the tenant's KEK (RSA-OAEP-256).

    Returns (wrapped_bytes, kek_version). Provisioner credential — wrap is
    a one-way operation the provisioner is allowed to perform; only unwrap
    is broker-only.
    """
    tid = str(tenant_id)

    if _is_mock():
        entry = _MOCK_KEK_REGISTRY.get(tid)
        if entry is None and (key := mock_kek(tid)) is not None:
            entry = {"key": key, "kek_version": "mock-v1", "deleted": False}
            _MOCK_KEK_REGISTRY[tid] = entry
        if entry is None:
            raise LookupError(f"No KEK minted for tenant {tid} — call create_tenant_kek first")
        wrapped = _mock_kek_xor(dek, entry["key"])
        logger.info("[MOCK] Wrapped DEK for tenant %s (version=%s)", tid, entry["kek_version"])
        return wrapped, entry["kek_version"]

    from azure.keyvault.keys import KeyClient
    from azure.keyvault.keys.crypto import KeyWrapAlgorithm

    vault_name = str(getattr(settings, "AZURE_KEK_VAULT_NAME", "") or "").strip()
    if not vault_name:
        raise ValueError("AZURE_KEK_VAULT_NAME is not configured")

    vault_url = f"https://{vault_name}.vault.azure.net"
    key_name = f"kek-{tid}"
    client = KeyClient(vault_url=vault_url, credential=_get_provisioner_credential())
    crypto_client = client.get_cryptography_client(key_name)
    result = crypto_client.wrap_key(KeyWrapAlgorithm.rsa_oaep_256, dek)
    kek_version = result.key_id.rsplit("/", 1)[-1] if result.key_id else ""
    logger.info("Wrapped DEK for tenant %s (version=%s)", tid, kek_version)
    return result.encrypted_key, kek_version


def unwrap_dek(tenant_id: str, wrapped: bytes) -> bytes:
    """Unwrap a tenant's DEK — the ONE operation gated on the decrypt-broker
    identity, never the provisioner.

    Phase 1 has no KEK rotation yet, so this always targets the key's
    current/latest version (no explicit kek_version routing). Multi-version
    routing lands with Phase 5 rotation.

    Raises if the tenant's KEK was purged (or never minted) — fail-closed,
    never returns garbage.
    """
    tid = str(tenant_id)

    if _is_mock():
        entry = _MOCK_KEK_REGISTRY.get(tid)
        if entry is None and (key := mock_kek(tid)) is not None:
            entry = {"key": key, "kek_version": "mock-v1", "deleted": False}
            _MOCK_KEK_REGISTRY[tid] = entry
        if entry is None:
            raise LookupError(f"Cannot unwrap DEK for tenant {tid} — KEK was purged or never minted")
        if entry.get("deleted"):
            # Real Key Vault disables crypto operations the instant a key is
            # soft-deleted: the recovery window keeps the key RECOVERABLE, not
            # usable. Unwrap only works again after `recover_kek`.
            raise LookupError(f"Cannot unwrap DEK for tenant {tid} — KEK is soft-deleted (recover it first)")
        unwrapped = _mock_kek_xor(wrapped, entry["key"])
        logger.info("[MOCK] Unwrapped DEK for tenant %s", tid)
        return unwrapped

    from azure.keyvault.keys import KeyClient
    from azure.keyvault.keys.crypto import KeyWrapAlgorithm

    vault_name = str(getattr(settings, "AZURE_KEK_VAULT_NAME", "") or "").strip()
    if not vault_name:
        raise ValueError("AZURE_KEK_VAULT_NAME is not configured")

    vault_url = f"https://{vault_name}.vault.azure.net"
    key_name = f"kek-{tid}"
    client = KeyClient(vault_url=vault_url, credential=_get_decrypt_broker_credential())
    crypto_client = client.get_cryptography_client(key_name)
    result = crypto_client.unwrap_key(KeyWrapAlgorithm.rsa_oaep_256, wrapped)
    logger.info("Unwrapped DEK for tenant %s", tid)
    return result.key


def begin_delete_kek(tenant_id: str) -> None:
    """Soft-delete a tenant's KEK (provisioner credential).

    The key enters Key Vault's recovery window (soft-delete ON, 7 days per
    the az-CLI pre-work): the key material stays RECOVERABLE (`recover_kek`)
    until `purge_kek` is called, but crypto operations are disabled the moment
    it's deleted — a soft-deleted key can neither wrap nor unwrap. Mock: marks
    the registry entry deleted (so `unwrap_dek` now raises) while keeping the
    material so `recover_kek` can restore it — mirroring real Key Vault, where
    the grace window preserves recoverability, not usability.
    """
    tid = str(tenant_id)

    if local_root(tid) is not None:
        raise RuntimeError("Key deletion/recovery is unsupported in the persistent local test adapter")

    if _is_mock():
        entry = _MOCK_KEK_REGISTRY.get(tid)
        if entry is None and (key := mock_kek(tid)) is not None:
            entry = {"key": key, "kek_version": "mock-v1", "deleted": False}
            _MOCK_KEK_REGISTRY[tid] = entry
        if entry is not None:
            entry["deleted"] = True
        logger.info("[MOCK] Soft-deleted tenant KEK for tenant %s", tid)
        return

    from azure.keyvault.keys import KeyClient

    vault_name = str(getattr(settings, "AZURE_KEK_VAULT_NAME", "") or "").strip()
    if not vault_name:
        raise ValueError("AZURE_KEK_VAULT_NAME is not configured")

    vault_url = f"https://{vault_name}.vault.azure.net"
    key_name = f"kek-{tid}"
    client = KeyClient(vault_url=vault_url, credential=_get_provisioner_credential())
    client.begin_delete_key(key_name).result()
    logger.info("Soft-deleted tenant KEK %s for tenant %s (recovery window open)", key_name, tid)


def recover_kek(tenant_id: str) -> None:
    """Recover a soft-deleted KEK back to enabled state (provisioner credential).

    The grace-window resurrection path: a tenant deprovisioned and then
    re-provisioned inside Key Vault's 7-day recovery window gets the SAME KEK
    back, so its existing wrapped DEK — and any ciphertext already under it —
    stays decryptable. Only reachable while the key is soft-deleted-not-purged;
    recovering an absent/purged key raises.

    Needs the `keys/recover/action` dataAction on the provisioner role, in
    addition to the create/rotate/delete/wrap it already holds.
    """
    tid = str(tenant_id)

    if local_root(tid) is not None:
        raise RuntimeError("Key deletion/recovery is unsupported in the persistent local test adapter")

    if _is_mock():
        entry = _MOCK_KEK_REGISTRY.get(tid)
        if entry is None and (key := mock_kek(tid)) is not None:
            entry = {"key": key, "kek_version": "mock-v1", "deleted": False}
            _MOCK_KEK_REGISTRY[tid] = entry
        if entry is None:
            raise LookupError(f"Cannot recover KEK for tenant {tid} — already purged or never minted")
        entry["deleted"] = False
        logger.info("[MOCK] Recovered tenant KEK for tenant %s", tid)
        return

    from azure.keyvault.keys import KeyClient

    vault_name = str(getattr(settings, "AZURE_KEK_VAULT_NAME", "") or "").strip()
    if not vault_name:
        raise ValueError("AZURE_KEK_VAULT_NAME is not configured")

    vault_url = f"https://{vault_name}.vault.azure.net"
    key_name = f"kek-{tid}"
    client = KeyClient(vault_url=vault_url, credential=_get_provisioner_credential())
    client.begin_recover_deleted_key(key_name).result()
    logger.info("Recovered tenant KEK %s for tenant %s (restored from recovery window)", key_name, tid)


def kek_liveness(tenant_id: str) -> str:
    """Report whether a tenant's KEK is usable, recoverable, or gone.

    Returns exactly one of:
      - ``"live"``        — key exists and is enabled; wrap/unwrap work now.
      - ``"recoverable"`` — key is soft-deleted but still inside the recovery
                            window; `recover_kek` restores it (and its DEK).
      - ``"absent"``      — key is purged or was never minted; any ciphertext
                            wrapped under it is cryptographically unrecoverable.

    Provisioner credential — a read/management op, never a decrypt. Only a
    DEFINITIVE not-found maps to ``"absent"``; every other failure (throttle,
    403, transient network) propagates. That distinction is load-bearing:
    callers act DESTRUCTIVELY on ``"absent"`` (drop the stale DEK rows and
    re-key), and must never do that to a KEK that is merely unreachable.

    Needs `keys/read` (active + deleted) on the provisioner role.
    """
    tid = str(tenant_id)

    if _is_mock():
        entry = _MOCK_KEK_REGISTRY.get(tid)
        if entry is None and (key := mock_kek(tid)) is not None:
            entry = {"key": key, "kek_version": "mock-v1", "deleted": False}
            _MOCK_KEK_REGISTRY[tid] = entry
        if entry is None:
            return "absent"
        return "recoverable" if entry.get("deleted") else "live"

    from azure.core.exceptions import ResourceNotFoundError
    from azure.keyvault.keys import KeyClient

    vault_name = str(getattr(settings, "AZURE_KEK_VAULT_NAME", "") or "").strip()
    if not vault_name:
        raise ValueError("AZURE_KEK_VAULT_NAME is not configured")

    vault_url = f"https://{vault_name}.vault.azure.net"
    key_name = f"kek-{tid}"
    client = KeyClient(vault_url=vault_url, credential=_get_provisioner_credential())
    try:
        client.get_key(key_name)
        return "live"
    except ResourceNotFoundError:
        pass
    try:
        client.get_deleted_key(key_name)
        return "recoverable"
    except ResourceNotFoundError:
        return "absent"


def purge_kek(tenant_id: str) -> None:
    """Irreversibly purge a tenant's soft-deleted KEK — break-glass only.

    This is the T4 shred primitive: once purged, every DEK ever wrapped
    under this KEK becomes permanently unrecoverable (`unwrap_dek` raises
    from this point on, for every epoch that used this key).

    In prod, purge is gated by the `nbhd-kek-breakglass-purge` RBAC role,
    which — unlike the provisioner and broker roles — has NO standing
    assignment; it's JIT/interactive-granted only (az-CLI pre-work,
    CONTINUITY_encryption-phase1.md §1). This function uses the provisioner
    credential as a CODE STAND-IN for that role: the provisioner identity
    does not actually carry `keys/purge/action` in prod, so calling this
    without an active JIT grant 403s at the Azure layer regardless of what
    this code does. Never wire this into an automated/scheduled path.
    """
    tid = str(tenant_id)

    if local_root(tid) is not None:
        raise RuntimeError("Key deletion/recovery is unsupported in the persistent local test adapter")

    if _is_mock():
        _MOCK_KEK_REGISTRY.pop(tid, None)
        logger.info("[MOCK] Purged tenant KEK for tenant %s", tid)
        return

    from azure.keyvault.keys import KeyClient

    vault_name = str(getattr(settings, "AZURE_KEK_VAULT_NAME", "") or "").strip()
    if not vault_name:
        raise ValueError("AZURE_KEK_VAULT_NAME is not configured")

    vault_url = f"https://{vault_name}.vault.azure.net"
    key_name = f"kek-{tid}"
    # Break-glass stand-in — see docstring: prod authorization comes from a
    # JIT role grant on this same identity, not from a different credential.
    client = KeyClient(vault_url=vault_url, credential=_get_provisioner_credential())
    client.purge_deleted_key(key_name)
    logger.info("PURGED tenant KEK %s for tenant %s — IRREVERSIBLE", key_name, tid)


def get_storage_client():
    """Get Azure Storage Management client."""
    if _is_mock():
        return None

    from azure.mgmt.storage import StorageManagementClient

    return StorageManagementClient(_get_provisioner_credential(), settings.AZURE_SUBSCRIPTION_ID)


def create_tenant_file_share(tenant_id: str) -> dict[str, str]:
    """Create an Azure File Share for a tenant's workspace.

    Returns dict with 'share_name' and 'account_name'.
    """
    share_name = f"ws-{str(tenant_id)[:20]}"
    account_name = str(getattr(settings, "AZURE_STORAGE_ACCOUNT_NAME", "") or "").strip()

    if _is_mock():
        logger.info("[MOCK] Created file share %s for tenant %s", share_name, tenant_id)
        return {"share_name": share_name, "account_name": account_name or "mock-storage"}

    if not account_name:
        raise ValueError("AZURE_STORAGE_ACCOUNT_NAME is not configured")

    client = get_storage_client()
    client.file_shares.create(
        resource_group_name=settings.AZURE_RESOURCE_GROUP,
        account_name=account_name,
        share_name=share_name,
        file_share={},
    )
    logger.info("Created file share %s in %s", share_name, account_name)
    return {"share_name": share_name, "account_name": account_name}


def download_config_from_file_share(tenant_id: str) -> bytes | None:
    """Download openclaw.json from the tenant's Azure File Share.

    Returns None if the file doesn't exist (e.g., never provisioned). Used
    by the atomic fleet-bump path to snapshot the prior config before a
    schema-crossing rewrite, so we can best-effort restore it if the
    image push fails. See bump_openclaw_version_for_tenant in services.py.
    """
    share_name = f"ws-{str(tenant_id)[:20]}"

    if _is_mock():
        path = share_path(tenant_id, "openclaw.json")
        if path is not None:
            return path.read_bytes() if path.exists() else None
        logger.info("[MOCK] download_config_from_file_share %s", share_name)
        return None

    account_name = str(getattr(settings, "AZURE_STORAGE_ACCOUNT_NAME", "") or "").strip()
    if not account_name:
        raise ValueError("AZURE_STORAGE_ACCOUNT_NAME is not configured")

    from azure.core.exceptions import ResourceNotFoundError
    from azure.storage.fileshare import ShareFileClient

    from apps.orchestrator.storage_credentials import run_with_key

    def download(account_key):
        file_client = ShareFileClient(
            account_url=f"https://{account_name}.file.core.windows.net",
            share_name=share_name,
            file_path="openclaw.json",
            credential=account_key,
        )
        try:
            return file_client.download_file().readall()
        except ResourceNotFoundError:
            return None

    return run_with_key(tenant_id, download)


# C0 control codepoints to strip from any text written to the file share —
# every control byte except tab (0x09), newline (0x0A), CR (0x0D). A trailing
# NUL run is the signature of the file-share corruption class (see
# upload_config_to_file_share's docstring + the 2026-05-22 incident); NUL is
# never valid in our JSON / markdown anyway, so we strip it anywhere.
_SHARE_TEXT_STRIP = dict.fromkeys((c for c in range(0x20) if c not in (0x09, 0x0A, 0x0D)), None)


def sanitize_share_text(content: str) -> str:
    """Single source of truth for the file-share text-corruption guard.

    Strips NUL bytes + C0 control junk (keeps tab/newline/CR). Every *text*
    write to the SMB share routes through here (via ``_put_share_file``), so a
    partial/padded write — or a corrupted read carried forward by a merge —
    can never persist ``\\x00`` into a config or workspace file. Binary writes
    deliberately bypass this.
    """
    if not content:
        return content
    return content.translate(_SHARE_TEXT_STRIP)


def _upload_with_parent_repair(
    file_client, payload, *, account_url, share_name, file_path, credential, known_dirs=None
) -> None:
    """Upload first, repairing missing parents before exactly one retry."""
    from azure.core.exceptions import ResourceExistsError, ResourceNotFoundError
    from azure.storage.fileshare import ShareDirectoryClient, StorageErrorCode

    try:
        file_client.upload_file(payload, length=len(payload))
    except ResourceNotFoundError as exc:
        if getattr(exc, "error_code", None) != StorageErrorCode.PARENT_NOT_FOUND:
            raise
        parts = file_path.split("/")
        for i in range(1, len(parts)):
            dir_path = "/".join(parts[:i])
            if known_dirs is not None and dir_path in known_dirs:
                continue
            dir_client = ShareDirectoryClient(
                account_url=account_url,
                share_name=share_name,
                directory_path=dir_path,
                credential=credential,
            )
            try:
                dir_client.create_directory()
            except ResourceExistsError as conflict:
                if getattr(conflict, "error_code", None) != StorageErrorCode.RESOURCE_ALREADY_EXISTS:
                    raise
            if known_dirs is not None:
                known_dirs.add(dir_path)
        file_client.upload_file(payload, length=len(payload))


def _put_share_file(
    tenant_id: str,
    file_path: str,
    *,
    text: str | None = None,
    data: bytes | None = None,
    ensure_dirs: bool = True,
    skip_if_exists: bool = False,
) -> None:
    """The single chokepoint for every Azure File Share write.

    Pass ``text=`` for text files (auto-sanitized via ``sanitize_share_text``)
    or ``data=`` for binary (passed through untouched). Consolidates the
    client/auth setup, parent-directory creation, skip-if-exists, and the
    ``upload_file`` create file + upload ranges (no tmp+rename — that race produced the
    2026-05-22 null-byte corruption). Routing all writes through here means the
    text sanitize can never be forgotten by a future writer.
    """
    if (text is None) == (data is None):
        raise ValueError("_put_share_file requires exactly one of text= or data=")

    share_name = f"ws-{str(tenant_id)[:20]}"

    if _is_mock():
        path = share_path(tenant_id, file_path)
        if path is not None:
            if skip_if_exists and path.exists():
                return
            path.parent.mkdir(parents=True, exist_ok=True)
            payload = sanitize_share_text(text).encode() if text is not None else data
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temporary:
                temporary.write(payload)
            try:
                os.replace(temporary.name, path)
            finally:
                if os.path.exists(temporary.name):
                    os.unlink(temporary.name)
        logger.info("[MOCK] Uploaded %s to file share %s", file_path, share_name)
        return

    account_name = str(getattr(settings, "AZURE_STORAGE_ACCOUNT_NAME", "") or "").strip()
    if not account_name:
        raise ValueError("AZURE_STORAGE_ACCOUNT_NAME is not configured")

    from azure.core.exceptions import ResourceNotFoundError
    from azure.storage.fileshare import ShareFileClient

    from apps.orchestrator.storage_credentials import acquire_account_key, run_with_lease

    lease = acquire_account_key(tenant_id)
    account_url = f"https://{account_name}.file.core.windows.net"

    if skip_if_exists:

        def exists(account_key):
            check_client = ShareFileClient(
                account_url=account_url, share_name=share_name, file_path=file_path, credential=account_key
            )
            try:
                check_client.get_file_properties()
            except ResourceNotFoundError:
                return False
            return True

        present, lease = run_with_lease(tenant_id, lease, exists)
        if present:
            logger.info("Skipping upload of %s to file share %s (already exists)", file_path, share_name)
            return

    payload = sanitize_share_text(text).encode("utf-8") if text is not None else data

    def upload(account_key):
        file_client = ShareFileClient(
            account_url=account_url, share_name=share_name, file_path=file_path, credential=account_key
        )
        if ensure_dirs:
            _upload_with_parent_repair(
                file_client,
                payload,
                account_url=account_url,
                share_name=share_name,
                file_path=file_path,
                credential=account_key,
            )
        else:
            file_client.upload_file(payload, length=len(payload))

    run_with_lease(tenant_id, lease, upload)
    logger.info("Uploaded %s (%d bytes) to file share %s", file_path, len(payload), share_name)


# Container-local EmptyDir mounts shadow these share paths, so the runtime never
# reads them; migration undo neither restores nor deletes them.
_UNDO_SKIP_DIRS = frozenset({"agents", "plugin-runtime-deps", "index"})


def _share_clients(tenant_id: str, *, snapshot: str | None = None):
    from azure.storage.fileshare import ShareClient

    from apps.orchestrator.storage_credentials import acquire_account_key

    account_name = str(getattr(settings, "AZURE_STORAGE_ACCOUNT_NAME", "") or "").strip()
    if not account_name:
        raise ValueError("AZURE_STORAGE_ACCOUNT_NAME is not configured")
    lease = acquire_account_key(tenant_id)
    url = f"https://{account_name}.file.core.windows.net"
    share = f"ws-{str(tenant_id)[:20]}"
    return lease, lambda key, snap=snapshot: ShareClient(
        account_url=url, share_name=share, snapshot=snap, credential=key
    )


def snapshot_tenant_share(tenant_id: str) -> str:
    """Point-in-time snapshot of the tenant's workspace share; returns its id."""
    if _is_mock():
        return "mock-snapshot"
    from apps.orchestrator.storage_credentials import run_with_lease

    lease, share = _share_clients(tenant_id)
    snapshot, _ = run_with_lease(tenant_id, lease, lambda key: share(key).create_snapshot()["snapshot"])
    return snapshot


def _walk_share(share_client, path=""):
    """Yield ("dir"|"file", relative_path) for a share, skipping shadowed dirs."""
    directory = share_client.get_directory_client(path) if path else share_client.get_directory_client()
    for item in directory.list_directories_and_files():
        child = f"{path}/{item['name']}" if path else item["name"]
        if not path and item["name"] in _UNDO_SKIP_DIRS:
            continue
        if item["is_directory"]:
            yield "dir", child
            yield from _walk_share(share_client, child)
        else:
            yield "file", child


def restore_tenant_share(tenant_id: str, snapshot: str) -> dict:
    """Mirror a snapshot back onto the live share (migration undo).

    Every snapshot file is rewritten byte-for-byte; files created since the
    snapshot are deleted. Shadowed EmptyDir paths are left alone.
    """
    if _is_mock():
        return {"restored": 0, "deleted": 0}
    from azure.core.exceptions import ResourceExistsError

    from apps.orchestrator.storage_credentials import run_with_lease

    lease, share = _share_clients(tenant_id, snapshot=snapshot)

    def restore(key):
        source, live = share(key), share(key, None)
        wanted = list(_walk_share(source))
        wanted_files = {p for kind, p in wanted if kind == "file"}
        for kind, path in wanted:
            if kind == "dir":
                try:
                    live.get_directory_client(path).create_directory()
                except ResourceExistsError:
                    pass
        for path in sorted(wanted_files):
            payload = source.get_file_client(path).download_file().readall()
            live.get_file_client(path).upload_file(payload, length=len(payload))
        extra = [p for kind, p in _walk_share(live) if kind == "file" and p not in wanted_files]
        for path in extra:
            live.get_file_client(path).delete_file()
        return {"restored": len(wanted_files), "deleted": len(extra)}

    result, _ = run_with_lease(tenant_id, lease, restore)
    return result


def copy_revision(container_name: str, from_revision: str, revision_suffix: str, *, operation_timeout=300) -> None:
    """Redeploy an earlier revision's exact template under a new suffix."""
    if _is_mock():
        return
    client = get_container_client()
    group = settings.AZURE_RESOURCE_GROUP
    source = client.container_apps_revisions.get_revision(group, container_name, from_revision)
    app = client.container_apps.get(group, container_name)
    app.template = source.template
    app.template.revision_suffix = revision_suffix
    client.container_apps.begin_update(group, container_name, app).result(timeout=operation_timeout)


def restart_revision(container_name: str, revision_name: str) -> None:
    """Restart a revision's replicas in place (no new revision)."""
    if _is_mock():
        return
    get_container_client().container_apps_revisions.restart_revision(
        settings.AZURE_RESOURCE_GROUP, container_name, revision_name
    )


def upload_config_to_file_share(tenant_id: str, config_json: str) -> None:
    """Upload openclaw.json to the tenant's Azure File Share.

    Uses a single ``upload_file(data, length=…)`` PUT — the same low-level
    signature every other Azure file-share write in this codebase uses.

    The previous implementation wrote to ``openclaw.json.tmp`` then called
    ``rename_file("openclaw.json", overwrite=True)``. That trick *leaked*
    the ``overwrite=`` kwarg through azure-storage-file-share 12.24+ /
    azure-core 1.39+ / requests 2.32+ into ``requests.Session.request``
    (which doesn't accept it), and concurrent workers competing for the
    same ``.tmp`` file produced ``ResourceNotFoundError`` mid-rename —
    leaving the target file allocated to the expected size but filled
    with null bytes. The 2026-05-22 canary corruption (DB said success,
    file on share was 7531 bytes of ``\\x00``) was this exact race.

    Atomicity wasn't actually preserved by the rename trick either:
    OpenClaw reads ``openclaw.json`` once at container startup, not on
    every turn, so there is no in-flight reader to race. A single
    ``upload_file`` PUT is already atomic at the HTTP layer. If it
    raises, the calling ``update_tenant_config`` propagates the
    exception, which ``apply_single_tenant_config_task`` catches and
    *does not* advance ``config_version`` — so partial-write semantics
    are preserved end-to-end without the rename dance.

    Write-time validation gate (2026-07-05): every config-to-share write —
    provision, ``update_tenant_config``, the hibernation defer path, and the
    fleet-bump restore — funnels through here, so this is the one place to
    guarantee a schema-invalid ``openclaw.json`` can never overwrite a tenant's
    last-good file and brick its gateway on the next boot. On failure we log
    loudly and raise WITHOUT writing, so the existing (good) file on the share
    is preserved.
    """
    _assert_openclaw_config_safe_to_write(tenant_id, config_json)
    _put_share_file(tenant_id, "openclaw.json", text=config_json, ensure_dirs=False)


def _assert_openclaw_config_safe_to_write(tenant_id: str, config_json: str) -> None:
    """Refuse to write an unparseable or schema-invalid ``openclaw.json``.

    The faucet fix for the config-write-validation incident: a config whose
    ``agents.defaults`` block fails OpenClaw's schema (``Invalid input``) makes
    the gateway refuse to start, taking the tenant down until a human notices.
    Validate the Django-owned blocks before the write; on any error keep the
    last-good file on the share and raise so no caller silently advances
    ``config_version``.
    """
    import json

    from apps.orchestrator.config_validator import (
        InvalidTenantConfigError,
        assert_config_writable,
    )

    tid = str(tenant_id)[:8]
    try:
        config = json.loads(config_json)
    except (ValueError, TypeError) as exc:
        logger.error(
            "REFUSING openclaw.json write for tenant %s — content is not valid JSON (%s). "
            "Keeping the last-good config on the share.",
            tid,
            exc,
        )
        raise InvalidTenantConfigError(f"openclaw.json is not valid JSON: {exc}") from exc

    try:
        assert_config_writable(config)
    except InvalidTenantConfigError as exc:
        logger.error(
            "REFUSING schema-invalid openclaw.json write for tenant %s — %s. "
            "Keeping the last-good config on the share so the gateway stays bootable "
            "(config-write-validation gate, 2026-07-05).",
            tid,
            exc,
        )
        raise


def upload_workspace_file(
    tenant_id: str,
    file_path: str,
    content: str,
    *,
    skip_if_exists: bool = False,
) -> None:
    """Upload a workspace file to the tenant's Azure File Share.

    file_path is relative to the workspace root, e.g. 'workspace/AGENTS.md'.

    When ``skip_if_exists`` is True, the upload is a no-op if the file already
    exists on the share. Use this for files the agent owns after first seed
    (SOUL.md, IDENTITY.md) so later config refreshes don't overwrite agent
    edits — this matches the `[ ! -f ]` guards in `runtime/openclaw/entrypoint.sh`.
    """
    _put_share_file(tenant_id, file_path, text=content, ensure_dirs=True, skip_if_exists=skip_if_exists)


def delete_workspace_file(tenant_id: str, file_path: str) -> None:
    """Delete one workspace file if it exists on the tenant's file share."""
    share_name = f"ws-{str(tenant_id)[:20]}"

    if _is_mock():
        path = share_path(tenant_id, file_path)
        if path is not None:
            path.unlink(missing_ok=True)
        logger.info("[MOCK] Deleted %s from file share %s", file_path, share_name)
        return

    account_name = str(getattr(settings, "AZURE_STORAGE_ACCOUNT_NAME", "") or "").strip()
    if not account_name:
        raise ValueError("AZURE_STORAGE_ACCOUNT_NAME is not configured")

    from azure.core.exceptions import ResourceNotFoundError
    from azure.storage.fileshare import ShareFileClient

    from apps.orchestrator.storage_credentials import acquire_account_key, run_with_lease

    lease = acquire_account_key(tenant_id)
    account_url = f"https://{account_name}.file.core.windows.net"

    def client(account_key):
        return ShareFileClient(
            account_url=account_url,
            share_name=share_name,
            file_path=file_path,
            credential=account_key,
        )

    try:
        _, lease = run_with_lease(tenant_id, lease, lambda key: client(key).get_file_properties())
        run_with_lease(tenant_id, lease, lambda key: client(key).delete_file())
    except ResourceNotFoundError:
        logger.debug("Workspace file %s is already absent from file share %s", file_path, share_name)
        return

    logger.info("Deleted %s from file share %s", file_path, share_name)


def upload_workspace_file_binary(tenant_id: str, file_path: str, data: bytes) -> None:
    """Upload a binary file to the tenant's Azure File Share.

    file_path is relative to the workspace root, e.g. 'workspace/media/inbound/photo.jpg'.
    Creates intermediate directories if needed.
    """
    _put_share_file(tenant_id, file_path, data=data, ensure_dirs=True)


def download_workspace_file_binary(tenant_id: str, file_path: str) -> bytes | None:
    """Read a workspace file from the tenant's Azure File Share as RAW BYTES.

    file_path is relative to the workspace root, e.g.
    'workspace/media/inbound/doc_ab12cd34.pdf'. Returns the file's bytes, or
    None if the file does not exist.

    The binary twin of ``download_workspace_file``: that helper decodes UTF-8
    with ``errors="replace"``, which silently corrupts every non-text byte — so
    it can never be used to read back a stored PDF/image. Used by the async PDF
    extraction task (``apps.router.tasks``).
    """
    share_name = f"ws-{str(tenant_id)[:20]}"

    if _is_mock():
        path = share_path(tenant_id, file_path)
        if path is not None:
            return path.read_bytes() if path.exists() else None
        logger.info("[MOCK] Binary download of %s from file share %s", file_path, share_name)
        return None

    account_name = str(getattr(settings, "AZURE_STORAGE_ACCOUNT_NAME", "") or "").strip()
    if not account_name:
        raise ValueError("AZURE_STORAGE_ACCOUNT_NAME is not configured")

    from azure.core.exceptions import ResourceNotFoundError
    from azure.storage.fileshare import ShareFileClient

    from apps.orchestrator.storage_credentials import run_with_key

    def download(account_key):
        file_client = ShareFileClient(
            account_url=f"https://{account_name}.file.core.windows.net",
            share_name=share_name,
            file_path=file_path,
            credential=account_key,
        )
        try:
            return file_client.download_file().readall()
        except ResourceNotFoundError:
            return None

    return run_with_key(tenant_id, download)


def download_workspace_file(tenant_id: str, file_path: str) -> str | None:
    """Read a workspace file from the tenant's Azure File Share.

    file_path is relative to the workspace root, e.g. 'workspace/USER.md'.
    Returns the file's UTF-8 decoded content, or None if the file does not
    exist. Used by workspace_envelope to merge platform-managed regions into
    files that may already contain agent-written content.
    """
    share_name = f"ws-{str(tenant_id)[:20]}"

    if _is_mock():
        path = share_path(tenant_id, file_path)
        if path is not None:
            return path.read_text() if path.exists() else None
        logger.info("[MOCK] Download of %s from file share %s", file_path, share_name)
        return None

    account_name = str(getattr(settings, "AZURE_STORAGE_ACCOUNT_NAME", "") or "").strip()
    if not account_name:
        raise ValueError("AZURE_STORAGE_ACCOUNT_NAME is not configured")

    from azure.core.exceptions import ResourceNotFoundError
    from azure.storage.fileshare import ShareFileClient

    from apps.orchestrator.storage_credentials import run_with_key

    def download(account_key):
        file_client = ShareFileClient(
            account_url=f"https://{account_name}.file.core.windows.net",
            share_name=share_name,
            file_path=file_path,
            credential=account_key,
        )
        try:
            downloader = file_client.download_file()
            data = downloader.readall()
        except ResourceNotFoundError:
            return None
        return data.decode("utf-8", errors="replace")

    return run_with_key(tenant_id, download)


def register_environment_storage(tenant_id: str) -> None:
    """Register a tenant's file share with the Container Apps Environment."""
    if _is_mock():
        logger.info("[MOCK] Registered environment storage for tenant %s", tenant_id)
        return

    from azure.mgmt.appcontainers.models import (
        AzureFileProperties,
        ManagedEnvironmentStorage,
        ManagedEnvironmentStorageProperties,
    )

    account_name = str(getattr(settings, "AZURE_STORAGE_ACCOUNT_NAME", "") or "").strip()
    if not account_name:
        raise ValueError("AZURE_STORAGE_ACCOUNT_NAME is not configured")

    env_id = str(getattr(settings, "AZURE_CONTAINER_ENV_ID", "") or "").strip()
    if not env_id:
        raise ValueError("AZURE_CONTAINER_ENV_ID is not configured")
    env_name = env_id.split("/")[-1]

    storage_name = f"ws-{str(tenant_id)[:20]}"

    from apps.orchestrator.storage_credentials import run_with_key

    def register(account_key):
        container_client = get_container_client()
        container_client.managed_environments_storages.create_or_update(
            resource_group_name=settings.AZURE_RESOURCE_GROUP,
            environment_name=env_name,
            storage_name=storage_name,
            storage_envelope=ManagedEnvironmentStorage(
                properties=ManagedEnvironmentStorageProperties(
                    azure_file=AzureFileProperties(
                        account_name=account_name,
                        account_key=account_key,
                        access_mode="ReadWrite",
                        share_name=storage_name,
                    ),
                ),
            ),
        )

    run_with_key(tenant_id, register)

    logger.info("Registered environment storage %s for tenant %s", storage_name, tenant_id)


def delete_tenant_file_share(tenant_id: str) -> None:
    """Delete a tenant's file share and deregister from the environment."""
    if _is_mock():
        logger.info("[MOCK] Deleted file share for tenant %s", tenant_id)
        return

    storage_name = f"ws-{str(tenant_id)[:20]}"
    account_name = str(getattr(settings, "AZURE_STORAGE_ACCOUNT_NAME", "") or "").strip()
    env_id = str(getattr(settings, "AZURE_CONTAINER_ENV_ID", "") or "").strip()
    env_name = env_id.split("/")[-1] if env_id else ""

    # Deregister from environment first
    if env_name:
        try:
            container_client = get_container_client()
            container_client.managed_environments_storages.delete(
                resource_group_name=settings.AZURE_RESOURCE_GROUP,
                environment_name=env_name,
                storage_name=storage_name,
            )
        except Exception:
            logger.exception("Failed to deregister storage %s from environment", storage_name)

    # Delete the file share
    if account_name:
        try:
            storage_client = get_storage_client()
            storage_client.file_shares.delete(
                resource_group_name=settings.AZURE_RESOURCE_GROUP,
                account_name=account_name,
                share_name=storage_name,
            )
        except Exception:
            logger.exception("Failed to delete file share %s", storage_name)


def delete_managed_identity(tenant_id: str) -> None:
    """Delete a tenant's Managed Identity."""
    if _is_mock():
        logger.info("[MOCK] Deleted managed identity for tenant %s", tenant_id)
        return

    client = get_identity_client()
    try:
        client.user_assigned_identities.delete(
            resource_group_name=settings.AZURE_RESOURCE_GROUP,
            resource_name=f"mi-nbhd-{str(tenant_id)[:20]}",
        )
    except Exception:
        logger.exception("Failed to delete managed identity for %s", tenant_id)


def create_container_app(
    tenant_id: str,
    container_name: str,
    config_json: str,
    identity_id: str,
    identity_client_id: str,
    workspace_env: dict[str, str] | None = None,
    internal_api_key_kv_secret_name: str | None = None,
    internal_api_key_plain_value: str | None = None,
    openrouter_kv_secret_name: str | None = None,
) -> dict[str, str]:
    """Create an Azure Container App for an OpenClaw instance.

    `internal_api_key_kv_secret_name` overrides the Key Vault secret name
    that backs the container's `NBHD_INTERNAL_API_KEY` env var. New tenants
    (Phase 1b, 2026-05-12) pass a per-tenant `tenant-<uuid>-internal-key`
    so a compromised container's key can only authenticate as that tenant.
    Defaults to the legacy shared secret (`AZURE_KV_SECRET_NBHD_INTERNAL_
    API_KEY`) so existing tests and ops paths continue to work during the
    fleet migration.

    Returns dict with 'name' and 'fqdn'.
    """
    if _is_mock():
        fqdn = f"{container_name}.internal.azurecontainerapps.io"
        logger.info("[MOCK] Created container %s at %s", container_name, fqdn)
        return {"name": container_name, "fqdn": fqdn}

    internal_kv_secret = internal_api_key_kv_secret_name or settings.AZURE_KV_SECRET_NBHD_INTERNAL_API_KEY
    internal_plain = (
        internal_api_key_plain_value if internal_api_key_plain_value is not None else settings.NBHD_INTERNAL_API_KEY
    )
    # PR #1.6: per-tenant OR sub-key support. When the caller passes a
    # per-tenant KV secret name we use that; otherwise fall back to the
    # shared platform key. The container's secret-ref name
    # ("openrouter-key") and env var name ("OPENROUTER_API_KEY") stay
    # constant — only the KV binding changes.
    openrouter_kv_secret = openrouter_kv_secret_name or settings.AZURE_KV_SECRET_OPENROUTER_API_KEY

    client = get_container_client()
    secrets = [
        _build_container_secret(
            "nbhd-internal-api-key",
            plain_value=internal_plain,
            key_vault_secret_name=internal_kv_secret,
            identity_id=identity_id,
        ),
        _build_container_secret(
            "brave-key",
            plain_value=settings.BRAVE_API_KEY,
            key_vault_secret_name=settings.AZURE_KV_SECRET_BRAVE_API_KEY,
            identity_id=identity_id,
        ),
        _build_container_secret(
            "openrouter-key",
            plain_value=settings.OPENROUTER_API_KEY,
            key_vault_secret_name=openrouter_kv_secret,
            identity_id=identity_id,
        ),
    ]

    container_app: dict[str, Any] = {
        "location": settings.AZURE_LOCATION,
        "managed_environment_id": settings.AZURE_CONTAINER_ENV_ID,
        "identity": {
            "type": "UserAssigned",
            "user_assigned_identities": {identity_id: {}},
        },
        "properties": {
            "configuration": {
                "registries": [
                    {
                        "server": settings.AZURE_ACR_SERVER,
                        "identity": identity_id,
                    },
                ],
                "ingress": {
                    "external": False,
                    "targetPort": 8080,
                    "transport": "http",
                },
                "secrets": secrets,
            },
            "template": {
                "containers": [
                    {
                        "name": "openclaw",
                        # Pin to the fleet's current image tag (CI sets the
                        # OPENCLAW_IMAGE_TAG env var to a concrete SHA tag after
                        # every deploy). ``:latest`` is NEVER pushed to ACR, so
                        # hardcoding it here made every fresh container-create
                        # fail with MANIFEST_UNKNOWN — a silent fleet-wide
                        # new-tenant provisioning outage. Every other provision
                        # path (tasks.py / services.py / hibernation.py) already
                        # uses settings.OPENCLAW_IMAGE_TAG; this was the lone gap.
                        "image": f"{settings.AZURE_ACR_SERVER}/nbhd-openclaw:{settings.OPENCLAW_IMAGE_TAG}",
                        "resources": {"cpu": 0.5, "memory": "1.0Gi"},
                        # Gateway reachability affects readiness, not liveness:
                        # transient listener outages must drain traffic without
                        # creating a restart loop. Startup + liveness are plain
                        # TCP checks on the proxy port with a boot budget long
                        # enough for a slow first boot.
                        "probes": _gateway_probe_payloads(),
                        "env": [
                            {"name": "NBHD_INTERNAL_API_KEY", "secretRef": "nbhd-internal-api-key"},
                            {"name": "OPENCLAW_GATEWAY_TOKEN", "secretRef": "nbhd-internal-api-key"},
                            {"name": "BRAVE_API_KEY", "secretRef": "brave-key"},
                            {"name": "OPENROUTER_API_KEY", "secretRef": "openrouter-key"},
                            {"name": "NBHD_TENANT_ID", "value": str(tenant_id)},
                            {"name": "NBHD_API_BASE_URL", "value": settings.API_BASE_URL},
                            {"name": "OPENCLAW_CONFIG_JSON", "value": config_json},
                            {"name": "AZURE_CLIENT_ID", "value": identity_client_id},
                            # NODE_OPTIONS must be set explicitly here because
                            # Container Apps caches Dockerfile ENV on first
                            # provisioning and never re-reads it on image
                            # updates. Keep this value in sync with the
                            # `Dockerfile.openclaw` ENV NODE_OPTIONS — if a
                            # new --require is added there, mirror it here.
                            #
                            # Note: `apply_single_tenant_config_task` and
                            # `update_container_image` do NOT rewrite env
                            # vars, so changes here only affect newly
                            # provisioned tenants. Existing tenants need a
                            # one-shot ops update if you change this.
                            #
                            # --require shims:
                            #   suppress-chmod-eperm.js → swallows chmod EPERM
                            #     on root-owned Azure volume mounts (essential
                            #     for cron firing in 2026.5.7+).
                            #   redact-stdout.js → wraps process.{stdout,
                            #     stderr}.write to mask tenant content
                            #     before it ships to shared Log Analytics.
                            {
                                "name": "NODE_OPTIONS",
                                "value": (
                                    "--max-old-space-size=512 "
                                    "--dns-result-order=ipv4first "
                                    "--no-network-family-autoselection "
                                    "--require /opt/nbhd/suppress-chmod-eperm.js "
                                    "--require /opt/nbhd/redact-stdout.js"
                                ),
                            },
                            # Disable mDNS/bonjour — useless on Container Apps
                            # and causes intermittent CIAO ANNOUNCEMENT CANCELLED
                            # crashes on startup.
                            {"name": "OPENCLAW_DISABLE_BONJOUR", "value": "1"},
                            # OpenClaw 2026.9.4 relocated ALL runtime state (the
                            # state/flows/tasks/plugin-state SQLite DBs, locks,
                            # caches, tmp) under resolveStateDir(), and now reads
                            # those SQLite files through a read-only snapshot
                            # *worker* subprocess. That snapshot/read fails on the
                            # Azure Files (SMB) share — "SQLite read-only worker
                            # returned invalid JSON" → the gateway refuses to boot
                            # (confirmed 2026-09-16 on the demo-tenant canary). The
                            # default stateDir is $HOME/.openclaw, i.e. the share.
                            # Fix: point stateDir at a local EmptyDir (``oc-state``
                            # volume below) so every SQLite lands off SMB, and PIN
                            # config + workspace back to the share EXPLICITLY —
                            # moving stateDir alone silently drags the workspace
                            # (AGENTS.md/SOUL.md/IDENTITY.md/memory) onto ephemeral
                            # disk (9.4 workspace default is $stateDir/workspace
                            # unless OPENCLAW_WORKSPACE_DIR is set; OPENCLAW_CONFIG_PATH
                            # wins unconditionally). XDG_CACHE_HOME keeps the
                            # snapshot staging root on the same local mount instead
                            # of a HOME-derived path. All four are identical across
                            # tenants, so they live in this static list (not
                            # workspace_env). NOTE: like NODE_OPTIONS above, changes
                            # here only reach NEWLY provisioned tenants — existing
                            # tenants need the one-shot ``ensure_oc_state_dir_mount``
                            # retrofit (env vars + volume + mount).
                            {"name": "OPENCLAW_STATE_DIR", "value": "/home/node/oc-state"},
                            {"name": "OPENCLAW_CONFIG_PATH", "value": "/home/node/.openclaw/openclaw.json"},
                            {"name": "OPENCLAW_WORKSPACE_DIR", "value": "/home/node/.openclaw/workspace"},
                            {"name": "XDG_CACHE_HOME", "value": "/home/node/oc-state/cache"},
                            *[{"name": k, "value": v} for k, v in (workspace_env or {}).items()],
                        ],
                        "volumeMounts": [
                            {"volumeName": "workspace", "mountPath": "/home/node/.openclaw"},
                            {"volumeName": "sessions-scratch", "mountPath": "/home/node/.openclaw/agents"},
                            # OpenClaw's bundled-channel installer copies files
                            # with modes Azure File Share/SMB doesn't support
                            # (EPERM on `.buildstamp` copy) and leaves a stale
                            # lock dir that wedges across container restarts.
                            # Shadowing this path with EmptyDir keeps the
                            # install on ephemeral local storage.
                            {
                                "volumeName": "plugin-runtime-deps",
                                "mountPath": "/home/node/.openclaw/plugin-runtime-deps",
                            },
                            # OpenClaw memory-core's SQLite FTS5 index. The
                            # truth lives in MEMORY.md + memory/*.md on the
                            # workspace share (line-based, SMB-safe). The
                            # index is a rebuild-on-startup cache — put it
                            # on local ephemeral storage so a container kill
                            # mid-write can't corrupt the file (the SMB +
                            # SQLite bug behind PR #525). The mount is
                            # always present; whether OpenClaw actually
                            # writes here is gated by per-tenant
                            # ``experimental_memory_core_enabled`` (see
                            # ``_build_memory_search_config``).
                            {
                                "volumeName": "index-cache",
                                "mountPath": "/home/node/.openclaw/index",
                            },
                            # OpenClaw 2026.9.4 state tree (all SQLite + locks +
                            # caches) — kept OFF the SMB share on local ephemeral
                            # storage via OPENCLAW_STATE_DIR (see the env block
                            # above). 9.4's read-only SQLite snapshot worker can't
                            # operate on SMB, so the gateway won't boot with state
                            # on the share. Wiped on restart, which is fine: the
                            # durable truth (config + workspace/memory) stays on
                            # the share, crons re-seed from Postgres, transcripts
                            # live in Postgres.
                            {
                                "volumeName": "oc-state",
                                "mountPath": "/home/node/oc-state",
                            },
                        ],
                    },
                ],
                "volumes": [
                    {
                        "name": "workspace",
                        "storageType": "AzureFile",
                        "storageName": f"ws-{str(tenant_id)[:20]}",
                        # Mount the share owned by node at 0o700 so OpenClaw
                        # 2026.9.4's fs-safe directory-mode verification passes
                        # (see _WORKSPACE_MOUNT_OPTIONS).
                        "mountOptions": _WORKSPACE_MOUNT_OPTIONS,
                    },
                    {
                        "name": "sessions-scratch",
                        "storageType": "EmptyDir",
                    },
                    {
                        "name": "plugin-runtime-deps",
                        "storageType": "EmptyDir",
                    },
                    {
                        "name": "index-cache",
                        "storageType": "EmptyDir",
                    },
                    {
                        "name": "oc-state",
                        "storageType": "EmptyDir",
                    },
                ],
                "scale": {
                    "minReplicas": 1,
                    "maxReplicas": 1,
                    "rules": [
                        {"name": "http-trigger", "http": {"metadata": {"concurrentRequests": "1"}}},
                    ],
                },
            },
        },
    }

    result = client.container_apps.begin_create_or_update(
        settings.AZURE_RESOURCE_GROUP,
        container_name,
        container_app,
    ).result()

    # SDK v4 flattens the model — try direct attributes first, then nested .properties
    try:
        fqdn = result.configuration.ingress.fqdn
    except AttributeError:
        fqdn = ""
    return {"name": container_name, "fqdn": fqdn}


def update_container_internal_api_key_secret(
    container_name: str,
    identity_id: str,
    kv_secret_name: str,
) -> None:
    """Rebind the `nbhd-internal-api-key` secret to a new Key Vault entry.

    Used by Phase 1c fleet migration to point an existing tenant container
    at its per-tenant `tenant-<uuid>-internal-key` instead of the shared
    global `nbhd-internal-api-key`. Forces a new revision (via
    revision_suffix bump) so Container Apps re-fetches the KV value —
    a plain restart would keep the cached old value.
    """
    if _is_mock():
        logger.info("[MOCK] Updated nbhd-internal-api-key secret for %s -> %s", container_name, kv_secret_name)
        return

    client = get_container_client()
    app = client.container_apps.get(
        settings.AZURE_RESOURCE_GROUP,
        container_name,
    )

    # Replace the `nbhd-internal-api-key` secret entry with one bound to
    # the per-tenant KV secret. Keep all other secrets untouched.
    secrets = [s for s in (app.configuration.secrets or []) if _entry_name(s) != "nbhd-internal-api-key"]
    secrets.append(
        _build_container_secret(
            "nbhd-internal-api-key",
            plain_value="",
            key_vault_secret_name=kv_secret_name,
            identity_id=identity_id,
        )
    )
    app.configuration.secrets = secrets

    import hashlib
    import time

    # Force a new revision so the KV value is re-fetched (a no-op spec
    # change otherwise leaves the cached old value in place).
    app.template.revision_suffix = f"i{hashlib.sha256(f'iak-{int(time.time_ns())}'.encode()).hexdigest()[:6]}"

    client.container_apps.begin_create_or_update(
        settings.AZURE_RESOURCE_GROUP,
        container_name,
        app,
    ).result()
    logger.info(
        "Updated nbhd-internal-api-key secret for %s -> %s (revision_suffix=%s)",
        container_name,
        kv_secret_name,
        app.template.revision_suffix,
    )


def update_container_openrouter_key_secret(
    container_name: str,
    identity_id: str,
    kv_secret_name: str,
) -> None:
    """Rebind the `openrouter-key` secret to a different Key Vault entry.

    PR #1.6 backfill: an existing tenant container references the shared
    ``openrouter-api-key`` secret by default; once the backfill command
    has created the tenant's own OR sub-key and written it to KV at
    ``<key_vault_prefix>-openrouter-key``, this helper rebinds the
    container's ``openrouter-key`` ref to that per-tenant entry. Forces a
    new revision so Container Apps re-fetches the KV value — a plain
    restart would keep the cached old binding.

    Mirrors ``update_container_internal_api_key_secret`` (the Phase 1c
    pattern from 2026-05-12). Idempotent at the Azure layer; safe to call
    repeatedly with the same kv_secret_name.
    """
    if _is_mock():
        logger.info("[MOCK] Updated openrouter-key secret for %s -> %s", container_name, kv_secret_name)
        return

    client = get_container_client()
    app = client.container_apps.get(
        settings.AZURE_RESOURCE_GROUP,
        container_name,
    )

    secrets = [s for s in (app.configuration.secrets or []) if _entry_name(s) != "openrouter-key"]
    secrets.append(
        _build_container_secret(
            "openrouter-key",
            plain_value="",
            key_vault_secret_name=kv_secret_name,
            identity_id=identity_id,
        )
    )
    app.configuration.secrets = secrets

    import hashlib
    import time

    app.template.revision_suffix = f"o{hashlib.sha256(f'ork-{int(time.time_ns())}'.encode()).hexdigest()[:6]}"

    client.container_apps.begin_create_or_update(
        settings.AZURE_RESOURCE_GROUP,
        container_name,
        app,
    ).result()
    logger.info(
        "Updated openrouter-key secret for %s -> %s (revision_suffix=%s)",
        container_name,
        kv_secret_name,
        app.template.revision_suffix,
    )


def update_container_env_var(
    container_name: str,
    env_name: str,
    env_value: str,
) -> None:
    """Update a single environment variable on an existing Container App."""
    if _is_mock():
        logger.info("[MOCK] Updated %s on %s", env_name, container_name)
        return

    client = get_container_client()
    app = client.container_apps.get(
        settings.AZURE_RESOURCE_GROUP,
        container_name,
    )

    for container in app.template.containers:
        env_list = container.env or []
        for env_entry in env_list:
            if env_entry.name == env_name:
                env_entry.value = env_value
                break
        else:
            env_list.append({"name": env_name, "value": env_value})
        container.env = env_list

    client.container_apps.begin_create_or_update(
        settings.AZURE_RESOURCE_GROUP,
        container_name,
        app,
    ).result()
    logger.info("Updated env var %s on container %s", env_name, container_name)


def restart_container_app(container_name: str) -> None:
    """Restart the active revision of a Container App."""
    if _is_mock():
        logger.info("[MOCK] Restarted container %s", container_name)
        return

    client = get_container_client()

    app = client.container_apps.get(
        settings.AZURE_RESOURCE_GROUP,
        container_name,
    )

    import hashlib
    import time

    template = app.template
    # Use a short, deterministic restart suffix so revision DNS labels stay < 64 chars.
    template.revision_suffix = f"r{hashlib.sha256(f'{int(time.time())}'.encode()).hexdigest()[:6]}"

    client.container_apps.begin_create_or_update(
        settings.AZURE_RESOURCE_GROUP,
        container_name,
        app,
    ).result()
    logger.info("Restarted container app %s", container_name)


def _entry_name(entry: Any) -> str | None:
    """Extract `.name` from a Container Apps SDK Secret/EnvVar typed
    object or a plain dict (we mix both in our spec lists)."""
    if isinstance(entry, dict):
        return entry.get("name")
    return getattr(entry, "name", None)


PLATFORM_PROVIDER_SECRET_NAMES = frozenset({"anthropic-key", "openai-key"})
PLATFORM_PROVIDER_ENV_NAMES = frozenset({"ANTHROPIC_API_KEY", "OPENAI_API_KEY"})


def scrub_platform_provider_bindings(app: Any) -> bool:
    """Remove legacy platform OpenAI/Anthropic bindings from an app spec.

    Returns ``True`` when the spec changed, otherwise ``False``. The caller
    owns persistence so dry-run fleet operations can inspect without writing.
    """
    current_secrets = list(app.configuration.secrets or [])
    retained_secrets = [
        secret for secret in current_secrets if _entry_name(secret) not in PLATFORM_PROVIDER_SECRET_NAMES
    ]
    changed = len(retained_secrets) != len(current_secrets)
    app.configuration.secrets = retained_secrets

    for container in app.template.containers:
        if container.name != "openclaw":
            continue
        current_env = list(container.env or [])
        retained_env = [env for env in current_env if _entry_name(env) not in PLATFORM_PROVIDER_ENV_NAMES]
        if len(retained_env) != len(current_env):
            changed = True
        container.env = retained_env
        break

    return changed


def force_new_container_revision(app: Any, reason: str) -> None:
    """Set a unique, Container Apps-safe revision suffix on an app spec."""
    import hashlib
    import time

    seed = f"{reason}-{time.time_ns()}"
    app.template.revision_suffix = f"b{hashlib.sha256(seed.encode()).hexdigest()[:6]}"


def apply_byo_credentials_to_container(tenant: Any) -> None:
    """Reconcile the tenant container's BYO secret + env bindings, then
    create a new revision so the Container Apps runtime picks up any
    changed Key Vault references.

    Per microsoft/azure-container-apps#856 a plain restart keeps cached
    KV values; only revision creation triggers a re-fetch. Each call
    here mutates `template.revision_suffix` (causing a new revision)
    even when the cred state hasn't changed — that's intentional: the
    user just pasted/disconnected and expects the change to take effect.

    Phase 1 reconciliation, for Anthropic CLI subscription only:
      - Active cred → add `CLAUDE_CODE_OAUTH_TOKEN` env (KV-backed).
      - No active cred → remove `CLAUDE_CODE_OAUTH_TOKEN`.
      - Always scrub legacy OpenAI/Anthropic platform secret and env bindings.

    Idempotent — safe to call repeatedly. No-op for tenants without a
    container_id.
    """
    if _is_mock():
        logger.info("[MOCK] Applied BYO credentials for tenant=%s", tenant.id)
        return

    if not tenant.container_id:
        logger.warning(
            "apply_byo_credentials_to_container skipped: tenant=%s has no container_id",
            tenant.id,
        )
        return

    # Late import to avoid circular import (byo_models -> orchestrator).
    from apps.byo_models.models import BYOCredential

    cred = (
        tenant.byo_credentials.filter(
            provider=BYOCredential.Provider.ANTHROPIC,
            mode=BYOCredential.Mode.CLI_SUBSCRIPTION,
        )
        .exclude(status=BYOCredential.Status.ERROR)
        .first()
    )

    client = get_container_client()
    app = client.container_apps.get(
        settings.AZURE_RESOURCE_GROUP,
        tenant.container_id,
    )

    BYO_SECRET = "claude-code-oauth-token"
    BYO_ENV = "CLAUDE_CODE_OAUTH_TOKEN"

    scrub_platform_provider_bindings(app)

    # Reconcile the BYO secret, then optionally re-add the tenant credential.
    secrets = [secret for secret in (app.configuration.secrets or []) if _entry_name(secret) != BYO_SECRET]
    if cred:
        secrets.append(
            _build_container_secret(
                BYO_SECRET,
                plain_value="",
                key_vault_secret_name=cred.key_vault_secret_name,
                identity_id=tenant.managed_identity_id,
            )
        )
    app.configuration.secrets = secrets

    # Reconcile env on the openclaw container.
    for container in app.template.containers:
        if container.name != "openclaw":
            continue
        env_list = [env for env in (container.env or []) if _entry_name(env) != BYO_ENV]
        if cred:
            env_list.append({"name": BYO_ENV, "secretRef": BYO_SECRET})
        container.env = env_list
        break

    force_new_container_revision(app, "byo")

    client.container_apps.begin_create_or_update(
        settings.AZURE_RESOURCE_GROUP,
        tenant.container_id,
        app,
    ).result()
    logger.info(
        "Applied BYO credentials for tenant=%s container=%s (cli_active=%s)",
        tenant.id,
        tenant.container_id,
        cred is not None,
    )


def site_editor_kv_secret_name(tenant: Any) -> str:
    """Return the canonical Key Vault secret name for a tenant's site token."""
    if not tenant.key_vault_prefix:
        raise ValueError(f"Tenant {tenant.id} has no key_vault_prefix")
    return f"{tenant.key_vault_prefix}-github-site-token"


def ensure_site_editor_secret(tenant: Any, *, enabled: bool, force_revision: bool = False) -> bool:
    """Reconcile the Kiho site-editor Key Vault reference and env binding.

    A changed template creates a new Container Apps revision. Callers that
    just wrote a new value at the same Key Vault name may pass
    ``force_revision=True`` to activate that rotation even when the binding
    shape is already correct. The token value never enters this function.

    Returns ``True`` only when a new revision was persisted.
    """
    if _is_mock():
        logger.info("[MOCK] Reconciled site-editor secret for tenant=%s enabled=%s", tenant.id, enabled)
        return False

    if not tenant.container_id:
        raise ValueError(f"Tenant {tenant.id} has no container_id")
    if enabled and not tenant.managed_identity_id:
        raise ValueError(f"Tenant {tenant.id} has no managed_identity_id")

    client = get_container_client()
    app = client.container_apps.get(settings.AZURE_RESOURCE_GROUP, tenant.container_id)
    openclaw = next((container for container in app.template.containers if container.name == "openclaw"), None)
    if openclaw is None:
        raise ValueError(f"Container {tenant.container_id} has no openclaw container")

    secret_name = "github-site-token"
    env_name = "NBHD_SITE_GITHUB_TOKEN"
    kv_secret_name = site_editor_kv_secret_name(tenant) if enabled else ""

    def field(entry: Any, *names: str) -> Any:
        for name in names:
            if isinstance(entry, dict) and name in entry:
                return entry[name]
            value = getattr(entry, name, None)
            if value is not None:
                return value
        return None

    secrets = list(app.configuration.secrets or [])
    existing_secret = next((entry for entry in secrets if _entry_name(entry) == secret_name), None)
    env_list = list(openclaw.env or [])
    existing_env = next((entry for entry in env_list if _entry_name(entry) == env_name), None)
    changed = False

    if enabled:
        desired_secret = _build_container_secret(
            secret_name,
            plain_value="",
            key_vault_secret_name=kv_secret_name,
            identity_id=tenant.managed_identity_id,
        )

        def desired_field_matches(key: str, value: Any) -> bool:
            actual = field(existing_secret, key, {"keyVaultUrl": "key_vault_url"}.get(key, key))
            if key in ("identity", "keyVaultUrl"):
                return str(actual).lower() == str(value).lower()
            return actual == value

        secret_matches = existing_secret is not None and all(
            desired_field_matches(key, value) for key, value in desired_secret.items()
        )
        if not secret_matches:
            app.configuration.secrets = [entry for entry in secrets if _entry_name(entry) != secret_name] + [
                desired_secret
            ]
            changed = True
        env_matches = (
            existing_env is not None
            and field(existing_env, "secretRef", "secret_ref") == secret_name
            and field(existing_env, "value") in (None, "")
        )
        if not env_matches:
            openclaw.env = [entry for entry in env_list if _entry_name(entry) != env_name] + [
                {"name": env_name, "secretRef": secret_name}
            ]
            changed = True
    else:
        filtered_secrets = [entry for entry in secrets if _entry_name(entry) != secret_name]
        filtered_env = [entry for entry in env_list if _entry_name(entry) != env_name]
        if len(filtered_secrets) != len(secrets):
            app.configuration.secrets = filtered_secrets
            changed = True
        if len(filtered_env) != len(env_list):
            openclaw.env = filtered_env
            changed = True

    if not changed and not force_revision:
        return False

    import hashlib
    import time

    app.template.revision_suffix = f"s{hashlib.sha256(f'site-{int(time.time_ns())}'.encode()).hexdigest()[:6]}"
    client.container_apps.begin_create_or_update(
        settings.AZURE_RESOURCE_GROUP,
        tenant.container_id,
        app,
    ).result()
    logger.info(
        "Reconciled site-editor secret for tenant=%s container=%s enabled=%s",
        tenant.id,
        tenant.container_id,
        enabled,
    )
    return True


_PLUGIN_RUNTIME_DEPS_VOLUME = "plugin-runtime-deps"
_PLUGIN_RUNTIME_DEPS_PATH = "/home/node/.openclaw/plugin-runtime-deps"

# OpenClaw memory-core's SQLite FTS5 index. Markdown lives on the share
# (line-based, SMB-safe); the index is a rebuild-on-startup cache so it
# belongs on local ephemeral storage. See ``_build_memory_search_config``
# in config_generator for the corresponding openclaw.json shape.
_INDEX_CACHE_VOLUME = "index-cache"
_INDEX_CACHE_PATH = "/home/node/.openclaw/index"

# OpenClaw 2026.9.4 runtime-state tree (all SQLite + locks + caches). 9.4 reads
# its state SQLite via a read-only snapshot worker that fails on the SMB share
# ("SQLite read-only worker returned invalid JSON" → gateway won't boot). Keep
# the whole stateDir on local ephemeral storage via OPENCLAW_STATE_DIR, and pin
# config + workspace back to the share so the user's memory is NOT dragged onto
# ephemeral disk. Kept in sync with the static env + volume block in the
# provisioning template above. Mirror any change in both places.
_OC_STATE_VOLUME = "oc-state"
_OC_STATE_PATH = "/home/node/oc-state"
_OC_STATE_ENV = {
    "OPENCLAW_STATE_DIR": "/home/node/oc-state",
    "OPENCLAW_CONFIG_PATH": "/home/node/.openclaw/openclaw.json",
    "OPENCLAW_WORKSPACE_DIR": "/home/node/.openclaw/workspace",
    "XDG_CACHE_HOME": "/home/node/oc-state/cache",
}

# OpenClaw 2026.9.4's fs-safe layer verifies that directories it touches are
# owned by the node user (uid 1000) and carry mode 0o700, and throws
# "FsSafeError: directory final mode could not be verified" otherwise. By
# default the AzureFile (SMB) share mounts ROOT-owned at 0o755, so even the
# share ROOT (parent of openclaw.json / its lock) fails the check and the
# node user cannot chmod it (EPERM). umask 077 only fixes dirs we create, not
# the mount root. These CIFS mount options mount the share owned by node at
# 0o700 dirs / 0o600 files so fs-safe passes without any chmod. nobrl (SMB has
# no byte-range locks), mfsymlinks (symlink emulation), cache=none + serverino
# for lock-file consistency. Django writes the share via the Files REST API,
# unaffected by these mount-time options.
_WORKSPACE_VOLUME = "workspace"
_WORKSPACE_MOUNT_OPTIONS = "uid=1000,gid=1000,dir_mode=0700,file_mode=0600,mfsymlinks,nobrl,cache=none,serverino"


def _ensure_empty_dir_mount_in_template(app, volume_name: str, mount_path: str) -> bool:
    """Mutate a Container App template in place to include an EmptyDir
    volume + mount on the ``openclaw`` container.

    Idempotent — returns True if the template was modified, False if both
    the volume and mount were already present. Caller is responsible for
    persisting the change.

    Single helper for every ephemeral-storage shadow we've needed so far
    (plugin-runtime-deps to dodge SMB chmod-EPERM, index-cache to keep
    SQLite off SMB). The shape is the same; only the names differ.
    """
    from azure.mgmt.appcontainers.models import Volume, VolumeMount

    template = app.template
    volumes = list(template.volumes or [])
    volume_names = {v.name for v in volumes}

    modified = False

    if volume_name not in volume_names:
        volumes.append(Volume(name=volume_name, storage_type="EmptyDir"))
        template.volumes = volumes
        modified = True

    for container in template.containers:
        if container.name != "openclaw":
            continue
        mounts = list(container.volume_mounts or [])
        if not any(m.volume_name == volume_name for m in mounts):
            mounts.append(VolumeMount(volume_name=volume_name, mount_path=mount_path))
            container.volume_mounts = mounts
            modified = True
        break

    return modified


def _ensure_plugin_runtime_deps_in_template(app) -> bool:
    """Mutate a Container App template in place to include the
    plugin-runtime-deps EmptyDir mount on the openclaw container.
    """
    return _ensure_empty_dir_mount_in_template(app, _PLUGIN_RUNTIME_DEPS_VOLUME, _PLUGIN_RUNTIME_DEPS_PATH)


def _ensure_index_cache_in_template(app) -> bool:
    """Mutate a Container App template in place to include the
    index-cache EmptyDir mount on the openclaw container.
    """
    return _ensure_empty_dir_mount_in_template(app, _INDEX_CACHE_VOLUME, _INDEX_CACHE_PATH)


def _ensure_container_env_in_template(app, env: dict[str, str]) -> bool:
    """Upsert env vars onto the ``openclaw`` container in a template, in place.

    Idempotent — returns True if any value was added or changed, False if
    every requested name already had the requested value. Existing env vars
    not in ``env`` are left untouched. Caller persists the change.
    """
    from azure.mgmt.appcontainers.models import EnvironmentVar

    modified = False
    for container in app.template.containers:
        if container.name != "openclaw":
            continue
        current = list(container.env or [])
        by_name = {e.name: e for e in current}
        for name, value in env.items():
            existing = by_name.get(name)
            if existing is None:
                current.append(EnvironmentVar(name=name, value=value))
                modified = True
            elif existing.value != value:
                existing.value = value
                modified = True
        container.env = current
        break
    return modified


def _ensure_workspace_mount_options_in_template(app) -> bool:
    """Set the node-owned 0o700 CIFS mount options on the ``workspace``
    AzureFile volume so OpenClaw 2026.9.4's fs-safe directory-mode check
    passes. Idempotent; returns True if changed.
    """
    modified = False
    for volume in app.template.volumes or []:
        if volume.name == _WORKSPACE_VOLUME and getattr(volume, "storage_type", None) == "AzureFile":
            if getattr(volume, "mount_options", None) != _WORKSPACE_MOUNT_OPTIONS:
                volume.mount_options = _WORKSPACE_MOUNT_OPTIONS
                modified = True
            break
    return modified


def _ensure_oc_state_dir_in_template(app) -> bool:
    """Mutate a Container App template in place for the OpenClaw 2026.9.4
    storage readiness: the node-owned workspace mount options, the ``oc-state``
    EmptyDir volume + mount, AND the four env vars that point stateDir at it
    while pinning config + workspace to the share. Returns True if anything
    changed.
    """
    opts_changed = _ensure_workspace_mount_options_in_template(app)
    mount_changed = _ensure_empty_dir_mount_in_template(app, _OC_STATE_VOLUME, _OC_STATE_PATH)
    env_changed = _ensure_container_env_in_template(app, _OC_STATE_ENV)
    return opts_changed or mount_changed or env_changed


def ensure_oc_state_dir_mount(container_name: str) -> bool:
    """Idempotently retrofit the OpenClaw 2026.9.4 state relocation onto an
    existing Container App (env vars + ``oc-state`` EmptyDir volume + mount).

    New tenants get this from the provisioning template; existing tenants
    (env vars are NOT rewritten by image/config bumps) need this one-shot.
    Returns True if a new revision was created, False if already present.
    """
    if _is_mock():
        logger.info("[MOCK] Ensured oc-state dir mount + env on %s", container_name)
        return False

    client = get_container_client()
    app = client.container_apps.get(
        settings.AZURE_RESOURCE_GROUP,
        container_name,
    )

    if not _ensure_oc_state_dir_in_template(app):
        return False

    client.container_apps.begin_create_or_update(
        settings.AZURE_RESOURCE_GROUP,
        container_name,
        app,
    ).result()
    logger.info("Retrofitted oc-state dir mount + env onto %s", container_name)
    return True


def _gateway_probe_payloads() -> list[dict[str, Any]]:
    """Return every probe the orchestrator owns on the openclaw container."""
    return [_gateway_readiness_probe_payload(), *_gateway_tcp_probe_payloads()]


def _ensure_gateway_probes_in_template(app) -> bool:
    """Put the gateway readiness check and the TCP startup/liveness boot budget
    on the openclaw container, replacing any readiness/startup/liveness probes
    already there. Returns True if the template changed."""
    from azure.mgmt.appcontainers.models import ContainerAppProbe

    desired = [ContainerAppProbe.deserialize(payload) for payload in _gateway_probe_payloads()]
    managed = {probe.type.lower() for probe in desired}

    def _kind(probe) -> str:
        return str(getattr(probe, "type", "")).lower().rsplit(".", 1)[-1]

    for container in app.template.containers:
        if container.name != "openclaw":
            continue

        current = list(getattr(container, "probes", None) or [])
        current_managed = sorted(
            (probe.serialize() for probe in current if _kind(probe) in managed), key=lambda p: p["type"]
        )
        if current_managed == sorted((probe.serialize() for probe in desired), key=lambda p: p["type"]):
            return False
        container.probes = [probe for probe in current if _kind(probe) not in managed] + desired
        return True
    return False


def ensure_gateway_probes(container_name: str) -> bool:
    """Idempotently apply the orchestrator-owned probes to an existing
    Container App (see ``_ensure_gateway_probes_in_template``).

    Deliberately NOT called on wake: a tenant marked asleep can still be running
    (DB/Azure drift), and a probe retrofit then boots a second revision beside the
    live one (oc-5b0fdefe, 2026-10-15). Sleeping tenants get the probes at their
    next image bump instead. Returns True if a new revision was created (which
    activates it), False if the probes were already current.
    """
    if _is_mock():
        logger.info("[MOCK] Ensured gateway probes on %s", container_name)
        return False

    client = get_container_client()
    app = client.container_apps.get(
        settings.AZURE_RESOURCE_GROUP,
        container_name,
    )

    if not _ensure_gateway_probes_in_template(app):
        return False

    client.container_apps.begin_create_or_update(
        settings.AZURE_RESOURCE_GROUP,
        container_name,
        app,
    ).result()
    logger.info("Applied gateway startup/liveness/readiness probes to %s", container_name)
    return True


def ensure_plugin_runtime_deps_mount(container_name: str) -> bool:
    """Idempotently add the plugin-runtime-deps EmptyDir mount to an
    existing Container App.

    OpenClaw's bundled-channel installer hits EPERM when copying
    `.buildstamp` onto an Azure File Share (SMB doesn't support the
    file modes Node uses) and leaves a stale runtime-deps lock that
    wedges across container restarts. Mounting EmptyDir at the install
    target keeps the install on ephemeral local storage.

    Returns True if a new revision was created, False if the mount was
    already present (no-op).
    """
    if _is_mock():
        logger.info("[MOCK] Ensured plugin-runtime-deps mount on %s", container_name)
        return False

    client = get_container_client()
    app = client.container_apps.get(
        settings.AZURE_RESOURCE_GROUP,
        container_name,
    )

    if not _ensure_plugin_runtime_deps_in_template(app):
        return False

    client.container_apps.begin_create_or_update(
        settings.AZURE_RESOURCE_GROUP,
        container_name,
        app,
    ).result()
    logger.info("Added plugin-runtime-deps EmptyDir mount to %s", container_name)
    return True


def _image_revision_tag_part(image: str) -> str:
    """Return the stable, compact revision-suffix part for an image tag."""
    import hashlib

    tag = image.rsplit(":", 1)[-1] if ":" in image else "latest"
    return f"u{hashlib.sha256(tag.encode()).hexdigest()[:6]}"


def _new_image_revision_suffix(image: str) -> str:
    """Return a compact image revision suffix with a per-attempt nonce."""
    import hashlib
    import time

    nonce = hashlib.sha256(str(time.time_ns()).encode()).hexdigest()[:4]
    return f"{_image_revision_tag_part(image)}-{nonce}"


def update_container_image(
    container_name: str,
    image: str,
    *,
    revision_suffix: str | None = None,
    operation_timeout: int | None = None,
    retrofit_storage: bool = False,
) -> None:
    """Update the container image of an existing Container App.

    This triggers a new revision, effectively restarting the container.
    Also ensures the EmptyDir mounts and gateway probes are present
    so fleet image bumps roll out the template fixes in the same revision.
    """
    if _is_mock():
        logger.info("[MOCK] Updated image to %s on %s", image, container_name)
        return

    client = get_container_client()
    app = client.container_apps.get(
        settings.AZURE_RESOURCE_GROUP,
        container_name,
    )

    for container in app.template.containers:
        if container.name == "openclaw":
            container.image = image
            break

    _ensure_plugin_runtime_deps_in_template(app)
    _ensure_index_cache_in_template(app)
    _ensure_gateway_probes_in_template(app)
    # Explicit migration only; ordinary image updates preserve main behavior.
    if retrofit_storage:
        _ensure_oc_state_dir_in_template(app)

    # Keep the stable tag-derived part for image comparisons, but mint a
    # per-attempt nonce so applying the same tag still creates a new revision.
    # The 12-character result stays well below Azure's 64-character limit and
    # contains only lowercase alphanumerics and a hyphen.
    suffix = revision_suffix or _new_image_revision_suffix(image)
    app.template.revision_suffix = suffix

    poller = client.container_apps.begin_create_or_update(
        settings.AZURE_RESOURCE_GROUP,
        container_name,
        app,
    )
    if operation_timeout is None:
        poller.result()
    else:
        poller.result(timeout=operation_timeout)
    logger.info("Updated image to %s on %s (revision suffix: %s)", image, container_name, suffix)


def scale_container_app(container_name: str, *, min_replicas: int, max_replicas: int) -> None:
    """Scale an Azure Container App by activating/deactivating revisions.

    Azure Consumption plan doesn't support minReplicas=0 via scale config,
    so we use revision deactivation to hibernate (stop all replicas, zero cost)
    and revision activation to wake up.

    Use min=0, max=0 to hibernate (deactivate all active revisions).
    Use min=1, max=1 to wake (activate the latest revision).
    """
    if _is_mock():
        logger.info("[MOCK] Scaled %s to min=%d max=%d", container_name, min_replicas, max_replicas)
        return

    client = get_container_client()
    rg = settings.AZURE_RESOURCE_GROUP

    if min_replicas == 0 and max_replicas == 0:
        # Hibernate: deactivate all active revisions
        hibernate_container_app(container_name)
    else:
        # Wake: activate the latest revision
        wake_container_app(container_name)


def _is_already_in_requested_state(exc) -> bool:
    """True if an Azure revisions 409 means the revision is already in the
    requested active/inactive state — i.e. the activate/deactivate is a no-op
    and should be treated as success.

    Azure folds the whole 409 Conflict family for the Container Apps revisions
    API into ``ResourceExistsError``, so we match the specific
    ``RevisionAlreadyInRequestedState`` code (or its message) rather than
    swallowing every 409 — a different conflict (e.g. another operation in
    progress) must still propagate.
    """
    code = getattr(getattr(exc, "error", None), "code", "") or ""
    if code == "RevisionAlreadyInRequestedState":
        return True
    msg = str(exc).lower()
    return "already active" in msg or "already inactive" in msg or "already in requested state" in msg


def hibernate_container_app(container_name: str) -> None:
    """Hibernate a container by deactivating all active revisions.

    The container app and its config/data are preserved.
    Zero replicas run = zero compute cost.
    """
    if _is_mock():
        logger.info("[MOCK] Hibernated %s", container_name)
        return

    from azure.core.exceptions import ResourceExistsError

    client = get_container_client()
    rg = settings.AZURE_RESOURCE_GROUP

    revisions = list(client.container_apps_revisions.list_revisions(rg, container_name))
    active_revs = [r for r in revisions if r.active]

    deactivated = 0
    for rev in active_revs:
        try:
            client.container_apps_revisions.deactivate_revision(rg, container_name, rev.name)
            deactivated += 1
        except ResourceExistsError as exc:
            # Stale list read: the revision is already inactive — the desired end
            # state. Don't let it abort hibernation, or hibernate_idle_tenant
            # returns False and the tenant is left awake with no cron-wake armed
            # (the mirror of the wake-side stale-read bug, canary 148ccf1c).
            if not _is_already_in_requested_state(exc):
                raise
            logger.info("Hibernate %s — revision %s already inactive", container_name, rev.name)

    logger.info("Hibernated %s — deactivated %d revision(s)", container_name, deactivated)


def wake_container_app(container_name: str) -> None:
    """Wake a hibernated container by activating the latest revision.

    Finds the most recently created revision and activates it.
    Container starts within ~30 seconds.
    """
    if _is_mock():
        logger.info("[MOCK] Woke %s", container_name)
        return

    from azure.core.exceptions import ResourceExistsError

    client = get_container_client()
    rg = settings.AZURE_RESOURCE_GROUP

    revisions = list(client.container_apps_revisions.list_revisions(rg, container_name))
    if not revisions:
        raise RuntimeError(f"No revisions found for {container_name}")

    # Find the latest revision
    latest = max(revisions, key=lambda r: r.created_time)

    if latest.active:
        logger.info("Wake %s — latest revision %s already active", container_name, latest.name)
        return

    try:
        client.container_apps_revisions.activate_revision(rg, container_name, latest.name)
    except ResourceExistsError as exc:
        # Azure raises RevisionAlreadyInRequestedState (409) when the revision is
        # already active. The ``latest.active`` pre-check above can read a stale
        # revision list (the control plane lags the live state, or a concurrent
        # wake won the race), so we still reach activate_revision on an
        # already-active revision. "Already active" IS the desired end state, so
        # treat it as success. Letting it propagate wedges the poller drain:
        # wake_hibernated_tenant's except clause never clears ``hibernated_at``,
        # so every retry re-enters the 404→wake branch and crashes again — the
        # message never delivers and never hits the attempt cap, an infinite
        # silent loop (canary 148ccf1c, 2026-06-25).
        #
        # Azure maps the whole 409 Conflict family for the revisions API to
        # ResourceExistsError, so only swallow the already-active condition — a
        # genuinely different 409 (e.g. another operation in progress) must
        # propagate so wake_hibernated_tenant returns False and the drain takes
        # its bounded failure path instead of falsely reporting a wake.
        if not _is_already_in_requested_state(exc):
            raise
        logger.info("Wake %s — revision %s already active (idempotent activate)", container_name, latest.name)
        return
    logger.info("Woke %s — activated revision %s", container_name, latest.name)


def delete_container_app(container_name: str) -> None:
    """Delete an Azure Container App."""
    if _is_mock():
        logger.info("[MOCK] Deleted container %s", container_name)
        return

    client = get_container_client()
    try:
        client.container_apps.begin_delete(
            settings.AZURE_RESOURCE_GROUP,
            container_name,
        ).result()
    except Exception:
        logger.exception("Failed to delete container %s", container_name)
        raise


def list_tenant_container_app_names() -> list[str]:
    """Return the names of every ``oc-*`` tenant Container App in the RG.

    Used by the orphan reaper to diff live containers against DB tenants.
    Returns ``[]`` in mock mode.
    """
    if _is_mock():
        return []

    client = get_container_client()
    names: list[str] = []
    for app in client.container_apps.list_by_resource_group(settings.AZURE_RESOURCE_GROUP):
        name = getattr(app, "name", "") or ""
        if name.startswith("oc-"):
            names.append(name)
    return names


_ARM_ENDPOINT = "https://management.azure.com"
_CONTAINER_APPS_API_VERSION = "2025-07-01"


def _current_revision_is_active(container_name: str, *, timeout_seconds: float) -> bool:
    """Ask Azure only about the app's current revision, not its whole history.

    Listing revisions returns up to 100+ retained ones with full templates
    (~120 MB per hourly drift sweep, measured 2026-12-25), which the web worker
    then holds in memory. In single-revision mode only the newest revision, or
    the last ready one while a newer one is failing, can be active, so reading
    those answers the same question.

    Safe to call from several threads: each call owns its login and connection
    and closes both. Raises on any failed or unexpected reply, so an unreadable
    app is never reported as asleep.
    """
    from urllib.parse import quote

    import requests
    from azure.identity import DefaultAzureCredential, ManagedIdentityCredential

    options = dict(connection_timeout=timeout_seconds, read_timeout=timeout_seconds, retry_total=0)
    client_id = str(getattr(settings, "AZURE_PROVISIONER_CLIENT_ID", "") or "").strip()
    credential = (
        ManagedIdentityCredential(client_id=client_id, **options) if client_id else DefaultAzureCredential(**options)
    )
    app_url = (
        f"{_ARM_ENDPOINT}/subscriptions/{settings.AZURE_SUBSCRIPTION_ID}"
        f"/resourceGroups/{settings.AZURE_RESOURCE_GROUP}/providers/Microsoft.App/containerApps/{container_name}"
    )
    with credential, requests.Session() as session:
        token = credential.get_token(f"{_ARM_ENDPOINT}/.default").token

        def read(url: str) -> dict[str, Any]:
            response = session.get(
                url,
                params={"api-version": _CONTAINER_APPS_API_VERSION},
                headers={"Authorization": f"Bearer {token}"},
                timeout=timeout_seconds,
                allow_redirects=False,
            )
            if response.status_code != 200:
                raise RuntimeError(f"Azure container read failed with HTTP {response.status_code}")
            return response.json()["properties"]

        app = read(app_url)
        if app["configuration"]["activeRevisionsMode"].lower() != "single":
            raise RuntimeError("Container app is not in single-revision mode")
        names = dict.fromkeys(name for name in (app["latestRevisionName"], app.get("latestReadyRevisionName")) if name)
        if not names:
            raise RuntimeError("Container app has no current revision")
        return any(read(f"{app_url}/revisions/{quote(name, safe='')}")["active"] for name in names)


def container_app_has_active_revision(container_name: str, *, timeout_seconds: float | None = None) -> bool:
    """Return True if the container app has at least one active revision.

    An active revision means the container is awake (consuming compute). The
    orphan reaper uses this to report which orphans were awake before
    hibernating them. Returns False in mock mode.

    timeout_seconds opts into a light read of the current revision only, with its
    own login and connection, bounded socket waits per request and no retries; it
    is not a hard wall-clock deadline for the whole check.
    """
    if _is_mock():
        return False

    if timeout_seconds is not None:
        return _current_revision_is_active(container_name, timeout_seconds=timeout_seconds)

    client = get_container_client()
    revisions = client.container_apps_revisions.list_revisions(
        settings.AZURE_RESOURCE_GROUP,
        container_name,
    )
    return any(getattr(rev, "active", False) for rev in revisions)
