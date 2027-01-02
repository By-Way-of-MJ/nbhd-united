// Spec for the Constellation list's grouping. Pure functions only — runnable
// with Node's built-in runner after a tsc transpile.
import { test } from "node:test";
import assert from "node:assert/strict";

import { groupByTheme } from "./lesson-themes";
import type { Lesson } from "./types";

function lesson(id: number, day: string, label = "", clusterId: number | null = label ? 1 : null): Lesson {
  return {
    id, text: `Lesson ${id}`, context: "", tags: [], cluster_id: clusterId, cluster_label: label,
    source_type: "journal", source_ref: "", status: "approved", suggested_at: day, approved_at: day, created_at: day,
  };
}

const shape = (lessons: Lesson[]) => groupByTheme(lessons).map((t) => [t.name, t.lessons.map((l) => l.id)]);

test("themes and their lessons run newest first, with unthemed lessons last", () => {
  assert.deepEqual(
    shape([
      lesson(1, "2026-01-01", "Swimming"),
      lesson(2, "2026-01-09"),
      lesson(3, "2026-01-05", "Cooking", 2),
      lesson(4, "2026-01-08", "Swimming"),
    ]),
    [["Swimming", [4, 1]], ["Cooking", [3]], ["", [2]]],
  );
});

test("a theme without a usable name falls into the unnamed group", () => {
  assert.deepEqual(shape([lesson(1, "2026-01-01", "  ", 7), lesson(2, "2026-01-02", "Old name", null)]), [["", [2, 1]]]);
});

test("two clusters with the same name share one heading", () => {
  assert.deepEqual(shape([lesson(1, "2026-01-01", "Rest", 1), lesson(2, "2026-01-02", "Rest", 2)]), [["Rest", [2, 1]]]);
});

test("no lessons, no groups", () => {
  assert.deepEqual(shape([]), []);
});
