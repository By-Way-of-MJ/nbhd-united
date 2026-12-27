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

from collections.abc import Callable, Generator, Iterable
from contextlib import nullcontext
from functools import wraps
from inspect import isgeneratorfunction

from django.conf import settings
from django.core.exceptions import EmptyResultSet
from django.db import connection, transaction
from django.db.models import QuerySet

# A read plan yields the reads it is about to use (querysets, ``RowCount``,
# ``AsService``), then carries on once they are loaded, and finally returns its
# result. See ``run_together``.
ReadPlan = Generator[Iterable, None, object]


class RowCount:
    """``queryset.count()`` that can travel with other reads. ``int()`` gives the count."""

    def __init__(self, queryset: QuerySet):
        self.queryset = queryset
        self._count: int | None = None

    def __int__(self) -> int:
        if self._count is None:
            self._count = self.queryset.count()
        return self._count


class AsService:
    """Reads that need the ``app.service_role`` row-level-security context.

    Only the wrapped reads get it, not the others in the same trip."""

    def __init__(self, *reads):
        self.reads = reads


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

_ENTER_SERVICE = (
    "SELECT set_config('app.outer_service_role', coalesce(current_setting('app.service_role', true), ''), true)",
    "SELECT set_config('app.service_role', 'true', true)",
)
_LEAVE_SERVICE = "SELECT set_config('app.service_role', current_setting('app.outer_service_role'), true)"


def fetch_together(*querysets, as_tenant=None) -> None:
    """Evaluate ``querysets`` in one round trip. Reads only.

    Already evaluated querysets and plain lists are skipped, so callers can pass
    whatever they were given. The querysets must not depend on each other's results.
    A :class:`RowCount` counts rows instead of loading them.

    ``as_tenant`` (a ``Tenant`` or its id) runs the reads with exactly that tenant's
    row-level-security context, with no service privilege. Use it for FORCE RLS
    tables: under the transaction pooler, context set by an earlier statement is only
    dependable inside the same transaction. :class:`AsService` reads always use the
    service context instead.
    """
    ordinary = _pending(read for read in querysets if not isinstance(read, AsService))
    service = _pending(read for wrapper in querysets if isinstance(wrapper, AsService) for read in wrapper.reads)
    enter, leave = [], []
    if as_tenant is not None:
        tenant_id = str(getattr(as_tenant, "id", as_tenant))
        enter, leave = [(_ENTER_TENANT[0], ()), (_ENTER_TENANT[1], (tenant_id,))], [(_LEAVE_TENANT, ())]
    # (context statements before, reads, context statements after)
    groups = [(enter, ordinary, leave)] if ordinary else []
    if service:
        groups.append(([(sql, ()) for sql in _ENTER_SERVICE], service, [(_LEAVE_SERVICE, ())]))
    if not groups:
        return

    if not _one_message_supported():
        for before, pending, after in groups:
            # A context has to share a transaction with the reads that need it.
            scope = transaction.atomic() if before else nullcontext()
            with scope, connection.cursor() as cursor:
                for sql, params in before:
                    cursor.execute(sql, params)
                for read, _compiler, _statement in pending:
                    int(read) if isinstance(read, RowCount) else len(read)
                for sql, params in after:
                    cursor.execute(sql, params)
        return

    batch = [
        statement
        for before, pending, after in groups
        for statement in [*before, *(statement for _read, _compiler, statement in pending), *after]
    ]
    with connection.cursor() as cursor:
        cursor.execute(
            ";\n".join(sql for sql, _params in batch),
            tuple(param for _sql, params in batch for param in params),
        )
        for before, pending, after in groups:
            for _ in before:
                cursor.nextset()
            for read, compiler, _statement in pending:
                if isinstance(read, RowCount):
                    read._count = cursor.fetchone()[0]
                else:
                    _load(read, compiler, cursor.fetchall())
                cursor.nextset()
            for _ in after:
                cursor.nextset()


def _pending(reads) -> list[tuple]:
    """``(read, compiler, (sql, params))`` for each read that still has to be made."""
    pending = []
    for read in {id(r): r for r in reads if isinstance(r, QuerySet | RowCount)}.values():
        counting = isinstance(read, RowCount)
        if (read._count if counting else read._result_cache) is not None:
            continue
        queryset = read.queryset.order_by().values("pk") if counting else read
        compiler = queryset.query.get_compiler(using=connection.alias)
        try:
            sql, params = compiler.as_sql()
        except EmptyResultSet:  # e.g. ``id__in=[]``: Django knows there are no rows
            if counting:
                read._count = 0
            else:
                read._result_cache = []
            continue
        if counting:
            sql = f"SELECT COUNT(*) FROM ({sql}) counted"
        pending.append((read, compiler, (sql, tuple(params))))
    return pending


