import assert from "node:assert/strict";
import { test } from "node:test";

import { phaseForEvent, realToolId, postProgress } from "./index.js";

test("realToolId unwraps tool_call dispatch to the real id", () => {
  assert.equal(realToolId({ toolName: "tool_call", params: { id: "nbhd_journal_add" } }), "nbhd_journal_add");
  assert.equal(realToolId({ toolName: "tool_call", params: { name: "nbhd_finance_summary" } }), "nbhd_finance_summary");
  assert.equal(realToolId({ toolName: "nbhd_fuel_log_workout" }), "nbhd_fuel_log_workout");
  assert.equal(realToolId({}), "");
});

test("phaseForEvent maps tool families to friendly phrases", () => {
  assert.deepEqual(phaseForEvent({ toolName: "tool_call", params: { id: "nbhd_journal_search" } }), {
    phase: "tool",
    detail: "checking your journal",
  });
  assert.deepEqual(phaseForEvent({ toolName: "tool_call", params: { id: "nbhd_finance_record_payment" } }), {
    phase: "tool",
    detail: "checking your finances",
  });
  assert.deepEqual(phaseForEvent({ toolName: "nbhd_fuel_summary" }), {
    phase: "tool",
    detail: "looking at your fitness",
  });
  assert.deepEqual(phaseForEvent({ toolName: "nbhd_task_list" }), {
    phase: "tool",
    detail: "checking your tasks and goals",
  });
});

test("phaseForEvent treats catalog meta-tools as thinking", () => {
  assert.deepEqual(phaseForEvent({ toolName: "tool_search" }), { phase: "thinking", detail: "" });
  assert.deepEqual(phaseForEvent({ toolName: "tool_describe" }), { phase: "thinking", detail: "" });
});

test("phaseForEvent falls back to a generic phrase for unknown tools", () => {
  assert.deepEqual(phaseForEvent({ toolName: "some_unknown_tool" }), { phase: "tool", detail: "working on it" });
});

test("phaseForEvent returns null when there is no tool id", () => {
  assert.equal(phaseForEvent({}), null);
  assert.equal(phaseForEvent({ toolName: "tool_call", params: {} }), null);
});

test("postProgress is a no-op (never throws) when runtime env is unset", async () => {
  const prev = {
    base: process.env.NBHD_API_BASE_URL,
    tenant: process.env.NBHD_TENANT_ID,
    key: process.env.NBHD_INTERNAL_API_KEY,
  };
  delete process.env.NBHD_API_BASE_URL;
  delete process.env.NBHD_TENANT_ID;
  delete process.env.NBHD_INTERNAL_API_KEY;
  try {
    // Must resolve without throwing and without attempting a fetch.
    await postProgress("tool", "checking your journal", { logger: { debug() {} } });
  } finally {
    if (prev.base !== undefined) process.env.NBHD_API_BASE_URL = prev.base;
    if (prev.tenant !== undefined) process.env.NBHD_TENANT_ID = prev.tenant;
    if (prev.key !== undefined) process.env.NBHD_INTERNAL_API_KEY = prev.key;
  }
});

// --- Step reporting (after_tool_call) ---

import { readFileSync } from "node:fs";

import * as plugin from "./index.js";

const REAL_FIXTURE = JSON.parse(
  readFileSync(
    new URL("../nbhd-journal-tools/subagent-bridge/fixtures/completion-2026.9.4.json", import.meta.url),
    "utf8",
  ),
);

function assertStepExports() {
  assert.equal(typeof plugin.stepForEvent, "function", "stepForEvent must be exported");
  assert.equal(typeof plugin.STEP_KINDS, "object", "STEP_KINDS must be exported");
  assert.equal(typeof plugin.SILENT_TOOLS, "object", "SILENT_TOOLS must be exported");
}

