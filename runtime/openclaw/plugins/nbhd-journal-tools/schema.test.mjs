// Schema-contract tests for nbhd-journal-tools.
//   node --test runtime/openclaw/plugins/nbhd-journal-tools/schema.test.mjs
//
// Pins the 2026-06-13 fixes: document `kind` params constrained to the real
// Document.Kind enum (stops the runtime `invalid_kind` 400s) and the
// omission-prone tools leading with REQUIRED in their description.
import { test } from "node:test";
import { createHash } from "node:crypto";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import register from "./index.js";

// Mirror of apps/journal/models.py Document.Kind — the server's source of truth.
const DOC_KINDS = ["daily", "weekly", "monthly", "goal", "project", "tasks", "ideas", "memory"];
// document_put excludes goal/tasks (dedicated typed tools own those).
const PUT_KINDS = ["daily", "weekly", "monthly", "project", "ideas", "memory"];
const DOC_KIND_TOOLS = ["nbhd_document_get", "nbhd_document_append", "nbhd_journal_search"];
const ALL_KIND_TOOLS = [...DOC_KIND_TOOLS, "nbhd_document_put"];

function collectTools(context = {}, pluginConfig = {}, registrations = {}) {
  const tools = {};
  const api = {
    pluginConfig,
    registerTool(def, options) {
      if (typeof def === "function") def = def(context);
      registrations[def.name] = options;
      tools[def.name] = def;
    },
    registerHook() {},
    on() {},
    logger: { info() {}, warn() {}, error() {}, debug() {} },
  };
  register(api);
  return tools;
}

test("task_list schema bounds optional candidates and remains closed", () => {
  const schema = collectTools().nbhd_task_list.parameters;
  assert.equal(schema.additionalProperties, false);
  assert.equal(schema.required, undefined);
  assert.deepEqual(Object.keys(schema.properties), [
    "status", "pillar", "parent_goal_id", "due_before", "due_after",
    "stale_days", "order", "limit", "fields",
  ]);
  assert.deepEqual(schema.properties.stale_days, { type: "integer", minimum: 1, maximum: 365 });
  assert.deepEqual(schema.properties.limit, { type: "integer", minimum: 1, maximum: 50 });
  assert.deepEqual(schema.properties.order, { type: "string", enum: ["updated_at"] });
  assert.deepEqual(schema.properties.fields, { type: "string", enum: ["compact"] });
});

test("task_list forwards candidates as GET query and leaves legacy calls unchanged", async (t) => {
  const saved = { ...process.env };
  t.after(() => { process.env = saved; });
  process.env.NBHD_API_BASE_URL = "https://nbhd.test";
  process.env.NBHD_TENANT_ID = "tenant-test";
  process.env.NBHD_INTERNAL_API_KEY = "test-key";
  const requests = [];
  t.mock.method(globalThis, "fetch", async (url, options) => {
    requests.push({ url: new URL(url), options });
    return { ok: true, status: 200, async text() { return '{"tasks":[],"count":0}'; } };
  });
  const tool = collectTools().nbhd_task_list;
  await tool.execute("candidates", {
    status: "open", stale_days: 14, order: "updated_at", limit: 25, fields: "compact",
  });
  await tool.execute("legacy", {
    status: "open", pillar: "gravity", parent_goal_id: "goal-1",
    due_before: "2026-10-17", due_after: "2026-10-01",
  });
  await tool.execute("fallback", { status: "open" });
  await tool.execute("all", {});
  for (const { url, options } of requests) {
    assert.equal(url.pathname, "/api/v1/integrations/runtime/tenant-test/tasks/");
    assert.equal(options.method, "GET");
    assert.equal(options.body, undefined);
  }
  assert.deepEqual(Object.fromEntries(requests[0].url.searchParams), {
    status: "open", stale_days: "14", order: "updated_at", limit: "25", fields: "compact",
  });
  assert.deepEqual(Object.fromEntries(requests[1].url.searchParams), {
    status: "open", pillar: "gravity", parent_goal_id: "goal-1",
    due_before: "2026-10-17", due_after: "2026-10-01",
  });
  assert.equal(requests[2].url.search, "?status=open");
  assert.equal(requests[3].url.search, "");
});

test("read/append/search kind params carry the full Document.Kind enum (exact)", () => {
  const tools = collectTools();
  for (const name of DOC_KIND_TOOLS) {
    assert.ok(tools[name], `${name} should be registered`);
    const kind = tools[name].parameters.properties.kind;
    assert.ok(kind, `${name} has a kind param`);
    assert.deepEqual(
      [...kind.enum].sort(),
      [...DOC_KINDS].sort(),
      `${name}.kind enum must equal Document.Kind`,
    );
  }
});

