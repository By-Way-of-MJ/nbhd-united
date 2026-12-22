"""Serializers for the typed Goal/Task lifecycle (PR feat/journal-typed-lifecycle)."""

from __future__ import annotations

from rest_framework import serializers

from .models import Goal, Task


class _RehydrateTitleDescriptionMixin:
    """Rehydrate PII placeholders in ``title``/``description`` on output.

    Opt-in via ``context={"rehydrate": True}``. These serializers back BOTH the
    owner-facing endpoints (``apps.journal.lifecycle_views``) AND the agent /
    runtime endpoints (``apps.integrations.runtime_views``). The runtime path
    MUST keep titles/descriptions in placeholder space so the model never sees
    real PII, so rehydration is never unconditional — only the owner views set
    the flag. The tenant is read from context (owner views pass it) and falls
    back to the instance's ``tenant`` FK.
    """

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if self.context.get("rehydrate"):
            from apps.pii.authoring import resolve_receipt_values
            from apps.pii.redactor import rehydrate_for_tenant

            tenant = self.context.get("tenant") or getattr(instance, "tenant", None)
            for field in ("title", "description"):
                value = data.get(field)
                if value:
                    data[field] = rehydrate_for_tenant(tenant, value)
            data["pii_receipts"] = resolve_receipt_values(
                getattr(instance, "pii_receipts", {}) or {},
                getattr(tenant, "pii_entity_map", None),
            )
        return data


class _LazyTopicPKField(serializers.PrimaryKeyRelatedField):
    """``PrimaryKeyRelatedField`` that defers ``TopicRegistry`` import past app loading.

    ``apps.insights.signals`` imports from ``apps.journal.models`` at app-ready,
    so a top-level import of ``TopicRegistry`` here creates a load-order cycle.
    DRF's ``PrimaryKeyRelatedField.__init__`` asserts ``queryset is not None``
    at field construction (the class body runs before the serializer's own
    ``__init__``), so a class-body ``queryset=None`` declaration raises
    ``AssertionError`` and breaks every Goal/Task runtime endpoint on import.

    Resolving via ``get_queryset()`` runs at request time, when the app
    registry is settled.
    """

    def __init__(self, **kwargs):
        # Placeholder queryset satisfies DRF's not-None assert; get_queryset()
        # supersedes it at request time.
        kwargs.setdefault("queryset", Goal.objects.none())
        super().__init__(**kwargs)

    def get_queryset(self):
        from apps.insights.models import TopicRegistry

        return TopicRegistry.objects.all()


class GoalSerializer(_RehydrateTitleDescriptionMixin, serializers.ModelSerializer):
    """Read/write shape for Goal lifecycle.

    Note: ``migrated_from_document`` is intentionally excluded — it's an
    internal audit pointer that should never be exposed to the agent or UI.
    """

    parent_goal_id = serializers.PrimaryKeyRelatedField(
        source="parent_goal",
        queryset=Goal.objects.all(),
        required=False,
        allow_null=True,
    )
    topic_id = _LazyTopicPKField(
        source="topic",
        required=False,
        allow_null=True,
    )

    class Meta:
        model = Goal
        fields = [
            "id",
            "title",
            "description",
            "pillar",
            "topic_id",
            "target",
            "status",
            "parent_goal_id",
            "target_date",
            "achieved_at",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "achieved_at", "created_at", "updated_at"]

    def validate(self, attrs):
        # Scope parent_goal to the same tenant — protects against cross-tenant linkage.
        tenant = self.context.get("tenant")
        parent = attrs.get("parent_goal")
        if tenant is not None and parent is not None and parent.tenant_id != tenant.id:
            raise serializers.ValidationError({"parent_goal_id": "Parent goal must belong to the same tenant."})
        return attrs

    def create(self, validated_data):
        tenant = self.context["tenant"]
        return Goal.objects.create(tenant=tenant, **validated_data)


class TaskCompactSerializer(serializers.ModelSerializer):
    """Read-only runtime candidates; fetch a task's full detail only on demand."""

    parent_goal = serializers.SerializerMethodField()

    class Meta:
        model = Task
        fields = ["id", "title", "status", "pillar", "due_date", "updated_at", "parent_goal"]

    def get_parent_goal(self, task):
        goal = task.parent_goal
        if goal is None or goal.tenant_id != task.tenant_id:
            return None
        # Runtime titles stay in placeholder space, just like TaskSerializer.
        return {"id": str(goal.id), "title": goal.title}


