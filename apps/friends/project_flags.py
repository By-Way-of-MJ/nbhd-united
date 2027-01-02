"""Whether an account has Projects, and whether its assistant can use the project tools."""

from django.conf import settings


def projects_v2_enabled(tenant) -> bool:
    """Every account has Projects; there is no per-account rollout list.

    ``neighborhood_enabled`` is the separate moderation off switch. The apps still
    read ``projects_v2_enabled`` from ``/tenants/me/`` and treat a missing value as off.
    """
    return getattr(tenant, "id", None) is not None


def project_tools_ready(tenant):
    """The tenant's running image ships the project plugin.

    Projects is open in the app for everyone. The assistant's project tools also
    need the plugin dir in the image, so anything that loads the plugin or tells
    the assistant to call it must ask this instead.
    """
    from apps.orchestrator.image_plugins import image_has_plugin

    plugin_id = str(getattr(settings, "OPENCLAW_PROJECT_TOOLS_PLUGIN_ID", "nbhd-project-tools") or "").strip()
    return projects_v2_enabled(tenant) and image_has_plugin(tenant, plugin_id)


def friends_tools_ready(tenant):
    """The assistant takes part in the Neighborhood AND its image ships the friends plugin."""
    from apps.orchestrator.image_plugins import image_has_plugin

    plugin_id = str(getattr(settings, "OPENCLAW_FRIENDS_PLUGIN_ID", "nbhd-friends-tools") or "").strip()
    return bool(getattr(tenant, "friends_enabled", False)) and image_has_plugin(tenant, plugin_id)
