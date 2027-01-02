import type { Lesson } from "./types";

export interface LessonTheme {
  /** Empty for lessons the server hasn't placed in a theme. */
  name: string;
  lessons: Lesson[];
}

function newestFirst(a: Lesson, b: Lesson): number {
  return Date.parse(b.created_at) - Date.parse(a.created_at) || b.id - a.id;
}

/**
 * Lessons under the themes the server named. Lessons and themes both run
 * newest first; lessons without a named theme come last, as one unnamed group.
 */
export function groupByTheme(lessons: Lesson[]): LessonTheme[] {
  const themes = new Map<string, Lesson[]>();
  const other: Lesson[] = [];
  for (const lesson of [...lessons].sort(newestFirst)) {
    const name = lesson.cluster_id === null ? "" : lesson.cluster_label.trim();
    if (!name) other.push(lesson);
    else if (themes.has(name)) themes.get(name)!.push(lesson);
    else themes.set(name, [lesson]);
  }
  const groups = [...themes].map(([name, items]) => ({ name, lessons: items }));
  if (other.length) groups.push({ name: "", lessons: other });
  return groups;
}