test("document_put kind enum excludes goal/tasks (matches its description)", () => {
  const tools = collectTools();
  const kind = tools["nbhd_document_put"].parameters.properties.kind;
  assert.deepEqual([...kind.enum].sort(), [...PUT_KINDS].sort(), "put enum is the writable-freeform subset");
  assert.ok(!kind.enum.includes("goal") && !kind.enum.includes("tasks"), "put must not offer goal/tasks");
});

test("no kind enum contains a value the server would reject", () => {
  const tools = collectTools();
  for (const name of ALL_KIND_TOOLS) {
    for (const v of tools[name].parameters.properties.kind.enum) {
      assert.ok(DOC_KINDS.includes(v), `${name} kind enum has out-of-set value: ${v}`);
    }
  }
});

test("send_to_user accepts and forwards an optional app thread UUID", async () => {
  const originalFetch = globalThis.fetch;
  const originalBaseUrl = process.env.NBHD_API_BASE_URL;
  const originalTenantId = process.env.NBHD_TENANT_ID;
  const originalInternalKey = process.env.NBHD_INTERNAL_API_KEY;
  const tools = collectTools();
  process.env.NBHD_API_BASE_URL = "https://nbhd.test";
  process.env.NBHD_TENANT_ID = "tenant-123";
  process.env.NBHD_INTERNAL_API_KEY = "internal-key";
  let request;

  try {
    globalThis.fetch = async (_url, options) => {
      request = options;
      return { ok: true, status: 200, async text() { return "{}"; } };
    };
    const threadId = "7c410ca8-33e7-42ed-b65c-95c42142e621";
    await tools.nbhd_send_to_user.execute("call-thread", {
      message: "Research is ready.",
      thread_id: threadId,
      occurrence_key: "subagent:announce-model-key",
    });

    assert.equal(tools.nbhd_send_to_user.parameters.properties.thread_id.format, "uuid");
    assert.doesNotMatch(
      tools.nbhd_send_to_user.parameters.properties.thread_id.description,
      /sub-agent/i,
    );
    assert.deepEqual(JSON.parse(request.body), {
      message: "Research is ready.",
      thread_id: threadId,
    });
    assert.equal(request.headers["X-NBHD-Occurrence-Key"], "subagent:announce-model-key");
  } finally {
    globalThis.fetch = originalFetch;
    if (originalBaseUrl === undefined) delete process.env.NBHD_API_BASE_URL;
    else process.env.NBHD_API_BASE_URL = originalBaseUrl;
    if (originalTenantId === undefined) delete process.env.NBHD_TENANT_ID;
    else process.env.NBHD_TENANT_ID = originalTenantId;
    if (originalInternalKey === undefined) delete process.env.NBHD_INTERNAL_API_KEY;
    else process.env.NBHD_INTERNAL_API_KEY = originalInternalKey;
  }
});

test("runtime field validation errors are surfaced to the model", async () => {
  const originalFetch = globalThis.fetch;
  const originalTenantId = process.env.NBHD_TENANT_ID;
  const originalInternalKey = process.env.NBHD_INTERNAL_API_KEY;
  const tools = {};
  const api = {
    pluginConfig: { apiBaseUrl: "https://nbhd.test" },
    registerTool(def) {
      if (typeof def === "function") def = def({});
      tools[def.name] = def;
    },
    registerHook() {},
    on() {},
    logger: { info() {}, warn() {}, error() {}, debug() {} },
  };
  process.env.NBHD_TENANT_ID = "tenant-123";
  process.env.NBHD_INTERNAL_API_KEY = "internal-key";

  try {
    register(api);
    globalThis.fetch = async () => ({
      ok: false,
      status: 400,
      async text() {
        return JSON.stringify({ week_rating: ["week_rating must be one of: thumbs-up, thumbs-down, meh."] });
      },
    });

    await assert.rejects(
      tools["nbhd_weekly_review_create"].execute("call-1", {
        week_start: "2026-07-20",
        week_end: "2026-07-26",
        week_rating: "great",
        mood_summary: "Mixed",
        raw_text: "Mixed week",
      }),
      /runtime_request_failed \(\{"week_rating":\["week_rating must be one of: thumbs-up, thumbs-down, meh\."\]\}\)/,
    );
  } finally {
    globalThis.fetch = originalFetch;
    if (originalTenantId === undefined) delete process.env.NBHD_TENANT_ID;
    else process.env.NBHD_TENANT_ID = originalTenantId;
    if (originalInternalKey === undefined) delete process.env.NBHD_INTERNAL_API_KEY;
    else process.env.NBHD_INTERNAL_API_KEY = originalInternalKey;
  }
});