test("stepForEvent maps known tool ids to their kind and marks success", () => {
  assertStepExports();
  assert.deepEqual(plugin.stepForEvent({ toolName: "nbhd_journal_search" }), { kind: "journal", ok: true });
  assert.deepEqual(plugin.stepForEvent({ toolName: "nbhd_daily_note_append" }), { kind: "journal_saved", ok: true });
  assert.deepEqual(plugin.stepForEvent({ toolName: "web_search" }), { kind: "search", ok: true });
  assert.deepEqual(plugin.stepForEvent({ toolName: "Some_Unknown_Tool" }), { kind: "other", ok: true });
});

test("stepForEvent returns null for the tool_call wrapper and every silent tool", () => {
  assertStepExports();
  assert.equal(plugin.stepForEvent({ toolName: "tool_call", params: { id: "nbhd_journal_search" } }), null);
  for (const id of plugin.SILENT_TOOLS) {
    assert.equal(plugin.stepForEvent({ toolName: id, params: { id: "nbhd_journal_search" } }), null, id);
  }
});

test("stepForEvent decides ok from recorded fixture events and error fields", () => {
  assertStepExports();
  const rejected = REAL_FIXTURE.rejected_spawn.event;
  assert.deepEqual(
    plugin.stepForEvent({ ...rejected, toolName: "nbhd_journal_search" }),
    { kind: "journal", ok: false },
  );
  const accepted = REAL_FIXTURE.accepted_spawn.event;
  assert.deepEqual(
    plugin.stepForEvent({ ...accepted, toolName: "nbhd_journal_search" }),
    { kind: "journal", ok: true },
  );
  // sessions_spawn itself is silent (housekeeping), so a plain copy yields no step.
  assert.equal(plugin.stepForEvent(accepted), null);
  assert.equal(plugin.stepForEvent({ toolName: "web_search", error: "boom" }).ok, false);
  assert.equal(plugin.stepForEvent({ toolName: "web_search", error: undefined }).ok, true);
  assert.equal(plugin.stepForEvent({ toolName: "web_search", result: { details: { status: "error" } } }).ok, false);
});

test("no tool id is listed under two kinds or in both STEP_KINDS and SILENT_TOOLS", () => {
  assertStepExports();
  const seen = new Map();
  for (const [kind, ids] of Object.entries(plugin.STEP_KINDS)) {
    assert.ok(Array.isArray(ids), `${kind} must list an array of ids`);
    for (const id of ids) {
      assert.equal(seen.has(id), false, `${id} listed under ${seen.get(id)} and ${kind}`);
      seen.set(id, kind);
      assert.equal(plugin.SILENT_TOOLS.has(id), false, `${id} is both a step kind and silent`);
    }
  }
  assert.ok(plugin.SILENT_TOOLS instanceof Set, "SILENT_TOOLS must be a Set");
});

test("every STEP_KINDS kind is a key in server STEP_LABELS", () => {
  assertStepExports();
  // This keeps the two sides from drifting.
  const serverSource = readFileSync(
    new URL("../../../../apps/router/chat_steps.py", import.meta.url),
    "utf8",
  );
  for (const kind of Object.keys(plugin.STEP_KINDS)) {
    assert.ok(serverSource.includes(`"${kind}": {`), `${kind} missing from server STEP_LABELS`);
  }
});

