"""Allowlisted mission and plan output. Snapshot-only columns are never public by default."""

from datetime import date
from uuid import UUID


def mission_target(target):
    if not isinstance(target, dict):
        return {}
    return {
        key: target[key]
        for key in ("metric", "unit", "cadence", "value", "aid_kind")
        if isinstance(target.get(key), (str, int, float, bool))
    }


ASSIGNMENT_FIELDS = (
    "id",
    "step_id",
    "membership_id",
    "status",
    "counter_start",
    "counter_due",
    "note",
    "responded_at",
    "released_at",
    "kept_at",
    "suggested_membership_id",
)
EDGE_FIELDS = ("id", "blocker_id", "blocked_id")
PROJECT_CHAT_FIELDS = ("thread_id", "unread", "muted")
PEOPLE_CHAT_FIELDS = (
    "thread_id",
    "kind",
    "title",
    "friendship_id",
    "handle",
    "avatar_hue",
    "photo_url",
    "mission_id",
    "circle_id",
    "last_message",
    "last_author",
    "last_mine",
    "last_message_at",
    "created_at",
    "unread",
    "muted",
    "archived",
)
MILESTONE_COLUMNS = ("id", "title", "target_date", "order", "reached_at")
STEP_COLUMNS = (
    "notes_count",
    "last_note_at",
    "id",
    "milestone_id",
    "title",
    "description",
    "start_date",
    "due_date",
    "status",
    "completed_at",
    "done_note",
    "done_link",
    "needs_review",
    "reviewed_at",
    "order",
    "version",
)
_MEMBER_FIELDS = (
    "id",
    "role",
    "status",
    "can_remove",
    "can_cancel_invite",
    "handle",
    "display_name",
    "hue",
    "photo_url",
)
_SELF_FIELDS = ("muted", "archived", "finish_asked", "linked_goal_id", "linked_goal_title")
_STEP_FIELDS = STEP_COLUMNS + (
    "can_edit",
    "can_delete",
    "completed_by_membership_id",
    "reviewed_by_membership_id",
    "review_set_by_membership_id",
    "attention",
    "ready",
    "slack_days",
    "on_critical_path",
    "projected_date",
)
_PLAN_FIELDS = (
    "mission_id",
    "title",
    "description",
    "status",
    "finished_at",
    "version",
    "target_date",
    "health",
    "done_count",
    "total",
)


def _scalars(row, fields):
    # Pure schedule callers can supply sparse rows. No column can introduce a JSON subtree.
    return {
        key: row[key]
        for key in fields
        if key in row and isinstance(row[key], (str, int, float, date, UUID, type(None)))
    }


def project_chat(row):
    return _scalars(row, PROJECT_CHAT_FIELDS)


def people_chat(row):
    scalars = _scalars(row, PEOPLE_CHAT_FIELDS)
    return {key: scalars.get(key) for key in PEOPLE_CHAT_FIELDS}


def public_plan(data):
    """Select only wire fields after scheduling, before date and UUID conversion."""
    viewer_id = data.get("viewer_membership_id")

    def person(row):
        fields = _MEMBER_FIELDS
        if viewer_id is not None and row["id"] == viewer_id:
            fields += _SELF_FIELDS
        return _scalars(row, fields)

    def step(row):
        return {
            **_scalars(row, _STEP_FIELDS),
            "assignments": [_scalars(a, ASSIGNMENT_FIELDS) for a in row["assignments"]],
            "owners": [{**person(o), "assignment_status": o["assignment_status"]} for o in row["owners"]],
            "released": [_scalars(r, ("membership_id", "note", "released_at")) for r in row["released"]],
            "blocked_by_open": row["blocked_by_open"],
            "moves_if_late": row["moves_if_late"],
        }

    return {
        **_scalars(data, _PLAN_FIELDS),
        "members": [person(m) for m in data["members"]],
        "milestones": [
            _scalars(m, MILESTONE_COLUMNS + ("can_edit", "done_count", "total", "projected_date"))
            for m in data["milestones"]
        ],
        "steps": [step(s) for s in data["steps"]],
        "edges": [_scalars(e, EDGE_FIELDS) for e in data["edges"]],
    }
