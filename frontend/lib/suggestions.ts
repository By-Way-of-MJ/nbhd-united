import type { HorizonsPendingExtraction, NightlySuggestion } from "./types";

function fromItem(item: HorizonsPendingExtraction): NightlySuggestion {
  const goal = item.kind === "goal";
  return {
    id: item.id,
    source: "item",
    kind: item.kind,
    text: item.text,
    question: goal ? "Add this goal?" : "Add this to-do?",
    detail: item.parent_title ? `A step for: ${item.parent_title}` : "",
    approve_label: goal ? "Add goal" : "Add task",
    state: "waiting",
    outcome: "",
    can_undo: false,
    source_date: item.source_date,
  };
}

/** Waiting suggestions from the server, plus the ones answered on this page. */
export function mergeSuggestions(
  items: HorizonsPendingExtraction[],
  changes: NightlySuggestion[],
  answered: NightlySuggestion[],
  /** Ids in the order already on screen, so a card never moves when it is answered. */
  order: string[] = [],
): NightlySuggestion[] {
  const local = new Map(answered.map((suggestion) => [suggestion.id, suggestion]));
  const waiting = [...changes, ...items.map(fromItem)].map((suggestion) => local.get(suggestion.id) ?? suggestion);
  const listed = new Set(waiting.map((suggestion) => suggestion.id));
  const all = [...waiting, ...answered.filter((suggestion) => !listed.has(suggestion.id))];
  const place = (suggestion: NightlySuggestion) => {
    const index = order.indexOf(suggestion.id);
    return index === -1 ? order.length : index;
  };
  return all.sort((a, b) => place(a) - place(b));
}