function withPluginHarness(t, fetchImpl, { requireAfter = true } = {}) {
  const prevEnv = {
    base: process.env.NBHD_API_BASE_URL,
    tenant: process.env.NBHD_TENANT_ID,
    key: process.env.NBHD_INTERNAL_API_KEY,
  };
  const prevFetch = globalThis.fetch;
  process.env.NBHD_API_BASE_URL = "https://api.example.test";
  process.env.NBHD_TENANT_ID = "tenant-1";
  process.env.NBHD_INTERNAL_API_KEY = "internal-key-1";
  globalThis.fetch = fetchImpl;
  t.after(() => {
    globalThis.fetch = prevFetch;
    if (prevEnv.base === undefined) delete process.env.NBHD_API_BASE_URL; else process.env.NBHD_API_BASE_URL = prevEnv.base;
    if (prevEnv.tenant === undefined) delete process.env.NBHD_TENANT_ID; else process.env.NBHD_TENANT_ID = prevEnv.tenant;
    if (prevEnv.key === undefined) delete process.env.NBHD_INTERNAL_API_KEY; else process.env.NBHD_INTERNAL_API_KEY = prevEnv.key;
  });
  const handlers = {};
  const api = {
    logger: { warn() {}, debug() {} },
    on(name, fn) {
      handlers[name] = fn;
    },
  };
  plugin.default(api);
  if (requireAfter) {
    assert.equal(typeof handlers.after_tool_call, "function", "after_tool_call handler must be registered");
  }
  return { handlers, api };
}

test("after_tool_call sends exactly one progress request with step and leaks no event text", async (t) => {
  const calls = [];
  const { handlers } = withPluginHarness(t, (url, init) => {
    calls.push({ url: String(url), init });
    return Promise.resolve({ ok: true });
  });
  const event = {
    toolName: "nbhd_journal_search",
    params: { query: "SECRET_PARAM_TEXT" },
    result: { content: [{ type: "text", text: "SECRET_RESULT_TEXT" }], details: {} },
    error: "",
    toolCallId: "call-1",
    durationMs: 12,
  };
  const returned = handlers.after_tool_call(event, { sessionKey: "session-abc" });
  assert.equal(returned, undefined);
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(calls.length, 1);
  const body = JSON.parse(calls[0].init.body);
  assert.deepEqual(body, {
    phase: "tool",
    detail: "checking your journal",
    session_key: "session-abc",
    step: { kind: "journal", ok: true },
  });
  const rawBody = calls[0].init.body;
  assert.equal(rawBody.includes("SECRET_PARAM_TEXT"), false);
  assert.equal(rawBody.includes("SECRET_RESULT_TEXT"), false);
});

test("after_tool_call leaks no params, result or error text and skips silent tools", async (t) => {
  const calls = [];
  const { handlers } = withPluginHarness(t, (url, init) => {
    calls.push({ url: String(url), init });
    return Promise.resolve({ ok: true });
  });
  handlers.after_tool_call(
    {
      toolName: "web_search",
      params: { secret: "SECRET_PARAM_TOKEN" },
      result: { content: [{ text: "SECRET_RESULT_TOKEN" }], details: {} },
      error: "SECRET_ERROR_TOKEN",
    },
    { sessionKey: "session-xyz" },
  );
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(calls.length, 1);
  const body = JSON.parse(calls[0].init.body);
  assert.deepEqual(Object.keys(body).sort(), ["detail", "phase", "session_key", "step"]);
  assert.deepEqual(body.step, { kind: "search", ok: false });
  assert.equal(calls[0].init.body.includes("SECRET_"), false);

  const wrapperReturn = handlers.after_tool_call(
    { toolName: "tool_call", params: { id: "nbhd_journal_search" } },
    { sessionKey: "session-xyz" },
  );
  assert.equal(wrapperReturn, undefined);
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(calls.length, 1, "silent wrapper tool must not post a step");
});

test("after_tool_call returns undefined and never throws on rejected fetch or missing event/ctx", async (t) => {
  const { handlers } = withPluginHarness(t, () => Promise.reject(new Error("network down")));
  assert.doesNotThrow(() => {
    assert.equal(handlers.after_tool_call({ toolName: "web_search" }, { sessionKey: "s" }), undefined);
    assert.equal(handlers.after_tool_call(undefined, { sessionKey: "s" }), undefined);
    assert.equal(handlers.after_tool_call({ toolName: "web_search" }, undefined), undefined);
  });
  await new Promise((resolve) => setImmediate(resolve));
});

