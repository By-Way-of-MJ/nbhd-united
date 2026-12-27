"""One-round-trip user + tenant lookup shared by the JWT and PAT auth classes.

Each statement costs a cross-region round trip, so the lookup also sets the RLS
session variables, and it fetches a fingerprint of the tenant's private name lists
instead of the lists themselves. Those two JSON columns reach hundreds of KB on an
active account and were shipped back on every authenticated request.

The lists are kept per process as the exact JSON text Postgres returned, and are
used only while the fingerprint computed by *this request's* query still matches.
So a change made by any worker, cron or command is seen by the very next request;
there is no invalidation to forget. Text (not parsed dicts) is stored so callers
that mutate ``tenant.pii_entity_map`` in place can never affect another request.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from collections import OrderedDict

from django.db import connection
from django.db.models import BooleanField, F, Func, TextField, Value
from django.db.models.functions import MD5, Cast, Coalesce

from .middleware import _tenant_context

_MAX_TENANTS = 32
# Bounds how long an idle account's names stay in process memory; freshness comes
# from the fingerprint, not from this.
_TTL_SECONDS = 15 * 60

_lock = threading.Lock()
# tenant id -> (expires at, fingerprint, (entity map JSON, denylist JSON))
_name_lists: OrderedDict[str, tuple[float, str, tuple[str, str]]] = OrderedDict()


def auth_queryset(queryset, *, user: str = "", tenant: str = "tenant"):
    """Prepare a user/PAT queryset for :func:`fetch_auth_row`.

    ``user`` is the relation path from the queryset's model to the user ("" when it
    *is* the user) and ``tenant`` the path to the tenant.
    """
    user_id = f"{user}__id" if user else "id"
    local = Value(connection.in_atomic_block, output_field=BooleanField())

    def _set_config(name, value):
        return Func(Value(name), value, local, function="set_config", output_field=TextField())

    def _text(path):
        return Coalesce(Cast(F(path), TextField()), Value(""))

    return (
        queryset.select_related(*([user] if user else []), tenant)
        .defer(
            f"{tenant}__cron_jobs_snapshot",
            f"{tenant}__openclaw_migration",
            f"{tenant}__pii_entity_map",
            f"{tenant}__pii_denylist",
        )
        .annotate(
            _entity_map_md5=MD5(Cast(F(f"{tenant}__pii_entity_map"), TextField())),
            _denylist_md5=MD5(Cast(F(f"{tenant}__pii_denylist"), TextField())),
            # Same variables and scope rules as ``set_rls_context(as_tenant=True)``.
            # A user without a tenant gets blanks, which match no tenant's rows.
            _rls_tenant=_set_config("app.tenant_id", _text(f"{tenant}__id")),
            _rls_user=_set_config("app.user_id", _text(user_id)),
            _rls_service=_set_config("app.service_role", Value("")),
        )
    )


def fetch_auth_row(queryset, **lookup):
    """Run the prepared lookup, making sure its RLS variables get cleared later."""
    # Before the query: even if it fails midway, the response must run the reset.
    _tenant_context.rls_dirty = True
    return queryset.get(**lookup)


def rls_context_already_set(row) -> bool:
    """Whether ``row`` came from :func:`fetch_auth_row` (and so set RLS context)."""
    return "_rls_tenant" in getattr(row, "__dict__", {})


def attach_name_lists(row, tenant) -> None:
    """Fill the two deferred name-list columns on ``tenant`` from memory or the DB."""
    if tenant is None:
        return
    key = str(tenant.pk)
    texts = _cached(key, row._entity_map_md5, row._denylist_md5)
    if texts is None:
        texts = (
            type(tenant)
            .objects.filter(pk=tenant.pk)
            .values_list(Cast("pii_entity_map", TextField()), Cast("pii_denylist", TextField()))
            .first()
        )
        if texts is None or None in texts:
            return  # leave the columns deferred; first use loads them as usual
        _store(key, *texts)
    tenant.pii_entity_map = json.loads(texts[0])
    tenant.pii_denylist = json.loads(texts[1])


def _md5(text: str) -> str:
    return hashlib.md5(text.encode("utf-8"), usedforsecurity=False).hexdigest()


def _cached(key: str, entity_map_md5: str | None, denylist_md5: str | None) -> tuple[str, str] | None:
    now = time.monotonic()
    with _lock:
        for stale in [k for k, entry in _name_lists.items() if entry[0] <= now]:
            del _name_lists[stale]
        entry = _name_lists.get(key)
        if entry is None:
            return None
        _expires, fingerprint, texts = entry
        if fingerprint != f"{entity_map_md5}:{denylist_md5}":
            del _name_lists[key]
            return None
        _name_lists.move_to_end(key)
        return texts


def _store(key: str, entity_map_text: str, denylist_text: str) -> None:
    fingerprint = f"{_md5(entity_map_text)}:{_md5(denylist_text)}"
    with _lock:
        _name_lists[key] = (time.monotonic() + _TTL_SECONDS, fingerprint, (entity_map_text, denylist_text))
        _name_lists.move_to_end(key)
        while len(_name_lists) > _MAX_TENANTS:
            _name_lists.popitem(last=False)


def clear_name_lists() -> None:
    """Drop everything held in memory (tests)."""
    with _lock:
        _name_lists.clear()
