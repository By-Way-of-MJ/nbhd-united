/**
 * NBHD Activity Stream Plugin
 *
 * The producer half of the agent activity stream (see nbhd-ios/HER_SIRI_ARCHITECTURE.md
 * §4.3). As the agent works a turn, this narrates what it's doing — "checking your
 * journal", "checking your finances", "composing" — so a polling client can show real
 * activity instead of an opaque spinner (and the iOS-27 Siri Live Activity can map it
 * to progress.localizedDescription).
 *
 * Mechanism: `before_tool_call` → POST {phase:"tool", detail} ; `before_agent_finalize`
 * → POST {phase:"composing"} to the control-plane progress endpoint
 * (`/api/v1/internal/runtime/<tenant>/chat/progress/`). The hook event carries only
 * the OpenClaw run (not the inbound client_msg_id), so the POST omits client_msg_id and
 * the control plane narrates the tenant's in-flight turn (turns are serialized per
 * container; only app/Siri turns create the row it updates — so a Telegram/LINE turn is
 * a harmless no-op there).
 *
 * Finished tools: `after_tool_call` also posts `{phase:"tool", detail, step:{kind, ok}}` so the
 * server can record an ordered list of completed steps (kind is mapped from the real tool id;
 * silent wrapper/housekeeping tools send none). Only phase, detail, session_key and step are sent.
 *
 * Fail-soft + non-blocking: `before_tool_call` is FAIL-CLOSED (a throw blocks the tool),
 * so the POST is fire-and-forget (never awaited, never throws) and the hook always
 * returns undefined. Opt-in: dormant unless the plugin is enabled
 * (OPENCLAW_ACTIVITY_STREAM_PLUGIN_ID) so it adds no fleet load until the client consumes
 * `phase`. Hook contract matches nbhd-routing-context (api.on before_tool_call /
 * before_agent_finalize, verified against openclaw 2026.5.7 hook-types).
 */

const DEFAULT_REQUEST_TIMEOUT_MS = 4000;

// The toolSearch meta-tool the model invokes to run a catalog tool by id (mode:"tools",
// the fleet default): a real tool call arrives as tool_call({id:"nbhd_journal_add"}).
const TOOL_DISPATCH_META = "tool_call";

// Exact tool id → step kind (server STEP_LABELS owns the display text).
export const STEP_KINDS = {
  "journal": ["nbhd_journal_query", "nbhd_journal_search", "nbhd_journal_template_get", "nbhd_daily_note_get", "nbhd_document_get", "nbhd_document_list_ingestions", "nbhd_memory_get", "memory_search", "memory_get"],
  "journal_saved": ["nbhd_journal_evening_checkin", "nbhd_journal_template_update", "nbhd_daily_note_append", "nbhd_daily_note_set_section", "nbhd_document_append", "nbhd_document_put", "nbhd_document_keep", "nbhd_document_forget", "nbhd_memory_update", "nbhd_weekly_review_create"],
  "finance": ["nbhd_finance_list_accounts", "nbhd_finance_summary", "nbhd_finance_calculate_payoff", "nbhd_gravity_query"],
  "finance_saved": ["nbhd_finance_add_account", "nbhd_finance_archive_account", "nbhd_finance_unarchive_account", "nbhd_finance_record_payment", "nbhd_finance_update_balance"],
  "fitness": ["nbhd_fuel_audit", "nbhd_fuel_get_plan", "nbhd_fuel_get_workout", "nbhd_fuel_search_exercises", "nbhd_fuel_summary"],
  "fitness_saved": ["nbhd_fuel_create_plan", "nbhd_fuel_delete_body_weight", "nbhd_fuel_delete_plan", "nbhd_fuel_delete_workout", "nbhd_fuel_log_body_weight", "nbhd_fuel_log_sleep", "nbhd_fuel_log_workout", "nbhd_fuel_update_plan", "nbhd_fuel_update_profile", "nbhd_fuel_update_workout"],
  "tasks": ["nbhd_task_get", "nbhd_task_list", "nbhd_goal_get", "nbhd_goal_list", "nbhd_purpose_list"],
  "tasks_saved": ["nbhd_task_complete", "nbhd_task_create", "nbhd_task_defer", "nbhd_task_delete", "nbhd_task_skip", "nbhd_task_update", "nbhd_goal_abandon", "nbhd_goal_achieve", "nbhd_goal_create", "nbhd_goal_update", "nbhd_purpose_confirm", "nbhd_purpose_link_goal", "nbhd_purpose_update"],
  "schedule": ["nbhd_cron_list_reminders"],
  "schedule_saved": ["nbhd_cron_cancel_reminder", "nbhd_cron_create_domain_summary", "nbhd_cron_create_pure_reminder", "nbhd_cron_create_quote_user_intent"],
  "calendar": ["nbhd_calendar_get_freebusy", "nbhd_calendar_list_events", "nbhd_datebook_read"],
  "calendar_saved": ["nbhd_datebook_add_event", "nbhd_datebook_add_apple_reminder"],
  "insights": ["nbhd_insights_baseline", "nbhd_insights_compare", "nbhd_insights_history", "nbhd_insights_list", "nbhd_insights_signals", "nbhd_insights_snapshot", "nbhd_lesson_search", "nbhd_lessons_pending", "nbhd_constellation_notes", "nbhd_yesterdays_signals"],
  "insights_saved": ["nbhd_insights_confirm", "nbhd_insights_record", "nbhd_insights_refute"],
  "search": ["web_search", "nbhd_reddit_digest", "nbhd_reddit_my_activity"],
  "mail": ["nbhd_gmail_get_message_detail", "nbhd_gmail_list_messages"],
  "weather": ["nbhd_weather_briefing"],
  "places": ["nbhd_places_search"],
  "meals": ["nbhd_get_meal_plan", "nbhd_generate_meal_plan"],
  "projects": ["nbhd_mission_context", "nbhd_project_context", "nbhd_neighborhood_context"],
  "projects_saved": ["nbhd_step_prep_save"],
  "projects_draft": ["nbhd_project_draft", "nbhd_project_propose_change", "nbhd_propose_mission_task"],
};

