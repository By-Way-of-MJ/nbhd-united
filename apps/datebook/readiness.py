def datebook_tools_in_image(tenant) -> bool:
    """The tenant's running image reported shipping the datebook plugin."""

    from django.conf import settings

    from apps.orchestrator.image_plugins import image_has_plugin

    plugin_id = str(getattr(settings, "OPENCLAW_DATEBOOK_PLUGIN_ID", "nbhd-datebook-tools") or "").strip()
    return image_has_plugin(tenant, plugin_id)


def datebook_delivery_ready(tenant) -> bool:
    """Gate agent-facing runtime, envelope, and config surfaces.

    Consumer registration and sync/command endpoints use their narrower
    bootstrap gates and must not call this manifest-aware helper.
    """

    return bool(
        tenant
        and tenant.datebook_enabled
        and (tenant.datebook_events_consent_at or tenant.datebook_reminders_consent_at)
        and datebook_tools_in_image(tenant)
    )
