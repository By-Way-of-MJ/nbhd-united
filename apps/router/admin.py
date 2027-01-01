from django.contrib import admin
from django.utils import timezone

from .models import AssistantReplyReport


@admin.register(AssistantReplyReport)
class AssistantReplyReportAdmin(admin.ModelAdmin):
    list_display = ("id", "kind", "reason", "status", "created_at", "resolved_at", "tenant_id")
    list_filter = ("status", "kind", "reason")
    fields = (
        "id",
        "tenant_id",
        "user_id",
        "kind",
        "app_message_id",
        "proactive_id",
        "reason",
        "detail",
        "status",
        "created_at",
        "resolved_at",
    )
    readonly_fields = (
        "id",
        "tenant_id",
        "user_id",
        "kind",
        "app_message_id",
        "proactive_id",
        "reason",
        "detail",
        "status",
        "created_at",
        "resolved_at",
    )
    ordering = ("-created_at",)
    actions = ("mark_reviewed", "mark_dismissed")

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    @admin.action(description="Mark reviewed", permissions=["change"])
    def mark_reviewed(self, request, queryset):
        updated = queryset.update(status="reviewed", resolved_at=timezone.now())
        self.message_user(request, f"Marked {updated} report(s) reviewed.")

    @admin.action(description="Mark dismissed", permissions=["change"])
    def mark_dismissed(self, request, queryset):
        updated = queryset.update(status="dismissed", resolved_at=timezone.now())
        self.message_user(request, f"Marked {updated} report(s) dismissed.")
