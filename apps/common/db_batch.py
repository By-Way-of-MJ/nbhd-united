"""Send several independent reads to Postgres in one round trip.

The database is a cross-region round trip away (~28 ms measured 2026-12) while the
queries themselves take about 1 ms, so a screen that asks twenty small questions one
after another spends its time travelling. :func:`fetch_together` asks them all at
once: the SQL Django would have sent anyway is joined with ``;`` into one message and
Postgres answers with one result per statement.

Nothing else about a queryset changes. After the call it is simply already evaluated,
as if it had been iterated, so the code that reads it stays ordinary Django.

This needs psycopg's client-side parameter binding (Django's default): the simple
query protocol it uses is what allows several statements in one message. When that is
not available, or ``DB_FETCH_TOGETHER`` is off, the reads run one by one instead.
"""

from __future__ import annotations

from collections.abc import Generator, Iterable
from contextlib import nullcontext

from django.conf import settings
from django.core.exceptions import EmptyResultSet
from django.db import connection, transaction
from django.db.models import QuerySet

# A read plan yields the querysets it is about to use, then carries on once they
# are loaded, and finally returns its result. See ``run_together``.
ReadPlan = Generator[Iterable[QuerySet], None, object]

# Everything here is transaction-local. Outside ``atomic()`` Postgres treats one
# multi-statement message as one transaction, so the settings vanish with it; inside
# ``atomic()`` the caller's values are put back.
_ENTER_TENANT = (
    "SELECT set_config('app.outer_tenant_id', coalesce(current_setting('app.tenant_id', true), ''), true),"
    " set_config('app.outer_service_role', coalesce(current_setting('app.service_role', true), ''), true)",
    "SELECT set_config('app.tenant_id', %s, true), set_config('app.service_role', '', true)",
)
_LEAVE_TENANT = (
    "SELECT set_config('app.tenant_id', current_setting('app.outer_tenant_id'), true),"
    " set_config('app.service_role', current_setting('app.outer_service_role'), true)"
)


def fetch_together(*querysets, as_tenant=None) -> None:
    """Evaluate ``querysets`` in one round trip. Reads only.

    Already evaluated querysets and plain lists are skipped, so callers can pass
    whatever they were given. The querysets must not depend on each other's results.

    ``as_tenant`` (a ``Tenant`` or its id) runs the reads with exactly that tenant's
    row-level-security context, with no service privilege. Use it for FORCE RLS
    tables: under the transaction pooler, context set by an earlier statement is only
    dependable inside the same transaction.
    """
    pending: list[tuple[QuerySet, object]] = []
    statements: list[tuple[str, tuple]] = []
    for queryset in {id(q): q for q in querysets if isinstance(q, QuerySet)}.values():
        if queryset._result_cache is not None:
            continue
        compiler = queryset.query.get_compiler(using=connection.alias)
        try:
            sql, params = compiler.as_sql()
        except EmptyResultSet:  # e.g. ``id__in=[]``: Django knows there are no rows
            queryset._result_cache = []
            continue
        pending.append((queryset, compiler))
        statements.append((sql, tuple(params)))
    if not pending:
        return

    before: list[tuple[str, tuple]] = []
    after: list[tuple[str, tuple]] = []
    if as_tenant is not None:
        tenant_id = str(getattr(as_tenant, "id", as_tenant))
        before = [(_ENTER_TENANT[0], ()), (_ENTER_TENANT[1], (tenant_id,))]
        after = [(_LEAVE_TENANT, ())]

    if not _one_message_supported():
        # A tenant context has to share a transaction with the reads that need it.
        scope = transaction.atomic() if as_tenant is not None else nullcontext()
        with scope, connection.cursor() as cursor:
            for sql, params in before:
                cursor.execute(sql, params)
            for queryset, _compiler in pending:
                len(queryset)
            for sql, params in after:
                cursor.execute(sql, params)
        return

    batch = before + statements + after
    with connection.cursor() as cursor:
        cursor.execute(
            ";\n".join(sql for sql, _params in batch),
            tuple(param for _sql, params in batch for param in params),
        )
        for _ in before:
            cursor.nextset()
        for queryset, compiler in pending:
            _load(queryset, compiler, cursor.fetchall())
            cursor.nextset()


def run_together(*plans: ReadPlan, as_tenant=None) -> list:
    """Run read plans side by side, one round trip per step, and return their results.

    A plan is a generator that yields the querysets it is about to read::

        def unread_plan(tenant):
            threads = Thread.objects.filter(tenant=tenant)
            yield [threads]
            messages = Message.objects.filter(thread__in=[t.id for t in threads])
            yield [messages]
            return len(messages)

    The first ``yield`` of every plan goes out together, then the second, and so on:
    five two-step plans cost two round trips rather than ten.
    """
    results: list = [None] * len(plans)
    running = dict(enumerate(plans))
    while running:
        wanted: list[QuerySet] = []
        for index, plan in list(running.items()):
            try:
                wanted.extend(next(plan))
            except StopIteration as finished:
                results[index] = finished.value
                del running[index]
        fetch_together(*wanted, as_tenant=as_tenant)
    return results


def _one_message_supported() -> bool:
    return (
        getattr(settings, "DB_FETCH_TOGETHER", True)
        and connection.vendor == "postgresql"
        and not connection.settings_dict.get("OPTIONS", {}).get("server_side_binding")
    )


def _load(queryset: QuerySet, compiler, rows: list) -> None:
    """Fill ``queryset`` from ``rows`` using Django's own row-to-object code.

    The queryset's iterator asks its query for a compiler and that compiler for rows.
    Hand it the compiler whose SQL was sent and the rows that came back.
    """
    if compiler.has_extra_select:
        # ORDER BY columns Django added to a DISTINCT query are not part of the result.
        rows = [row[: compiler.col_count] for row in rows]
    compiler.execute_sql = lambda *args, **kwargs: [rows]
    queryset.query.get_compiler = lambda *args, **kwargs: compiler
    try:
        queryset._result_cache = list(queryset._iterable_class(queryset))
    finally:
        del queryset.query.get_compiler
