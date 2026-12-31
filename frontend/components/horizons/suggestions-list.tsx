"use client";

import { useState } from "react";

import { useAnswerSuggestionMutation } from "@/lib/queries";
import { mergeSuggestions } from "@/lib/suggestions";
import { HorizonsPendingExtraction, NightlySuggestion } from "@/lib/types";

function formatDate(dateStr: string): string {
  const d = new Date(dateStr + "T00:00:00");
  if (Number.isNaN(d.getTime())) return dateStr;
  return d.toLocaleDateString(undefined, { month: "short", day: "numeric" });
}

/** What the nightly update asks: new items, and changes to ones already on the list. */
export function SuggestionsList({ suggestions, onAnswered, openSky }: {
  suggestions: NightlySuggestion[];
  onAnswered: (suggestion: NightlySuggestion) => void;
  openSky: boolean;
}) {
  return (
    <div className="grid grid-cols-1 gap-4 md:grid-cols-2 md:gap-6 lg:grid-cols-3">
      {suggestions.map((suggestion) => (
        <SuggestionCard key={suggestion.id} suggestion={suggestion} onAnswered={onAnswered} openSky={openSky} />
      ))}
    </div>
  );
}

/**
 * Answered suggestions leave the server's list at once. They stay on screen here,
 * showing the outcome and Undo, until the page is opened again.
 */
export function useSuggestions(items: HorizonsPendingExtraction[], changes: NightlySuggestion[]) {
  const [answered, setAnswered] = useState<NightlySuggestion[]>([]);
  const [order, setOrder] = useState<string[]>([]);
  const suggestions = mergeSuggestions(items, changes, answered, order);
  return {
    suggestions,
    onAnswered: (next: NightlySuggestion) => {
      setOrder(suggestions.map((item) => item.id));
      setAnswered((current) => [...current.filter((item) => item.id !== next.id), next]);
    },
  };
}

function SuggestionCard({ suggestion, onAnswered, openSky }: {
  suggestion: NightlySuggestion;
  onAnswered: (suggestion: NightlySuggestion) => void;
  openSky: boolean;
}) {
  const answer = useAnswerSuggestionMutation();
  const send = (verb: "approve" | "dismiss" | "undo") =>
    answer.mutate({ source: suggestion.source, id: suggestion.id, verb }, { onSuccess: onAnswered });

  const primary = openSky ? "os-btn" : "min-h-11 rounded-lg bg-accent/10 px-4 text-sm text-accent transition-colors hover:bg-accent hover:text-white disabled:opacity-50";
  const secondary = openSky ? "os-btn-text" : "min-h-11 rounded-lg px-3 text-sm text-ink-muted transition-colors hover:text-ink disabled:opacity-50";
  const faint = openSky ? "text-os-faint" : "text-ink-muted";

  return (
    <article className={openSky ? "border-t border-os-hairline py-4" : "glass-card-horizons p-5 md:p-6"}>
      {suggestion.source === "change" ? <p className={`mb-1 text-xs ${faint}`}>{suggestion.question}</p> : null}
      <p className={`text-sm leading-relaxed ${openSky ? "text-os-ink" : "text-ink"}`}>{suggestion.text}</p>
      {suggestion.detail ? (
        <p className={`mt-2 text-xs ${faint}`}>
          {suggestion.source === "change" ? `From your note: ${suggestion.detail}` : suggestion.detail}
        </p>
      ) : null}
      {suggestion.source_date ? <p className={`mt-2 text-xs ${faint}`}>From {formatDate(suggestion.source_date)}</p> : null}
      <div className="mt-3 flex flex-wrap items-center gap-4" aria-live="polite">
        {suggestion.state === "waiting" ? (
          <>
            <button type="button" className={primary} disabled={answer.isPending} onClick={() => send("approve")}>{suggestion.approve_label}</button>
            <button type="button" className={secondary} disabled={answer.isPending} onClick={() => send("dismiss")}>Not now</button>
          </>
        ) : (
          <>
            <span className={`text-sm ${openSky ? "text-os-ink" : "text-signal"}`}>{suggestion.outcome}</span>
            {suggestion.can_undo ? (
              <button type="button" className={secondary} disabled={answer.isPending} onClick={() => send("undo")}>Undo</button>
            ) : null}
          </>
        )}
      </div>
    </article>
  );
}
