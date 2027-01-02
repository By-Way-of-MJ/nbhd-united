"""Shared API/tenant-payload rollout gate, using the existing comma-list helper."""

from django.conf import settings

from apps.router.chat_gates import _tenant_allowed, _tenant_id_allowed


def projects_v2_enabled(tenant):
    return _tenant_allowed(tenant, "PROJECTS_V2_TENANT_IDS")


def project_chat_enabled(goal):
    """Checked against the creator so a project is on or off for everyone in it."""
    return _tenant_id_allowed(goal.created_by_id, "PROJECT_CHAT_TENANT_IDS")


def project_tools_ready(tenant):
    """Projects v2 is on AND the tenant's running image ships the project plugin.

    The rollout flag alone opens Projects in the app. The assistant's project
    tools also need the plugin dir in the image, so anything that loads the
    plugin or tells the assistant to call it must ask this instead.
    """
    from apps.orchestrator.image_plugins import image_has_plugin

    plugin_id = str(getattr(settings, "OPENCLAW_PROJECT_TOOLS_PLUGIN_ID", "nbhd-project-tools") or "").strip()
    return projects_v2_enabled(tenant) and image_has_plugin(tenant, plugin_id)


def friends_tools_ready(tenant):
    """The assistant takes part in the Neighborhood AND its image ships the friends plugin."""
    from apps.orchestrator.image_plugins import image_has_plugin

    plugin_id = str(getattr(settings, "OPENCLAW_FRIENDS_PLUGIN_ID", "nbhd-friends-tools") or "").strip()
    return bool(getattr(tenant, "friends_enabled", False)) and image_has_plugin(tenant, plugin_id)