def run_together(*plans: ReadPlan, as_tenant=None, return_exceptions=False) -> list:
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

    With ``return_exceptions`` a plan that raises gives its exception as its result and
    the others carry on. If a shared trip fails, each plan's reads are made on their own,
    so only the plan at fault sees the error.
    """
    results: list = [None] * len(plans)
    running = dict(enumerate(plans))
    wanted: dict[int, list] = {}

    def advance(index: int, resume: Callable) -> None:
        try:
            wanted[index] = list(resume())
        except StopIteration as finished:
            results[index] = finished.value
            del running[index]
        except Exception as exc:
            if not return_exceptions:
                raise
            results[index] = exc
            del running[index]

    for index, plan in enumerate(plans):
        advance(index, plan.__next__)
    while running:
        failures: dict[int, Exception] = {}
        try:
            fetch_together(*(read for reads in wanted.values() for read in reads), as_tenant=as_tenant)
        except Exception:
            if not return_exceptions:
                raise
            for index, reads in wanted.items():
                try:
                    fetch_together(*reads, as_tenant=as_tenant)
                except Exception as exc:
                    failures[index] = exc
        wanted.clear()
        for index, plan in list(running.items()):
            if index in failures:
                advance(index, lambda plan=plan, exc=failures[index]: plan.throw(exc))
            else:
                advance(index, plan.__next__)
    return results


def side_by_side(*plans: ReadPlan) -> ReadPlan:
    """Several plans as one, for a plan that is made of smaller ones::

    tasks, goals = yield from side_by_side(tasks_plan(tenant), goals_plan(tenant))
    """
    results: list = [None] * len(plans)
    running = dict(enumerate(plans))
    while True:
        wanted: list = []
        for index, plan in list(running.items()):
            try:
                wanted.extend(next(plan))
            except StopIteration as finished:
                results[index] = finished.value
                del running[index]
        if not running:
            return results
        yield wanted


def reads(*wanted) -> ReadPlan:
    """A plan that only makes these reads, to put beside others."""
    yield wanted


def as_service(plan: ReadPlan) -> ReadPlan:
    """The same plan with every read made as :class:`AsService`."""
    while True:
        try:
            wanted = next(plan)
        except StopIteration as finished:
            return finished.value
        yield [AsService(*wanted)]


def first_row(queryset: QuerySet) -> QuerySet:
    """The one-row queryset behind ``queryset.first()``; read it with ``first_of``."""
    as_is = queryset.ordered or not queryset.query.default_ordering
    return (queryset if as_is else queryset.order_by("pk"))[:1]


def first_of(rows: Iterable):
    """The row of a :func:`first_row` queryset, or ``None``."""
    return next(iter(rows), None)


def attach(instances: Iterable, relation: str, foreign_key: str, rows: Iterable) -> None:
    """Hand each instance its ``rows`` as ``prefetch_related(relation)`` would."""
    for instance in instances:
        own = getattr(instance, relation).all()
        own._result_cache = [row for row in rows if getattr(row, foreign_key) == instance.pk]
        instance.__dict__.setdefault("_prefetched_objects_cache", {})[relation] = own


def planned(plan: Callable[..., ReadPlan]) -> Callable:
    """Decorate a read plan so that calling it runs it and returns the result.

    The plan itself stays available as ``.plan``, to run beside others. ``plan_of``
    finds it, and also accepts a plain function that makes its own reads."""

    @wraps(plan)
    def run(*args, **kwargs):
        return run_together(plan(*args, **kwargs))[0]

    run.plan = plan
    return run


def plan_of(function: Callable, *args, **kwargs) -> ReadPlan:
    if isgeneratorfunction(getattr(function, "plan", None)):
        return function.plan(*args, **kwargs)
    return _single_step(function, *args, **kwargs)


def _single_step(function: Callable, *args, **kwargs) -> ReadPlan:
    return function(*args, **kwargs)
    yield  # makes this a generator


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