test("before_tool_call still posts a body with no step key", async (t) => {
  const calls = [];
  const { handlers } = withPluginHarness(t, (url, init) => {
    calls.push({ url: String(url), init });
    return Promise.resolve({ ok: true });
  }, { requireAfter: false });
  assert.equal(typeof handlers.before_tool_call, "function");
  const returned = handlers.before_tool_call(
    { toolName: "nbhd_journal_search" },
    { sessionKey: "session-before" },
  );
  assert.equal(returned, undefined);
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(calls.length, 1);
  const body = JSON.parse(calls[0].init.body);
  assert.equal(Object.prototype.hasOwnProperty.call(body, "step"), false);
  assert.deepEqual(body, {
    phase: "tool",
    detail: "checking your journal",
    session_key: "session-before",
  });
});

// --- Honest steps: real failure shapes, guards, moved kinds ---

import registerFuelTools from "../nbhd-fuel-tools/index.js";
import registerDatebookTools from "../nbhd-datebook-tools/index.js";

function useStepRuntimeEnv(t) {
  const prev = {
    base: process.env.NBHD_API_BASE_URL,
    tenant: process.env.NBHD_TENANT_ID,
    key: process.env.NBHD_INTERNAL_API_KEY,
  };
  process.env.NBHD_API_BASE_URL = "https://runtime.step-shapes.test";
  process.env.NBHD_TENANT_ID = "tenant-step-shapes";
  process.env.NBHD_INTERNAL_API_KEY = "internal-key-step-shapes";
  t.after(() => {
    if (prev.base === undefined) delete process.env.NBHD_API_BASE_URL;
    else process.env.NBHD_API_BASE_URL = prev.base;
    if (prev.tenant === undefined) delete process.env.NBHD_TENANT_ID;
    else process.env.NBHD_TENANT_ID = prev.tenant;
    if (prev.key === undefined) delete process.env.NBHD_INTERNAL_API_KEY;
    else process.env.NBHD_INTERNAL_API_KEY = prev.key;
  });
}

function fetchStepResponse(log, status, body) {
  const text = JSON.stringify(body);
  return async (url, init) => {
    log.push({ url: String(url), init });
    return {
      ok: status >= 200 && status < 300,
      status,
      statusText: status >= 200 && status < 300 ? "OK" : "Error",
      headers: { get: () => null },
      async text() {
        return text;
      },
      async json() {
        return JSON.parse(text);
      },
    };
  };
}

async function loadRealPluginTools(
  registerFn,
  toolContext = { messageChannel: "ios" },
  pluginConfig = {},
) {
  const tools = new Map();
  const api = {
    pluginConfig: { apiBaseUrl: "https://runtime.step-shapes.test", ...pluginConfig },
    registerTool(definition) {
      const resolved = typeof definition === "function" ? definition(toolContext) : definition;
      if (resolved && typeof resolved.name === "string") tools.set(resolved.name, resolved);
    },
    on() {},
    logger: { info() {}, warn() {}, error() {}, debug() {} },
  };
  const originalLog = console.log;
  console.log = () => {};
  try {
    await registerFn(api);
  } finally {
    console.log = originalLog;
  }
  return tools;
}

async function runToolQuietly(tool, callId, params) {
  const originalLog = console.log;
  console.log = () => {};
  try {
    return await tool.execute(callId, params);
  } finally {
    console.log = originalLog;
  }
}