test("journal_query.window.kind keeps its TIME-WINDOW enum (must not be clobbered)", () => {
  const tools = collectTools();
  const wkind = tools["nbhd_journal_query"].parameters.properties.window.properties.kind;
  assert.ok(Array.isArray(wkind.enum));
  assert.ok(wkind.enum.includes("today"), "time-window enum intact");
  assert.ok(!wkind.enum.includes("daily"), "must NOT have been replaced by the document enum");
});

test("purpose_update matches the runtime update statuses", () => {
  const tool = collectTools()["nbhd_purpose_update"];
  assert.deepEqual(tool.parameters.properties.status.enum, ["evolving", "confirmed"]);
  assert.doesNotMatch(tool.description, /status=['\"]retired|set status.*retired/i);
});

test("omission-prone tools name their required params in the description", () => {
  const tools = collectTools();
  const expect = {
    nbhd_daily_note_set_section: /section_slug/,
    nbhd_daily_note_append: /content/,
    nbhd_lesson_suggest: /text/,
    nbhd_task_update: /task_id/,
  };
  for (const [name, re] of Object.entries(expect)) {
    assert.match(tools[name].description, /REQUIRED/, `${name} flags REQUIRED`);
    assert.match(tools[name].description, re, `${name} names its required param`);
  }
});

test("lesson and journal descriptions carry the rules-delivery contracts", () => {
  const tools = collectTools();
  const lesson = tools.nbhd_lesson_suggest;
  assert.match(lesson.description, /approved lesson immediately/);
  assert.match(lesson.description, /no approval queue/);
  assert.match(lesson.description, /First call `nbhd_lesson_search` and skip near-duplicates/);
  assert.match(lesson.description, /specific, actionable personal insight over trivia/);
  assert.match(lesson.description, /useful in six months/);
  assert.match(lesson.description, /trivial facts, temporary logistics, and vague or untestable statements/);
  assert.match(lesson.description, /Never write lessons into daily notes/);
  assert.match(lesson.description, /Supply 2–4 `tags`/);
  assert.match(lesson.parameters.properties.tags.description, /2–4 concise tags/);

  const setSection = tools.nbhd_daily_note_set_section.description;
  assert.match(setSection, /OVERWRITES the whole section/);
  assert.match(setSection, /first call `nbhd_daily_note_get`/);
  assert.match(setSection, /merge the existing section with the new content/);
  assert.match(setSection, /earlier content is preserved/);

  const constellation = tools.nbhd_constellation_notes.description;
  assert.match(constellation, /evidence about how the user learns/);
  assert.match(constellation, /use them to teach to this user/);
  assert.match(constellation, /never quote a raw signal back to them/);
});

test("workspace_delete exposes and forwards the preview confirmation token", async () => {
  const originalFetch = globalThis.fetch;
  const originalBaseUrl = process.env.NBHD_API_BASE_URL;
  const originalTenantId = process.env.NBHD_TENANT_ID;
  const originalInternalKey = process.env.NBHD_INTERNAL_API_KEY;
  process.env.NBHD_API_BASE_URL = "https://nbhd.test";
  process.env.NBHD_TENANT_ID = "tenant-123";
  process.env.NBHD_INTERNAL_API_KEY = "internal-key";
  let request;

  try {
    globalThis.fetch = async (_url, options) => {
      request = options;
      return { ok: true, status: 200, async text() { return "{}"; } };
    };
    const tool = collectTools().nbhd_workspace_delete;
    assert.match(tool.description, /first call returns a preview \+ confirm_token/i);
    assert.equal(tool.parameters.properties.confirm_token.type, "string");

    await tool.execute("workspace-confirm", {
      slug: "work",
      confirm_token: "signed-workspace-token",
    });

    assert.deepEqual(JSON.parse(request.body), { confirm_token: "signed-workspace-token" });
  } finally {
    globalThis.fetch = originalFetch;
    if (originalBaseUrl === undefined) delete process.env.NBHD_API_BASE_URL;
    else process.env.NBHD_API_BASE_URL = originalBaseUrl;
    if (originalTenantId === undefined) delete process.env.NBHD_TENANT_ID;
    else process.env.NBHD_TENANT_ID = originalTenantId;
    if (originalInternalKey === undefined) delete process.env.NBHD_INTERNAL_API_KEY;
    else process.env.NBHD_INTERNAL_API_KEY = originalInternalKey;
  }
});

test("memory and journal descriptions carry the W3 rules-delivery contracts", () => {
  const tools = collectTools();

  assert.ok(tools.nbhd_document_put.description.includes("Durable behavioural directives go to `kind=memory, slug=intents`, one directive per line"));

  const memoryGet = tools.nbhd_memory_get.description;
  assert.ok(memoryGet.includes("assistant-held patterns"));
  assert.ok(memoryGet.includes("for shared records, call nbhd_journal_search first"));

  const memoryUpdate = tools.nbhd_memory_update.description;
  assert.ok(memoryUpdate.includes("durable names, locations, and facts"));
  assert.ok(memoryUpdate.includes("stable preferences"));
  assert.ok(memoryUpdate.includes("month-worthy patterns"));
  assert.ok(memoryUpdate.includes("changed ongoing situations"));
  assert.ok(memoryUpdate.includes("Do not store routine details, journal duplicates, or unrequested sensitive emotions"));
  assert.ok(memoryUpdate.includes("When unsure, write less"));

  const context = tools.nbhd_journal_context.description;
  assert.ok(context.includes("when a cron preamble asks for it"));
  assert.ok(context.includes("when the user's request needs recent journal/backbone context"));
  assert.ok(context.includes("not at the start of ordinary chat turns"));

  assert.ok(tools.nbhd_journal_search.description.includes("Search shared journal records first"));

  const sessions = tools.nbhd_sessions_pending.description;
  assert.ok(sessions.includes("`nbhd_task_*` for tasks, `nbhd_goal_*` for goals"));
  assert.ok(!sessions.includes("for tasks (kind='tasks'), goals (kind='goal')"));
});

test("platform issue sender omits absent optional strings and preserves supplied context", async () => {
  const originalFetch = globalThis.fetch;
  const originalTenantId = process.env.NBHD_TENANT_ID;
  const originalInternalKey = process.env.NBHD_INTERNAL_API_KEY;
  const tools = {};
  const api = {
    pluginConfig: { apiBaseUrl: "https://nbhd.test" },
    registerTool(def) {
      if (typeof def === "function") def = def({});
      tools[def.name] = def;
    },
    registerHook() {},
    on() {},
    logger: { info() {}, warn() {}, error() {}, debug() {} },
  };
  process.env.NBHD_TENANT_ID = "tenant-123";
  process.env.NBHD_INTERNAL_API_KEY = "internal-key";

  try {
    register(api);
    let request;
    globalThis.fetch = async (url, options) => {
      request = { url: String(url), options };
      return {
        ok: true,
        status: 201,
        async text() { return JSON.stringify({ id: "issue-1", status: "logged" }); },
      };
    };

    await tools["nbhd_platform_issue_report"].execute("call-1", {
      category: "tool_error",
      summary: "journal write timed out",
    });

    assert.equal(
      request.url,
      "https://nbhd.test/api/v1/integrations/runtime/tenant-123/platform-issue/report/",
    );
    assert.deepEqual(JSON.parse(request.options.body), {
      category: "tool_error",
      severity: "low",
      summary: "journal write timed out",
    });

    await tools["nbhd_platform_issue_report"].execute("call-2", {
      category: "tool_error",
      severity: "high",
      tool_name: "  nbhd_daily_note_set_section  ",
      summary: "  journal write timed out  ",
      detail: "  request exceeded 20 seconds  ",
    });
    assert.deepEqual(JSON.parse(request.options.body), {
      category: "tool_error",
      severity: "high",
      summary: "journal write timed out",
      tool_name: "nbhd_daily_note_set_section",
      detail: "request exceeded 20 seconds",
    });
  } finally {
    globalThis.fetch = originalFetch;
    if (originalTenantId === undefined) delete process.env.NBHD_TENANT_ID;
    else process.env.NBHD_TENANT_ID = originalTenantId;
    if (originalInternalKey === undefined) delete process.env.NBHD_INTERNAL_API_KEY;
    else process.env.NBHD_INTERNAL_API_KEY = originalInternalKey;
  }
});

test("situation tool is registered with the city-label policy and manifest contract", () => {
  const tools = collectTools();
  const tool = tools["nbhd_update_situation"];
  assert.ok(tool, "nbhd_update_situation should be registered");
  assert.deepEqual(tool.parameters.required, ["place_label"]);
  assert.equal(tool.parameters.properties.place_label.type, "string");
  assert.equal(tool.parameters.additionalProperties, false);
  assert.match(tool.description, /Call this THAT TURN/);
  assert.match(tool.description, /CURRENT city/);
  assert.match(tool.description, /never guesses, sensors, documents, third parties/);
  assert.match(tool.description, /re-record when the user says they are still away/);
  assert.match(tool.description, /their yes to a location question you asked/);
  assert.match(tool.description, /Add away_until once they say how long/);
  assert.equal(tool.parameters.properties.away_until.type, "string");
  assert.match(tool.description, /NEVER use this for permanent home\/base changes/);
  assert.match(tool.description, /nbhd_update_profile/);
  assert.match(tool.description, /future travel, wait until the user is actually there or on the way now/);

  const manifest = JSON.parse(
    readFileSync(new URL("./openclaw.plugin.json", import.meta.url), "utf8"),
  );
  assert.ok(manifest.contracts.tools.includes("nbhd_update_situation"));
});

test("situation tool posts the place, an optional end date, and reports rejected labels gracefully", async () => {
  const originalFetch = globalThis.fetch;
  const originalTenantId = process.env.NBHD_TENANT_ID;
  const originalInternalKey = process.env.NBHD_INTERNAL_API_KEY;
  const tools = {};
  const api = {
    pluginConfig: { apiBaseUrl: "https://nbhd.test" },
    registerTool(def) {
      if (typeof def === "function") def = def({});
      tools[def.name] = def;
    },
    registerHook() {},
    on() {},
    logger: { info() {}, warn() {}, error() {}, debug() {} },
  };
  process.env.NBHD_TENANT_ID = "tenant-123";
  process.env.NBHD_INTERNAL_API_KEY = "internal-key";

  try {
    register(api);
    const tool = tools["nbhd_update_situation"];
    let request;
    globalThis.fetch = async (url, options) => {
      request = { url: String(url), options };
      return {
        ok: true,
        status: 200,
        async text() { return JSON.stringify({ ok: true, changed: true }); },
      };
    };

    const accepted = await tool.execute("call-1", { place_label: "  Osaka  ", latitude: 34.7 });
    assert.equal(request.url, "https://nbhd.test/api/v1/integrations/runtime/tenant-123/situation/");
    assert.equal(request.options.method, "POST");
    assert.equal(request.options.headers["X-NBHD-Internal-Key"], "internal-key");
    assert.equal(request.options.headers["X-NBHD-Tenant-Id"], "tenant-123");
    assert.deepEqual(JSON.parse(request.options.body), { place_label: "Osaka", takes_away_until: true });
    assert.deepEqual(accepted.details.json, { ok: true, changed: true });

    await tool.execute("call-1b", { place_label: "Osaka", away_until: " 2027-01-05 " });
    assert.deepEqual(JSON.parse(request.options.body), {
      place_label: "Osaka",
      takes_away_until: true,
      away_until: "2027-01-05",
    });

    globalThis.fetch = async () => ({
      ok: true,
      status: 200,
      async text() { return JSON.stringify({ ok: false, reason: "invalid_label" }); },
    });
    const rejected = await tool.execute("call-2", { place_label: "# Osaka" });
    assert.equal(rejected.details.json.ok, false);
    assert.match(rejected.details.json.message, /not accepted/);

    globalThis.fetch = async () => ({
      ok: true,
      status: 200,
      async text() {
        return JSON.stringify({
          ok: false,
          reason: "situational_context_disabled",
          message: "Current-location capture is disabled for this workspace, so it was not recorded.",
        });
      },
    });
    const disabled = await tool.execute("call-3", { place_label: "Osaka" });
    assert.deepEqual(disabled.details.json, {
      ok: false,
      reason: "situational_context_disabled",
      message: "Current-location capture is disabled for this workspace, so it was not recorded.",
    });

    globalThis.fetch = async () => ({
      ok: false,
      status: 503,
      async text() { return JSON.stringify({ error: "unavailable" }); },
    });
    const failed = await tool.execute("call-4", { place_label: "Osaka" });
    assert.equal(failed.details.json.ok, false);
    assert.equal(failed.details.json.reason, "runtime_request_failed");
    assert.match(failed.details.json.message, /not accepted/);
  } finally {
    globalThis.fetch = originalFetch;
    if (originalTenantId === undefined) delete process.env.NBHD_TENANT_ID;
    else process.env.NBHD_TENANT_ID = originalTenantId;
    if (originalInternalKey === undefined) delete process.env.NBHD_INTERNAL_API_KEY;
    else process.env.NBHD_INTERNAL_API_KEY = originalInternalKey;
  }
});

test("dismiss timezone offer tool is registered, contracted, and posts an empty body", async (t) => {
  const tools = collectTools();
  const tool = tools["nbhd_dismiss_timezone_offer"];
  assert.ok(tool, "nbhd_dismiss_timezone_offer should be registered");
  assert.deepEqual(tool.parameters, { type: "object", additionalProperties: false, properties: {} });
  assert.match(tool.description, /declines moving their reminders to local time/);
  assert.match(tool.description, /Do not call it for any other reason/);

  const manifest = JSON.parse(
    readFileSync(new URL("./openclaw.plugin.json", import.meta.url), "utf8"),
  );
  assert.ok(manifest.contracts.tools.includes("nbhd_dismiss_timezone_offer"));

  const saved = { ...process.env };
  t.after(() => { process.env = saved; });
  process.env.NBHD_API_BASE_URL = "https://nbhd.test";
  process.env.NBHD_TENANT_ID = "tenant-test";
  process.env.NBHD_INTERNAL_API_KEY = "test-key";
  let request;
  t.mock.method(globalThis, "fetch", async (url, options) => {
    request = { url: String(url), options };
    return {
      ok: true,
      status: 200,
      async text() { return JSON.stringify({ ok: true, dismissed_for: "America/New_York" }); },
    };
  });

  const result = await tool.execute("call-1", {});
  assert.equal(
    request.url,
    "https://nbhd.test/api/v1/integrations/runtime/tenant-test/situation/tz-offer-dismiss/",
  );
  assert.equal(request.options.method, "POST");
  assert.deepEqual(JSON.parse(request.options.body), {});
  assert.deepEqual(result.details.json, { ok: true, dismissed_for: "America/New_York" });
});


test("send_to_user forwards runtime cron identity even without model job_name", async (t) => {
  t.mock.method(globalThis, "fetch", async (_url, options) => {
    assert.equal(options.headers["X-NBHD-Cron-Job-Id"], "trusted-job");
    assert.equal(options.headers["X-NBHD-Job-Name"], undefined);
    return { ok: true, status: 200, async text() { return "{}"; } };
  });
  const saved = { ...process.env };
  t.after(() => { process.env = saved; });
  process.env.NBHD_API_BASE_URL = "https://nbhd.test";
  process.env.NBHD_TENANT_ID = "tenant-test";
  process.env.NBHD_INTERNAL_API_KEY = "test-key";
  for (const sessionKey of ["agent:main:cron:trusted-job:run:run-1", "agent:main:cron:trusted-job"]) {
    const tools = collectTools({ sessionKey });
    await tools.nbhd_send_to_user.execute("call-1", { message: "Nice work", cron_job_id: "forged" });
  }
});

test("send_to_user carries the generated panel reference schema and forwards panels", async (t) => {
  const saved = { ...process.env };
  t.after(() => { process.env = saved; });
  process.env.NBHD_API_BASE_URL = "https://nbhd.test";
  process.env.NBHD_TENANT_ID = "tenant-test";
  process.env.NBHD_INTERNAL_API_KEY = "test-key";
  const panels = [{ kind: "sleep", params: { range: "last_night" }, title: "Last night" }];
  const bodies = [];
  t.mock.method(globalThis, "fetch", async (_url, options) => {
    bodies.push(JSON.parse(options.body));
    return { ok: true, status: 200, async text() { return "{}"; } };
  });
  const tool = collectTools({}, { panelsEnabled: true }).nbhd_send_to_user;
  const schema = tool.parameters.properties.panels;
  assert.equal(schema.maxItems, 6);
  assert.equal(schema.items.additionalProperties, false);
  assert.equal(schema.items.properties.params.additionalProperties, false);
  assert.equal(schema.items.properties.title.maxLength, 60);
  assert.equal(schema.items.properties.params.properties.duration_seconds.maximum, 14400);
  for (const kind of schema.items.properties.kind.enum) assert.ok(tool.description.includes(kind));
  for (const message of ["Good morning", ""]) {
    await tool.execute("call-panels", { message, panels });
    assert.deepEqual(bodies.at(-1), { message, panels });
  }
});


test("send_to_user without the strict config gate preserves original tool bytes", () => {
  // Captured from the original tool before 1ee74fb0, including key order.
  for (const pluginConfig of [{}, { panelsEnabled: false }, { panelsEnabled: "true" }, { panelsEnabled: 1 }]) {
    const { description, parameters } = collectTools({}, pluginConfig).nbhd_send_to_user;
    const digest = createHash("sha256").update(JSON.stringify({ description, parameters })).digest("hex");
    assert.equal(digest, "ffa04b388f2eacbe08e04b88ced79141c67cf3bd3c0a517105d7107228297ff4");
    assert.equal(parameters.properties.panels, undefined);
    assert.doesNotMatch(description, /panels/);
  }
});

test("disabled send_to_user never forwards unsolicited panels", async (t) => {
  const saved = { ...process.env };
  t.after(() => { process.env = saved; });
  process.env.NBHD_API_BASE_URL = "https://nbhd.test";
  process.env.NBHD_TENANT_ID = "tenant-test";
  process.env.NBHD_INTERNAL_API_KEY = "test-key";
  const bodies = [];
  t.mock.method(globalThis, "fetch", async (_url, options) => {
    bodies.push(JSON.parse(options.body));
    return { ok: true, status: 200, async text() { return "{}"; } };
  });
  const tool = collectTools().nbhd_send_to_user;
  await tool.execute("disabled", { message: "Hello", panels: [{ kind: "sleep" }] });
  assert.deepEqual(bodies, [{ message: "Hello" }]);
  await assert.rejects(tool.execute("empty", { message: "", panels: [{ kind: "sleep" }] }), /message is required/);
  assert.equal(bodies.length, 1);
});

test("journal manifest declares panelsEnabled as a default-off boolean", () => {
  const manifest = JSON.parse(readFileSync(new URL("./openclaw.plugin.json", import.meta.url), "utf8"));
  assert.equal(manifest.configSchema.additionalProperties, false);
  assert.equal(manifest.configSchema.properties.panelsEnabled.type, "boolean");
  assert.equal(manifest.configSchema.properties.panelsEnabled.default, false);
});

test("nbhd_weather_briefing is registered, declared, takes only an optional date, and demands VERBATIM relay", () => {
  const tools = collectTools();
  const tool = tools.nbhd_weather_briefing;
  assert.ok(tool, "nbhd_weather_briefing should be registered");
  assert.deepEqual(Object.keys(tool.parameters.properties), ["date"]);
  assert.ok(!Array.isArray(tool.parameters.required) || tool.parameters.required.length === 0, "date is optional");
  assert.equal(tool.parameters.additionalProperties, false);
  assert.match(tool.description, /VERBATIM/);
  assert.match(tool.description, /writes? the daily note's `weather` section/i);
  assert.match(tool.description, /never describe weather from any other source/i);
  const manifest = JSON.parse(readFileSync(new URL("./openclaw.plugin.json", import.meta.url), "utf8"));
  assert.ok(manifest.contracts.tools.includes("nbhd_weather_briefing"), "manifest declares the tool");
});


test("sessions_recent is an optional read-only tool declared in the manifest", () => {
  const registrations = {};
  const tools = collectTools({ sessionKey: "agent:main:main" }, {}, registrations);
  const tool = tools.nbhd_sessions_recent;
  assert.ok(tool);
  assert.deepEqual(registrations.nbhd_sessions_recent, { optional: true });
  assert.equal(tool.parameters.additionalProperties, false);
  assert.deepEqual(Object.keys(tool.parameters.properties), ["days", "project", "limit"]);
  assert.equal(tool.parameters.required, undefined);
  assert.match(tool.description, /Read-only/);
  assert.match(tool.description, /does NOT mark anything processed/);
  assert.match(tool.description, /Heartbeat filing still uses `nbhd_sessions_pending`/);
  assert.match(tool.description, /session_start/);
  const manifest = JSON.parse(readFileSync(new URL("./openclaw.plugin.json", import.meta.url), "utf8"));
  assert.ok(manifest.contracts.tools.includes(tool.name));
  const names = Object.keys(tools);
  assert.equal(names.indexOf(tool.name), names.indexOf("nbhd_sessions_pending") + 1);
});

test("sessions_recent sends bounded GET queries and renders processed sessions", async (t) => {
  const saved = { ...process.env };
  t.after(() => { process.env = saved; });
  process.env.NBHD_API_BASE_URL = "https://nbhd.test";
  process.env.NBHD_TENANT_ID = "tenant-test";
  process.env.NBHD_INTERNAL_API_KEY = "test-key";
  const requests = [];
  const payload = { count: 1, sessions: [{ id: "session-1", processed_at: "2026-05-08T12:00:00Z" }] };
  t.mock.method(globalThis, "fetch", async (url, options) => {
    requests.push({ url: new URL(url), options });
    return { ok: true, status: 200, async text() { return JSON.stringify(payload); } };
  });
  const tool = collectTools({ sessionKey: "agent:main:main" }).nbhd_sessions_recent;
  const result = await tool.execute("defaults", {});
  assert.deepEqual(result.details.json, payload);
  assert.deepEqual(JSON.parse(result.content[0].text), payload);
  await tool.execute("filtered", { days: 3, project: "  YardTalk / app  ", limit: 2 });
  await tool.execute("capped", { days: 999, limit: 999 });
  for (const { url, options } of requests) {
    assert.equal(url.pathname, "/api/v1/integrations/runtime/tenant-test/sessions/recent/");
    assert.equal(options.method, "GET");
    assert.equal(options.body, undefined);
    assert.equal(options.headers["X-NBHD-Internal-Key"], "test-key");
    assert.equal(options.headers["X-NBHD-Tenant-Id"], "tenant-test");
  }
  assert.deepEqual(Object.fromEntries(requests[0].url.searchParams), { days: "7", limit: "10" });
  assert.deepEqual(Object.fromEntries(requests[1].url.searchParams), { days: "3", project: "YardTalk / app", limit: "2" });
  assert.deepEqual(Object.fromEntries(requests[2].url.searchParams), { days: "90", limit: "25" });
});

test("hold tools are absent by default and optional behind the manifest gate", () => {
  for (const config of [{}, { attentionHoldsEnabled: false }]) {
    const tools = collectTools({}, config);
    assert.equal(tools.nbhd_hold_topic, undefined);
    assert.equal(tools.nbhd_release_hold, undefined);
  }
  const registrations = {};
  const tools = collectTools({}, { attentionHoldsEnabled: true }, registrations);
  assert.deepEqual(registrations.nbhd_hold_topic, { optional: true });
  assert.deepEqual(registrations.nbhd_release_hold, { optional: true });
  assert.ok(tools.nbhd_hold_topic.description.startsWith("Save a topic the person does not want raised until a date or until they lift it."));
  assert.ok(tools.nbhd_release_hold.description.startsWith("Lift a saved hold when the person says the topic may come up again."));
  assert.deepEqual(tools.nbhd_hold_topic.parameters.required, ["topic"]);
  assert.deepEqual(tools.nbhd_release_hold.parameters.required, ["hold_id"]);
  const manifest = JSON.parse(readFileSync(new URL("./openclaw.plugin.json", import.meta.url), "utf8"));
  for (const name of ["nbhd_hold_topic", "nbhd_release_hold"]) assert.ok(manifest.contracts.tools.includes(name));
  assert.equal(manifest.configSchema.properties.attentionHoldsEnabled.default, false);
});

test("hold tools preserve authored placeholders and send internal tenant auth", async (t) => {
  const saved = { ...process.env };
  t.after(() => { process.env = saved; });
  process.env.NBHD_API_BASE_URL = "https://nbhd.test";
  process.env.NBHD_TENANT_ID = "tenant-test";
  process.env.NBHD_INTERNAL_API_KEY = "test-key";
  const requests = [];
  t.mock.method(globalThis, "fetch", async (url, options) => {
    requests.push({ url: new URL(url), options });
    return { ok: true, status: 200, async text() { return '{"ok":true,"hold_id":7}'; } };
  });
  const tools = collectTools({}, { attentionHoldsEnabled: true });
  await tools.nbhd_hold_topic.execute("hold", { topic: "  [PERSON_1]'s tax bill  ", resume_on: "2026-11-06" });
  await tools.nbhd_hold_topic.execute("indefinite", { topic: "gym" });
  await tools.nbhd_release_hold.execute("release", { hold_id: 7 });
  assert.equal(requests[0].url.pathname, "/api/v1/integrations/runtime/tenant-test/attention/hold/");
  assert.deepEqual(JSON.parse(requests[0].options.body), { topic: "  [PERSON_1]'s tax bill  ", resume_on: "2026-11-06" });
  assert.deepEqual(JSON.parse(requests[1].options.body), { topic: "gym" });
  assert.equal(requests[2].url.pathname, "/api/v1/integrations/runtime/tenant-test/attention/release/");
  assert.deepEqual(JSON.parse(requests[2].options.body), { hold_id: 7 });
  assert.equal(requests[0].options.headers["X-NBHD-Internal-Key"], "test-key");
  assert.equal(requests[0].options.headers["X-NBHD-Tenant-Id"], "tenant-test");
});

test("send tool surfaces on_hold rewrite instruction verbatim", async (t) => {
  const saved = { ...process.env };
  t.after(() => { process.env = saved; });
  process.env.NBHD_API_BASE_URL = "https://nbhd.test";
  process.env.NBHD_TENANT_ID = "tenant-test";
  process.env.NBHD_INTERNAL_API_KEY = "test-key";
  const payload = { delivered: false, skipped: "on_hold", detail: "Drop that part and send again without it, or send nothing. Keep the hold in place." };
  const requests = [];
  t.mock.method(globalThis, "fetch", async (_url, options) => {
    requests.push(options);
    return { ok: true, status: 200, async text() { return JSON.stringify(payload); } };
  });
  // OpenClawPluginToolContext.sessionKey is defined in the pinned image's
  // dist/plugin-entry-Cc00OvUf.d.ts:22881; this is tool context, not a hook event.
  const tool = collectTools({ sessionKey: "agent:main:cron:real-job-id:run:run-id" }).nbhd_send_to_user;
  const result = await tool.execute("send", { message: "How is the gym?" });
  assert.deepEqual(result.details.json, payload);
  assert.deepEqual(JSON.parse(result.content[0].text), payload);
  assert.equal(requests[0].headers["X-NBHD-Cron-Job-Id"], "real-job-id");
});