// Wrappers and housekeeping: never make a step.
export const SILENT_TOOLS = new Set([
  "tool_call", "tool_search", "tool_describe", "tool_search_code", "nbhd_current_status", "nbhd_journal_context",
  "nbhd_dismiss_timezone_offer", "nbhd_get_preferred_model_state", "nbhd_set_preferred_model",
  "nbhd_hold_topic", "nbhd_release_hold", "nbhd_insights_voice_pref_list", "nbhd_insights_voice_pref_set",
  "nbhd_platform_issue_report", "nbhd_reconcile_scan", "nbhd_record_commitment", "nbhd_reddit_status",
  "nbhd_send_to_user", "nbhd_session_mark_processed", "nbhd_sessions_pending", "nbhd_sessions_recent",
  "nbhd_step_prep_report", "nbhd_tour_guide", "nbhd_update_profile", "nbhd_update_situation", "nbhd_workspace_create",
  "nbhd_workspace_delete", "nbhd_workspace_list", "nbhd_workspace_update", "nbhd_lesson_suggest", "nbhd_purpose_propose", "sessions_spawn", "subagents",
]);

const TOOL_ID_TO_KIND = new Map();
for (const [kind, ids] of Object.entries(STEP_KINDS)) {
  for (const id of ids) TOOL_ID_TO_KIND.set(id, kind);
}

const CALENDAR_SAVED_FAILURE_STATES = new Set([
  "failed",
  "denied",
  "cancelled",
  "expired",
  "command_expired",
  "stale_review",
  "undeliverable",
  "daily_command_cap",
  "datebook_disabled",
  "scope_not_enabled",
]);

const SCHEDULE_SAVED_PENDING_STATES = new Set(["pending_approval", "approval_undeliverable"]);

// Pure mapping (exported for tests): a finished tool event → {kind, ok} or null (no step).
// Uses the reported toolName (not realToolId): the tool_call wrapper is silent, the real
// inner tool arrives once under its own id.
export function stepForEvent(event) {
  const id = asTrimmedString(event && event.toolName).toLowerCase();
  if (!id || SILENT_TOOLS.has(id)) return null;

  const result = asObject(event && event.result);
  const details = asObject(result.details);
  const json = asObject(details.json);

  let kind = TOOL_ID_TO_KIND.get(id) || "other";
  if (id === "nbhd_finance_calculate_payoff") {
    const params = asObject(event && event.params);
    kind = params.save === true ? "finance_saved" : "finance";
  }

  // "Shall I?" is a question, not a change and not a failure. The 409 form
  // of the same answer also carries `error: "confirmation_required"`.
  if (json.status === "confirmation_required" || json.status === "confirm_required") return null;

  // Places search keeps `reason` when it drops the error field on 429/503.
  if (id === "nbhd_places_search" && json.verified === false && asTrimmedString(json.reason) !== "") {
    return { kind, ok: false };
  }

  if (id === "nbhd_weather_briefing" && (json.status === "no_location" || json.status === "unavailable")) {
    return { kind, ok: false };
  }

  const failed =
    asTrimmedString(event && event.error) !== "" ||
    details.status === "error" ||
    Boolean(details.error) ||
    Boolean(json.error) ||
    details.ok === false ||
    json.ok === false;

  if (failed) return { kind, ok: false };

  if (kind === "calendar_saved") {
    if (details.state === "executed") return { kind, ok: true };
    if (CALENDAR_SAVED_FAILURE_STATES.has(details.state)) return { kind, ok: false };
    return null;
  }

  if (kind === "schedule_saved") {
    if (SCHEDULE_SAVED_PENDING_STATES.has(json.state)) return null;
    if (json.execution === "failed") return { kind, ok: false };
    if (json.execution === "queued") return null;
  }

  return { kind, ok: true };
}