test("real fuel plugin failure payload is a failed fitness_saved step and success is ok", async (t) => {
  useStepRuntimeEnv(t);
  const prevFetch = globalThis.fetch;
  t.after(() => {
    globalThis.fetch = prevFetch;
  });
  const tools = await loadRealPluginTools(registerFuelTools);
  const tool = tools.get("nbhd_fuel_log_workout");
  assert.ok(tool, "nbhd_fuel_log_workout must be registered");
  const calls = [];

  globalThis.fetch = fetchStepResponse(calls, 400, {
    error: "validation_failed",
    detail: "workout is invalid",
  });
  const failed = await runToolQuietly(tool, "fuel-failed", { activity: "Arms" });
  assert.equal(calls.length, 1, "failed fuel save must reach fetch");
  assert.deepEqual(
    plugin.stepForEvent({ toolName: "nbhd_fuel_log_workout", result: failed }),
    { kind: "fitness_saved", ok: false },
  );

  globalThis.fetch = fetchStepResponse(calls, 200, { ok: true, workout: { id: "w-1" } });
  const saved = await runToolQuietly(tool, "fuel-saved", { activity: "Arms" });
  assert.equal(calls.length, 2, "successful fuel save must reach fetch");
  assert.deepEqual(
    plugin.stepForEvent({ toolName: "nbhd_fuel_log_workout", result: saved }),
    { kind: "fitness_saved", ok: true },
  );
});

test("real datebook plugin create states map to pending null, executed ok, denied failed", async (t) => {
  useStepRuntimeEnv(t);
  const prevFetch = globalThis.fetch;
  t.after(() => {
    globalThis.fetch = prevFetch;
  });
  const tools = await loadRealPluginTools(registerDatebookTools, { messageChannel: "ios" });
  const tool = tools.get("nbhd_datebook_add_event");
  assert.ok(tool, "nbhd_datebook_add_event must be registered");
  const calls = [];
  const item = (title) => ({
    title,
    time: { kind: "all_day", start_date: "2099-01-01", end_date_exclusive: "2099-01-02" },
  });

  for (const [state, status, expected] of [
    ["approval_pending", 202, null],
    ["executed", 200, { kind: "calendar_saved", ok: true }],
    ["denied", 200, { kind: "calendar_saved", ok: false }],
  ]) {
    globalThis.fetch = fetchStepResponse(calls, status, {
      state,
      approval_surface: "app",
      command_id: `cmd-${state}`,
    });
    const before = calls.length;
    const result = await runToolQuietly(tool, `datebook-${state}`, {
      items: [item(`Plan ${state}`)],
      direct_user_originated: true,
    });
    assert.equal(calls.length, before + 1, `datebook ${state} must reach fetch`);
    assert.deepEqual(
      plugin.stepForEvent({ toolName: "nbhd_datebook_add_event", result }),
      expected,
      state,
    );
  }
});

const CALENDAR_SAVED_STATES = [
  ["executed", { kind: "calendar_saved", ok: true }],
  ["failed", { kind: "calendar_saved", ok: false }],
  ["denied", { kind: "calendar_saved", ok: false }],
  ["cancelled", { kind: "calendar_saved", ok: false }],
  ["expired", { kind: "calendar_saved", ok: false }],
  ["command_expired", { kind: "calendar_saved", ok: false }],
  ["stale_review", { kind: "calendar_saved", ok: false }],
  ["undeliverable", { kind: "calendar_saved", ok: false }],
  ["daily_command_cap", { kind: "calendar_saved", ok: false }],
  ["datebook_disabled", { kind: "calendar_saved", ok: false }],
  ["scope_not_enabled", { kind: "calendar_saved", ok: false }],
  ["approval_pending", null],
  ["some_unknown_state", null],
];

for (const [state, expected] of CALENDAR_SAVED_STATES) {
  test(`calendar_saved details.state=${state} -> ${JSON.stringify(expected)}`, () => {
    assert.deepEqual(
      plugin.stepForEvent({
        toolName: "nbhd_datebook_add_event",
        result: { details: { state } },
      }),
      expected,
    );
  });
}

test("calendar_saved with no details.state -> null", () => {
  assert.equal(
    plugin.stepForEvent({ toolName: "nbhd_datebook_add_event", result: { details: {} } }),
    null,
  );
  assert.equal(plugin.stepForEvent({ toolName: "nbhd_datebook_add_event" }), null);
});

test("rule 1 failure beats a calendar_saved state", () => {
  assert.deepEqual(
    plugin.stepForEvent({
      toolName: "nbhd_datebook_add_event",
      result: { details: { state: "executed", json: { error: "boom" } } },
    }),
    { kind: "calendar_saved", ok: false },
  );
});