def resolve_task_projects(tenant, tasks) -> dict[str, dict | None]:
    """Resolve each task's ``related_ref`` project pointer to the owner-facing shape.

    The pointer is written by ``apps.friends.services._mint_member_task`` as either
    a ``SharedGoalStep`` id (the step's project) or a ``shared_goal`` id. Visibility
    and title reuse the project chokepoint's membership helper: the project detail
    endpoint (``apps.friends.services.get_mission_detail``) reads
    ``access.mission_memberships()`` and the owner sees ``SharedGoal.title``
    (``apps.friends.projection.build_mission_status``). Collect every id first so
    this stays a fixed number of queries regardless of task count. Both protected
    reads go through ``access.task_project_refs``, inside one tenant-RLS
    transaction (the tables are FORCE RLS and production uses a transaction pooler).
    """
    import uuid

    out: dict[str, dict | None] = {}
    step_ids: set[uuid.UUID] = set()
    goal_ids: set[uuid.UUID] = set()
    refs: list[tuple[str, str, uuid.UUID]] = []
    for task in tasks:
        task_id = str(task.id)
        out[task_id] = None
        ref = task.related_ref
        if not isinstance(ref, dict):
            continue
        object_type = ref.get("object_type")
        if object_type not in ("SharedGoalStep", "shared_goal"):
            continue
        try:
            object_id = uuid.UUID(str(ref.get("object_id")))
        except (ValueError, TypeError, AttributeError):
            continue
        refs.append((task_id, object_type, object_id))
        if object_type == "SharedGoalStep":
            step_ids.add(object_id)
        else:
            goal_ids.add(object_id)

    if not refs:
        return out

    from apps.friends import access

    step_goals, titles = access.task_project_refs(tenant, step_ids, goal_ids)

    for task_id, object_type, object_id in refs:
        if object_type == "SharedGoalStep":
            goal_id = step_goals.get(object_id)
            if goal_id is None or goal_id not in titles:
                continue
            out[task_id] = {"id": str(goal_id), "title": titles[goal_id], "step_id": str(object_id)}
        elif object_id in titles:
            out[task_id] = {"id": str(object_id), "title": titles[object_id], "step_id": None}
    return out


def _is_shared_task_ref(ref):
    # The project reader uses object_type alone. Never trust a client-supplied
    # pillar to distinguish a private reference from a shared one.
    kind = ref.get("object_type") if isinstance(ref, dict) else None
    if not isinstance(kind, str):
        return False
    return kind.strip().casefold().replace("_", "").replace("-", "") in {
        "sharedgoal",
        "sharedgoalstep",
        "mission",
        "missionstep",
        "project",
        "projectstep",
    }


class TaskSerializer(_RehydrateTitleDescriptionMixin, serializers.ModelSerializer):
    """Read/write shape for Task lifecycle."""

    parent_goal_id = serializers.PrimaryKeyRelatedField(
        source="parent_goal",
        queryset=Goal.objects.all(),
        required=False,
        allow_null=True,
    )
    project = serializers.SerializerMethodField()

    class Meta:
        model = Task
        fields = [
            "id",
            "title",
            "description",
            "pillar",
            "status",
            "due_date",
            "completed_at",
            "parent_goal_id",
            "related_ref",
            "project",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "completed_at", "created_at", "updated_at"]

    def get_project(self, task):
        return self.context.get("task_projects", {}).get(str(task.id))

    def validate_related_ref(self, value):
        # Both Journal and runtime use this serializer. Project services mint
        # or adopt Tasks directly. Omitted fields on PATCH stay untouched.
        stored = getattr(self.instance, "related_ref", None)
        if self.partial and value == {} and _is_shared_task_ref(stored):
            # The runtime sends an empty object when editing unrelated fields.
            # Only the project changes a shared link, so this is "no change".
            raise serializers.SkipField
        if _is_shared_task_ref(stored) or _is_shared_task_ref(value):
            if value == stored:
                # Treat an exact echo like an omitted field on PATCH.
                raise serializers.SkipField
            raise serializers.ValidationError("Manage shared task links from the project.")
        return value

    def to_representation(self, instance):
        data = super().to_representation(instance)
        # Runtime callers do not resolve project refs. Emitting ``project: null``
        # would claim a linked task has no project, so omit the key entirely.
        if "task_projects" not in self.context:
            data.pop("project", None)
        return data

    def validate(self, attrs):
        tenant = self.context.get("tenant")
        parent = attrs.get("parent_goal")
        if tenant is not None and parent is not None and parent.tenant_id != tenant.id:
            raise serializers.ValidationError({"parent_goal_id": "Parent goal must belong to the same tenant."})
        return attrs

    def create(self, validated_data):
        tenant = self.context["tenant"]
        return Task.objects.create(tenant=tenant, **validated_data)
