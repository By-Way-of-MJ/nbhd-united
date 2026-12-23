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