const SCHEDULE_SAVED_CASES = [
  ["json.state pending_approval", { details: { json: { state: "pending_approval" } } }, null],
  [
    "json.state approval_undeliverable",
    { details: { json: { state: "approval_undeliverable" } } },
    null,
  ],
  [
    "json.execution failed",
    { details: { json: { execution: "failed" } } },
    { kind: "schedule_saved", ok: false },
  ],
  ["json.execution queued", { details: { json: { execution: "queued" } } }, null],
  [
    "json.execution executed",
    { details: { json: { execution: "executed" } } },
    { kind: "schedule_saved", ok: true },
  ],
];

for (const [name, fields, expected] of SCHEDULE_SAVED_CASES) {
  test(`schedule_saved ${name} -> ${JSON.stringify(expected)}`, () => {
    assert.deepEqual(
      plugin.stepForEvent({ toolName: "nbhd_cron_create_pure_reminder", result: fields }),
      expected,
    );
  });
}

const JOURNAL_FAILURE_SHAPES = [
  ["event.error is a non-empty string", { error: "boom" }],
  ["details.status is error", { result: { details: { status: "error" } } }],
  ["details.error is truthy", { result: { details: { error: "validation_failed" } } }],
  ["details.json.error is truthy", { result: { details: { json: { error: "validation_failed" } } } }],
  ["details.ok is false", { result: { details: { ok: false } } }],
  ["details.json.ok is false", { result: { details: { json: { ok: false } } } }],
];

for (const [name, fields] of JOURNAL_FAILURE_SHAPES) {
  test(`nbhd_journal_search failure shape: ${name}`, () => {
    assert.deepEqual(
      plugin.stepForEvent({ toolName: "nbhd_journal_search", ...fields }),
      { kind: "journal", ok: false },
    );
  });
}

const SAFE_DETAIL_CASES = [
  ["details missing", {}],
  ["details null", { details: null }],
  ["details is a string", { details: "oops" }],
  ["details.json null", { details: { json: null } }],
  ["details.json is a string", { details: { json: "oops" } }],
];

for (const [name, result] of SAFE_DETAIL_CASES) {
  test(`stepForEvent stays safe when ${name}`, () => {
    assert.deepEqual(
      plugin.stepForEvent({ toolName: "nbhd_journal_search", result }),
      { kind: "journal", ok: true },
    );
  });
}

test("after_tool_call suppresses announce: run ids and sends for chatcmpl_ run ids", async (t) => {
  const calls = [];
  const { handlers } = withPluginHarness(t, (url, init) => {
    calls.push({ url: String(url), init });
    return Promise.resolve({ ok: true });
  });
  const announceRunId = REAL_FIXTURE.before_prompt_build.ctx.runId;
  const chatRunId = REAL_FIXTURE.accepted_spawn.event.runId;
  assert.ok(announceRunId.startsWith("announce:v1:"), "fixture run id must be an announce run");
  assert.ok(chatRunId.startsWith("chatcmpl_"), "fixture run id must be a chatcmpl run");
  const event = {
    toolName: "nbhd_journal_search",
    params: { query: "desk" },
    result: { details: {} },
  };

  assert.equal(
    handlers.after_tool_call(event, { runId: announceRunId, sessionKey: "session-announce" }),
    undefined,
  );
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(calls.length, 0, "announce: run must not post a progress step");

  assert.equal(
    handlers.after_tool_call(event, { runId: chatRunId, sessionKey: "session-chat" }),
    undefined,
  );
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(calls.length, 1, "chatcmpl_ run must post exactly one progress step");
});

