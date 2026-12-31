import assert from "node:assert/strict";
import test from "node:test";

import { mergeSuggestions } from "./suggestions";
import type { HorizonsPendingExtraction, NightlySuggestion } from "./types";

const item: HorizonsPendingExtraction = { id: "a", kind: "task", text: "Ask about samples", parent_title: "Visit the shop", confidence: "medium", source_date: "2026-12-29", created_at: "2026-12-29T12:00:00Z" };
const change: NightlySuggestion = { id: "b", source: "change", kind: "task_complete", text: "Book the dentist", question: "Mark this as done?", detail: "booked it", approve_label: "Mark done", state: "waiting", outcome: "", can_undo: false, source_date: "2026-12-29" };

test("changes to existing items come first, then new ones", () => {
  const merged = mergeSuggestions([item], [change], []);
  assert.deepEqual(merged.map((s) => [s.id, s.approve_label]), [["b", "Mark done"], ["a", "Add task"]]);
  assert.equal(merged[1].detail, "A step for: Visit the shop");
});

test("an answered suggestion stays with its outcome after the server drops it", () => {
  const done: NightlySuggestion = { ...change, state: "approved", outcome: "Marked done", can_undo: true };
  assert.deepEqual(mergeSuggestions([item], [], [done]).map((s) => [s.id, s.state]), [["a", "waiting"], ["b", "approved"]]);
  assert.deepEqual(mergeSuggestions([item], [], [done], ["b", "a"]).map((s) => s.id), ["b", "a"]);
  assert.equal(mergeSuggestions([], [change], [done]).length, 1);
});
