"""The owner's weekly email: tables of numbers under fixed labels.

It goes out every Monday, whether or not anything is wrong. No sentence in it is
written by a model. Metadata only, like the numbers it is built from.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from django.template.loader import render_to_string
from django.utils import timezone

from apps.evals.suites.slo_snapshot import (
    M_ERROR_RATE,
    M_EVAL_RUN_ERRORS,
    M_JOURNEY_BUDGET_CAPPED,
    M_PROACTIVE_DELIVERIES,
    M_REPLY_P50,
    M_REPLY_P95,
    M_WAKE_P95,
    _metric_series,
    thresholds,
)
from apps.steward import owner_numbers

OK = "ok"
LOOK = "look"
NOT_MEASURED = "none"
COUNT_ONLY = "count"

NONE = "–"
MARKS = {OK: "✓", LOOK: "!", NOT_MEASURED: "?", COUNT_ONLY: "i"}
TEXT_MARKS = {OK: "OK", LOOK: "LOOK", NOT_MEASURED: "not measured", COUNT_ONLY: "", "": ""}

_SECONDS = "seconds"
_PERCENT = "percent"
_COUNT = "count"
_CHECKS = (
    (M_WAKE_P95, "Wake-up time", _SECONDS),
    (M_REPLY_P50, "Usual reply time", _SECONDS),
    (M_REPLY_P95, "Slowest replies", _SECONDS),
    (M_ERROR_RATE, "Failed replies", _PERCENT),
    (M_EVAL_RUN_ERRORS, "Crashed self-tests", _COUNT),
    (M_JOURNEY_BUDGET_CAPPED, "Self-tests cut short", _PERCENT),
    (M_PROACTIVE_DELIVERIES, "Sent on its own", _COUNT),
)


@dataclass(frozen=True)
class Row:
    label: str
    cells: tuple[str, ...]
    mark: str = ""

    @property
    def sign(self) -> str:
        return MARKS.get(self.mark, "")


@dataclass(frozen=True)
class Table:
    title: str
    columns: tuple[str, ...]
    rows: tuple[Row, ...]


@dataclass(frozen=True)
class WeeklyEmail:
    subject: str
    text: str
    html: str


def _short(value: float) -> str:
    """At most one decimal, and none from 10 up."""
    return f"{value:.0f}" if value >= 10 or float(value).is_integer() else f"{value:.1f}"


def _number(value: float, unit: str) -> str:
    if unit == _SECONDS:
        return _short(value / 1000)
    if unit == _PERCENT:
        return _short(value * 100)
    return _short(value)


def _with_unit(text: str, unit: str) -> str:
    return text + {_SECONDS: " s", _PERCENT: "%", _COUNT: ""}[unit]


def _range(low: float | None, high: float | None, unit: str) -> str:
    if low is None or high is None:
        return NONE
    first, last = _number(low, unit), _number(high, unit)
    return _with_unit(first if first == last else f"{first}–{last}", unit)


def _dollars(value: float | None) -> str:
    return NONE if value is None else f"${value:,.0f}"


def _checks_table(snapshots: int, series: dict) -> Table:
    limits = thresholds()
    rows = []
    for metric, label, unit in _CHECKS:
        week = series[metric]
        limit = limits[metric]
        # The one count with a floor of zero has no limit it could break.
        counted_only = metric == M_PROACTIVE_DELIVERIES and limit <= 0
        if week["breach_days"]:
            mark = LOOK
        elif week["latest"] is None:
            mark = NOT_MEASURED
        else:
            mark = COUNT_ONLY if counted_only else OK
        rows.append(
            Row(
                label,
                (
                    _range(week["latest"], week["latest"], unit),
                    NONE if counted_only else _with_unit(_number(limit, unit), unit),
                    _range(week["min"], week["max"], unit),
                    f"{week['measured_days']}/{snapshots}",
                ),
                mark,
            )
        )
    return Table("How it runs", ("Latest", "Limit", "Week", "Days"), tuple(rows))


def _self_tests_table(now: datetime) -> Table:
    rows = []
    for test in owner_numbers.self_tests(now):
        if test.latest_passed is None:
            latest, mark = NONE, NOT_MEASURED
        else:
            latest = "Passed" if test.latest_passed else "Failed"
            mark = OK if test.passed == test.runs else LOOK
        rows.append(Row(test.title, (latest, f"{test.passed}/{test.runs}"), mark))
    return Table("Daily self-tests", ("Latest", "Passed"), tuple(rows))


def _cost_table(now: datetime) -> Table:
    first_day = owner_numbers.month_start(now.date())
    before = owner_numbers.previous_month(first_day)
    this, last = owner_numbers.month_cost(first_day), owner_numbers.month_cost(before)

    def total(cost: owner_numbers.MonthCost) -> float | None:
        return None if cost.azure is None or cost.ai is None else cost.azure + cost.ai

    if this.ai is None or not this.ai_limit:
        ai_mark = NOT_MEASURED
    else:
        ai_mark = LOOK if this.ai >= this.ai_limit * owner_numbers.AI_WARN_AT else OK
    return Table(
        "Cost",
        (f"{first_day:%B} so far", "Limit", f"{before:%B}"),
        (
            Row("Azure", (_dollars(this.azure), NONE, _dollars(last.azure)), COUNT_ONLY),
            Row("AI", (_dollars(this.ai), _dollars(this.ai_limit), _dollars(last.ai)), ai_mark),
            Row("Together", (_dollars(total(this)), NONE, _dollars(total(last))), COUNT_ONLY),
        ),
    )


def _people_table(now: datetime) -> Table:
    this = owner_numbers.people(now - owner_numbers.WEEK, now)
    last = owner_numbers.people(now - 2 * owner_numbers.WEEK, now - owner_numbers.WEEK)
    accounts = owner_numbers.accounts()
    return Table(
        "People",
        ("This week", "Week before"),
        (
            Row("People in app chat", (str(this.chatted), str(last.chatted))),
            Row("App chat messages", (str(this.messages), str(last.messages))),
            Row("New accounts", (str(this.new_accounts), str(last.new_accounts))),
            Row("Open accounts now", (str(accounts.active), "")),
            Row("Paying accounts now", (str(accounts.paying), "")),
        ),
    )


def _code_table(now: datetime) -> Table:
    rows = []
    for project in owner_numbers.code_projects(now):
        if project.waiting is None:
            rows.append(Row(project.name, ("no data", NONE), NOT_MEASURED))
            continue
        tests, mark = {
            True: ("Passed", OK),
            False: ("Failed", LOOK),
            None: (NONE, COUNT_ONLY),
        }[project.tests_passed]
        rows.append(Row(project.name, (str(project.waiting), tests), mark))
    return Table("Code projects", ("PRs waiting 7+ days", "Tests"), tuple(rows))


def _could_not_do_table(now: datetime) -> Table:
    this = owner_numbers.could_not_do(now - owner_numbers.WEEK, now)
    last = owner_numbers.could_not_do(now - 2 * owner_numbers.WEEK, now - owner_numbers.WEEK)
    areas = sorted(this.keys() | last.keys(), key=lambda area: (-this.get(area, 0), -last.get(area, 0), area))
    rows = tuple(Row(area, (str(this.get(area, 0)), str(last.get(area, 0)))) for area in areas)
    return Table("What it couldn't do", ("This week", "Week before"), rows or (Row("Nothing", ("0", "0")),))


def _as_text(table: Table) -> str:
    lines = [("", *table.columns, ""), *((row.label, *row.cells, TEXT_MARKS[row.mark]) for row in table.rows)]
    widths = [max(len(line[column]) for line in lines) for column in range(len(lines[0]))]
    body = [
        "  ".join(
            cell.ljust(width) if column in (0, len(widths) - 1) else cell.rjust(width)
            for column, (cell, width) in enumerate(zip(line, widths, strict=True))
        ).rstrip()
        for line in lines
    ]
    return "\n".join([table.title.upper(), *body])


def build_weekly_email(now: datetime | None = None) -> WeeklyEmail:
    now = now or timezone.now()
    snapshots, _, series = _metric_series(now)
    tables = [
        _checks_table(snapshots, series),
        _self_tests_table(now),
        _cost_table(now),
        _people_table(now),
        _could_not_do_table(now),
        _code_table(now),
    ]
    marks = [row.mark for table in tables for row in table.rows]
    to_look_at = marks.count(LOOK)
    day = f"{now.day} {now:%B %Y}"
    # No nightly check in a week means the monitoring itself is broken. It has to
    # stand out, or a table full of dashes would read as a quiet week.
    stopped = snapshots == 0
    context = {
        "day": day,
        "stopped": stopped,
        "tiles": ((to_look_at, "to look at"), (marks.count(OK), "OK"), (marks.count(NOT_MEASURED), "not measured")),
        "to_look_at": to_look_at,
        "ok": marks.count(OK),
        "not_measured": marks.count(NOT_MEASURED),
        "tables": tables,
        "text_tables": [_as_text(table) for table in tables],
    }
    return WeeklyEmail(
        subject=(
            "NBHD weekly numbers: the nightly check has stopped"
            if stopped
            else f"NBHD weekly numbers: {to_look_at} to look at"
        ),
        text=render_to_string("email/steward/weekly.txt", context),
        html=render_to_string("email/steward/weekly.html", context),
    )