test("after_tool_call also reads the run id from the event when ctx has none", async (t) => {
  const calls = [];
  const { handlers } = withPluginHarness(t, (url, init) => {
    calls.push({ url: String(url), init });
    return Promise.resolve({ ok: true });
  });
  const announceRunId = REAL_FIXTURE.before_prompt_build.ctx.runId;
  const chatRunId = REAL_FIXTURE.accepted_spawn.event.runId;
  const event = {
    toolName: "nbhd_journal_search",
    params: { query: "desk" },
    result: { details: {} },
  };

  handlers.after_tool_call({ ...event, runId: announceRunId }, { sessionKey: "s" });
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(calls.length, 0, "announce: event run id must not post a progress step");

  handlers.after_tool_call({ ...event, runId: chatRunId }, { sessionKey: "s" });
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(calls.length, 1, "chatcmpl_ event run id must post exactly one progress step");
});

test("moved kinds: projects_draft, gravity finance, suggest tools silent", () => {
  for (const id of [
    "nbhd_project_draft",
    "nbhd_project_propose_change",
    "nbhd_propose_mission_task",
  ]) {
    assert.deepEqual(plugin.stepForEvent({ toolName: id }), { kind: "projects_draft", ok: true }, id);
  }
  assert.deepEqual(plugin.stepForEvent({ toolName: "nbhd_gravity_query" }), {
    kind: "finance",
    ok: true,
  });
  for (const id of ["nbhd_lesson_suggest", "nbhd_purpose_propose"]) {
    assert.equal(plugin.stepForEvent({ toolName: id }), null, id);
  }
});

test("payoff tool is finance_saved only when params.save is true", () => {
  assert.deepEqual(
    plugin.stepForEvent({ toolName: "nbhd_finance_calculate_payoff", params: { save: true } }),
    { kind: "finance_saved", ok: true },
  );
  assert.deepEqual(
    plugin.stepForEvent({ toolName: "nbhd_finance_calculate_payoff", params: { save: false } }),
    { kind: "finance", ok: true },
  );
  assert.deepEqual(
    plugin.stepForEvent({ toolName: "nbhd_finance_calculate_payoff" }),
    { kind: "finance", ok: true },
  );
});

// --- No step for a question, no false success ---

import registerSettingsTools from "../nbhd-settings-tools/index.js";

test("real fuel delete: 200 confirmation_required and 409 confirmation_required with error -> null; real deletion -> ok", async (t) => {
  useStepRuntimeEnv(t);
  const prevFetch = globalThis.fetch;
  t.after(() => {
    globalThis.fetch = prevFetch;
  });
  const tools = await loadRealPluginTools(registerFuelTools);
  const tool = tools.get("nbhd_fuel_delete_workout");
  assert.ok(tool, "nbhd_fuel_delete_workout must be registered");
  const calls = [];
  const confirmation = {
    status: "confirmation_required",
    preview: { id: "w-1", activity: "Arms", date: "2099-01-01" },
    confirm_token: "tok-1",
    confirm_token_expires_in_seconds: 300,
    guidance: "Show this preview and ask the user.",
  };

  globalThis.fetch = fetchStepResponse(calls, 200, confirmation);
  const asked = await runToolQuietly(tool, "fuel-ask", { workout_id: "w-1" });
  assert.equal(calls.length, 1, "confirmation preview must reach fetch");
  assert.equal(
    plugin.stepForEvent({ toolName: "nbhd_fuel_delete_workout", result: asked }),
    null,
  );

  globalThis.fetch = fetchStepResponse(calls, 409, {
    ...confirmation,
    error: "confirmation_required",
    reason: "mismatch",
  });
  const rejected = await runToolQuietly(tool, "fuel-409", {
    workout_id: "w-1",
    confirm_token: "tok-1",
  });
  assert.equal(calls.length, 2, "409 confirmation_required must reach fetch");
  assert.equal(
    plugin.stepForEvent({ toolName: "nbhd_fuel_delete_workout", result: rejected }),
    null,
  );

  globalThis.fetch = fetchStepResponse(calls, 200, {
    deleted: true,
    id: "w-1",
    activity: "Arms",
    date: "2099-01-01",
  });
  const deleted = await runToolQuietly(tool, "fuel-deleted", {
    workout_id: "w-1",
    confirm_token: "tok-1",
  });
  assert.equal(calls.length, 3, "real deletion must reach fetch");
  assert.deepEqual(
    plugin.stepForEvent({ toolName: "nbhd_fuel_delete_workout", result: deleted }),
    { kind: "fitness_saved", ok: true },
  );
});