// tool-id substring → friendly spoken phrase. First match wins; order matters.
const TOOL_PHRASES = [
  [/journal|note|daily|reflect/, "checking your journal"],
  [/finance|money|account|payment|transaction|budget|expense/, "checking your finances"],
  [/fuel|workout|exercise|weight|body|fitness/, "looking at your fitness"],
  [/task|goal|agenda|todo|reminder/, "checking your tasks and goals"],
  [/cron|schedule/, "checking your schedule"],
  [/calendar|event/, "checking your calendar"],
  [/contact|people|person/, "checking your contacts"],
  [/lesson|insight/, "reviewing your insights"],
  [/search|web|reddit|browse/, "searching"],
];

function asObject(value) {
  return value && typeof value === "object" && !Array.isArray(value) ? value : {};
}

function asTrimmedString(value) {
  return typeof value === "string" ? value.trim() : "";
}

// The real tool id being dispatched: tool_call({id}) → its id; otherwise toolName.
export function realToolId(event) {
  const name = asTrimmedString(event && event.toolName);
  if (name === TOOL_DISPATCH_META) {
    const p = (event && event.params) || {};
    const raw = p.id ?? p.toolId ?? p.tool ?? p.name ?? "";
    return typeof raw === "string" ? raw.trim() : "";
  }
  return name;
}

// Pure mapping (exported for tests): event → {phase, detail} or null (don't emit).
export function phaseForEvent(event) {
  const id = realToolId(event).toLowerCase();
  if (!id) return null;
  // The catalog meta-tools are the model "looking for a tool" — report as thinking.
  if (id === "tool_search" || id === "tool_describe") {
    return { phase: "thinking", detail: "" };
  }
  for (const [re, phrase] of TOOL_PHRASES) {
    if (re.test(id)) return { phase: "tool", detail: phrase };
  }
  return { phase: "tool", detail: "working on it" };
}

function getRuntimeConfig() {
  const apiBaseUrl = asTrimmedString(process.env.NBHD_API_BASE_URL).replace(/\/+$/, "");
  const tenantId = asTrimmedString(process.env.NBHD_TENANT_ID);
  const internalKey = asTrimmedString(process.env.NBHD_INTERNAL_API_KEY);
  if (!apiBaseUrl || !tenantId || !internalKey) return null;
  return { apiBaseUrl, tenantId, internalKey };
}

// Fire-and-forget POST. Returns a promise so callers can `void` it; never rejects.
export async function postProgress(phase, detail, api, sessionKey, step) {
  const cfg = getRuntimeConfig();
  if (!cfg) return;
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), DEFAULT_REQUEST_TIMEOUT_MS);
  try {
    const url = new URL(
      `/api/v1/internal/runtime/${encodeURIComponent(cfg.tenantId)}/chat/progress/`,
      cfg.apiBaseUrl,
    );
    await fetch(url, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-NBHD-Internal-Key": cfg.internalKey,
        "X-NBHD-Tenant-Id": cfg.tenantId,
      },
      body: JSON.stringify({
        phase,
        detail: detail || "",
        ...(sessionKey ? { session_key: sessionKey } : {}),
        ...(step ? { step } : {}),
      }),
      signal: controller.signal,
    });
  } catch (err) {
    // Best-effort narration — a failed/slow progress ping must never affect the turn.
    if (api && api.logger) {
      try {
        api.logger.debug(`nbhd-activity-stream: progress post failed: ${err && err.message}`);
      } catch (_ignored) {
        // logging must never escalate
      }
    }
  } finally {
    clearTimeout(timer);
  }
}

export default function register(api) {
  if (!api || typeof api.on !== "function") {
    return;
  }
  api.logger.warn("NBHD activity-stream plugin registered");

  // Narrate each tool the agent reaches for. FAIL-CLOSED hook → fire-and-forget,
  // never throw, always return undefined (never block a real tool call).
  api.on("before_tool_call", (event, ctx) => {
    try {
      const p = phaseForEvent(event);
      if (p) void postProgress(p.phase, p.detail, api, ctx?.sessionKey);
    } catch (_ignored) {
      // never let narration break a tool call
    }
    return undefined;
  });

  // A tool finished → record one completed step (phase "tool", detail + {kind, ok}).
  // Never sends the tool name, params, result or error text.
  api.on("after_tool_call", (event, ctx) => {
    try {
      const runId = asTrimmedString((ctx && ctx.runId) || (event && event.runId));
      if (runId.startsWith("announce:")) return undefined;
      const step = stepForEvent(event);
      if (step) {
        const p = phaseForEvent(event) || { phase: "tool", detail: "" };
        void postProgress("tool", p.detail, api, ctx?.sessionKey, step);
      }
    } catch (_ignored) {
      // never let narration break a tool call
    }
    return undefined;
  });

  // The agent is wrapping up → "composing". Return undefined so we never interfere
  // with the output-guard plugin's revise/finalize decision.
  api.on("before_agent_finalize", (_event, ctx) => {
    try {
      void postProgress("composing", "", api, ctx?.sessionKey);
    } catch (_ignored) {
      // no-op
    }
    return undefined;
  });
}
