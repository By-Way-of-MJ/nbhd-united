"""Tests for OpenClaw subscriber tool policy generation."""

from django.test import TestCase

from apps.orchestrator.tool_policy import (
    _STARTER_ALLOW_2026_5_28,
    DENIED_TOOLS,
    STARTER_ALLOW,
    datebook_calendar_deny_overlay,
    generate_tool_config,
    get_allowed_tools,
)


class ToolPolicyTest(TestCase):
    def test_starter_allowlist_has_expected_groups(self):
        """Default version (OPENCLAW_CURRENT_VERSION) resolves to the 5.28 policy."""
        allowed = get_allowed_tools("starter")
        self.assertEqual(allowed, list(_STARTER_ALLOW_2026_5_28))
        self.assertNotIn("group:ui", allowed)
        self.assertNotIn("group:runtime", allowed)
        # Workspace file tools excluded — persistence via journal plugins only
        self.assertNotIn("group:fs", allowed)
        self.assertNotIn("group:memory", allowed)
        self.assertIn("group:plugins", allowed)
        # 5.28 adds the built-in `pdf` tool by name (not a member of any group).
        self.assertIn("pdf", allowed)

    def test_unknown_tier_defaults_to_starter(self):
        self.assertEqual(get_allowed_tools("unknown"), list(_STARTER_ALLOW_2026_5_28))

    def test_policy_denies_runtime_management_tools(self):
        config = generate_tool_config("starter")
        denied = config["deny"]
        for tool in DENIED_TOOLS:
            self.assertIn(tool, denied)

    def test_policy_disables_elevated_tools_for_subscribers(self):
        config = generate_tool_config("starter")
        self.assertEqual(config["elevated"], {"enabled": False})

    def test_cron_tools_not_denied(self):
        """Cron tools must be allowed so users can manage scheduled tasks."""
        config = generate_tool_config("starter")
        denied = config["deny"]
        self.assertNotIn("cron", denied)
        self.assertNotIn("group:automation", denied)

    def test_policy_uses_documented_keys_only(self):
        config = generate_tool_config("starter")
        self.assertNotIn("agent_tool_policy", config)
        self.assertNotIn("exec", config)
        self.assertIn("allow", config)
        self.assertIn("deny", config)
        self.assertIn("elevated", config)

    def test_datebook_calendar_deny_overlay_is_version_pure(self):
        self.assertEqual(
            datebook_calendar_deny_overlay(),
            (
                "nbhd_calendar_list_events",
                "nbhd_calendar_get_freebusy",
            ),
        )
        self.assertNotIn(
            "nbhd_calendar_list_events",
            generate_tool_config("starter")["deny"],
        )


class VersionAwareToolPolicyTest(TestCase):
    """Tool policy must vary by OpenClaw version."""

    def test_2026_4_5_returns_original_allow(self):
        allowed = get_allowed_tools("starter", version="2026.4.5")
        self.assertIn("group:web", allowed)
        self.assertIn("group:plugins", allowed)
        self.assertIn("group:automation", allowed)
        self.assertIn("tts", allowed)
        self.assertIn("image", allowed)
        self.assertNotIn("group:openclaw", allowed)

    def test_2026_4_15_returns_new_allow(self):
        allowed = get_allowed_tools("starter", version="2026.4.15")
        self.assertIn("group:openclaw", allowed)
        self.assertIn("group:plugins", allowed)
        self.assertNotIn("group:web", allowed)
        self.assertNotIn("group:automation", allowed)

    def test_2026_4_15_denies_expanded_list(self):
        from apps.orchestrator.tool_policy import get_denied_tools

        denied = get_denied_tools(version="2026.4.15")
        for tool in (
            "sessions_yield",
            "agents_wait",
            "subagents",
            "message",
            "browser",
            "canvas",
            "nodes",
            "code_execution",
            "music_generate",
            "video_generate",
        ):
            self.assertIn(tool, denied)
        # Original denies still present
        self.assertIn("gateway", denied)
        self.assertIn("sessions_spawn", denied)

    def test_future_version_uses_latest_policy(self):
        allowed = get_allowed_tools("starter", version="2026.5.1")
        self.assertIn("group:openclaw", allowed)

    def test_2026_5_28_allows_pdf_tool(self):
        """The built-in ``pdf`` tool is granted by name at 5.28 (app-uploaded
        PDFs → [Document attached] marker). It is NOT in group:openclaw, so
        earlier policies must NOT grant it."""
        self.assertIn("pdf", get_allowed_tools("starter", version="2026.5.28"))
        self.assertNotIn("pdf", get_allowed_tools("starter", version="2026.5.7"))
        self.assertNotIn("pdf", get_allowed_tools("starter", version="2026.4.15"))

    def test_2026_9_4_denies_background_image_generation(self):
        """image_generate detaches in chat sessions, so the turn ends empty and the
        finished picture has no delivery path (see tool_policy.py)."""
        from apps.orchestrator.tool_policy import get_denied_tools

        self.assertIn("image_generate", get_denied_tools(version="2026.9.4"))
        self.assertIn("web_fetch", get_denied_tools(version="2026.9.4"))
        self.assertIn("pdf", get_allowed_tools("starter", version="2026.9.4"))
        self.assertNotIn("image_generate", get_denied_tools(version="2026.5.28"))

    def test_2026_5_28_denies_web_fetch(self):
        """web_fetch is a member of group:openclaw (in tools.allow) and
        registers by default with no credential gate — reachable fleet-wide
        unless explicitly denied. Confirmed reachable + zero-click-exfil-
        capable in docs/upload-security-threat-model.md P0-0; denied here as
        P0-0b. Earlier versions predate this finding and are NOT retroactively
        changed — same pattern as the pdf/memory-tool version pins above."""
        from apps.orchestrator.tool_policy import get_denied_tools

        self.assertIn("web_fetch", get_denied_tools(version="2026.5.28"))
        self.assertNotIn("web_fetch", get_denied_tools(version="2026.5.7"))
        self.assertNotIn("web_fetch", get_denied_tools(version="2026.4.15"))
        # Sanity: web_fetch is still in tools.allow via group:openclaw — the
        # deny list is what actually blocks it (deny wins over allow in the
        # runtime's policy matcher), matching how group:web/group:openclaw
        # members like `message`/`browser` are allowed-by-group but denied.
        self.assertIn("group:openclaw", get_allowed_tools("starter", version="2026.5.28"))

    def test_backward_compat_module_constants(self):
        self.assertIsInstance(DENIED_TOOLS, tuple)
        self.assertIsInstance(STARTER_ALLOW, tuple)
        self.assertIn("gateway", DENIED_TOOLS)
        self.assertIn("group:web", STARTER_ALLOW)