test("task delete and meal plan confirmation shapes -> null", () => {
  const taskPreview = {
    status: "confirmation_required",
    task: { id: "t-1", title: "Buy milk", status: "open" },
    subtask_count: 2,
    pending_action_count: 1,
    hint: "Show this and ask the user.",
  };
  const mealPlan = {
    week_start: "2099-01-05",
    plan: {},
    web_link: "",
    guidance: "Ask the user to confirm.",
  };
  for (const status of ["confirmation_required", "confirm_required"]) {
    assert.equal(
      plugin.stepForEvent({
        toolName: "nbhd_task_delete",
        result: { details: { json: { ...taskPreview, status } } },
      }),
      null,
      `nbhd_task_delete ${status}`,
    );
    assert.equal(
      plugin.stepForEvent({
        toolName: "nbhd_task_delete",
        result: { details: { json: { ...taskPreview, status, error: "confirmation_required" } } },
      }),
      null,
      `nbhd_task_delete ${status} with error`,
    );
    assert.equal(
      plugin.stepForEvent({
        toolName: "nbhd_generate_meal_plan",
        result: { details: { json: { ...mealPlan, status } } },
      }),
      null,
      `nbhd_generate_meal_plan ${status}`,
    );
  }
});

test("real settings places search: verified false with reason is failure, verified true is ok", async (t) => {
  useStepRuntimeEnv(t);
  const prevFetch = globalThis.fetch;
  t.after(() => {
    globalThis.fetch = prevFetch;
  });
  const tools = await loadRealPluginTools(
    registerSettingsTools,
    { messageChannel: "ios" },
    { tourGuideEnabled: true },
  );
  const tool = tools.get("nbhd_places_search");
  assert.ok(tool, "nbhd_places_search must be registered when tourGuideEnabled");
  const calls = [];

  globalThis.fetch = fetchStepResponse(calls, 503, {
    verified: false,
    reason: "places_search_unavailable",
  });
  const degraded = await runToolQuietly(tool, "places-503", { query: "coffee" });
  assert.equal(calls.length, 1, "degraded places search must reach fetch");
  assert.deepEqual(
    plugin.stepForEvent({ toolName: "nbhd_places_search", result: degraded }),
    { kind: "places", ok: false },
  );

  globalThis.fetch = fetchStepResponse(calls, 200, {
    verified: true,
    fresh: true,
    source: "apple_maps",
    results: [],
  });
  const verified = await runToolQuietly(tool, "places-200", { query: "coffee" });
  assert.equal(calls.length, 2, "verified places search must reach fetch");
  assert.deepEqual(
    plugin.stepForEvent({ toolName: "nbhd_places_search", result: verified }),
    { kind: "places", ok: true },
  );

  assert.deepEqual(
    plugin.stepForEvent({
      toolName: "nbhd_places_search",
      result: { details: { json: { verified: false } } },
    }),
    { kind: "places", ok: true },
  );
});

test("weather briefing status ok is a step, no_location and unavailable are failures", () => {
  for (const [status, expected] of [
    ["ok", { kind: "weather", ok: true }],
    ["no_location", { kind: "weather", ok: false }],
    ["unavailable", { kind: "weather", ok: false }],
  ]) {
    assert.deepEqual(
      plugin.stepForEvent({
        toolName: "nbhd_weather_briefing",
        result: { details: { json: { status, message_line: "weather line" } } },
      }),
      expected,
      status,
    );
  }
});
