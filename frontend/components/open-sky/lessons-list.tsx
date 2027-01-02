"use client";

import { type FormEvent, type ReactNode, useEffect, useLayoutEffect, useRef, useState } from "react";

import { OpenSkyPageHeader } from "@/components/open-sky/primitives";
import { groupByTheme } from "@/lib/lesson-themes";
import {
  useApproveLessonMutation,
  useDeleteLessonMutation,
  useDismissLessonMutation,
  useLessonsQuery,
  usePendingLessonsQuery,
  useUpdateLessonMutation,
} from "@/lib/queries";
import type { Lesson } from "@/lib/types";

function dayLabel(iso: string): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "";
  const sameYear = date.getFullYear() === new Date().getFullYear();
  return date.toLocaleDateString(undefined, { month: "short", day: "numeric", year: sameYear ? undefined : "numeric" });
}

/** A serif heading over hairline-divided rows. */
function Group({ title, note, children }: { title?: string; note?: string; children: ReactNode }) {
  return (
    <section aria-label={title}>
      {title ? <h2 className="os-serif text-[2rem] leading-tight text-white">{title}</h2> : null}
      {note ? <p className="mt-1.5 text-[1rem] text-os-muted">{note}</p> : null}
      <ul className={title ? "os-hairline-top mt-3.5" : "os-hairline-top"}>{children}</ul>
    </section>
  );
}

function WaitingLesson({ lesson }: { lesson: Lesson }) {
  const approve = useApproveLessonMutation();
  const dismiss = useDismissLessonMutation();
  // Stay disabled after success too: the row leaves when the list refetches.
  const busy = approve.isPending || dismiss.isPending || approve.isSuccess || dismiss.isSuccess;
  return (
    <li className="os-hairline-bottom py-5">
      <p className="os-serif break-words text-[1.625rem] leading-[1.3] text-white sm:text-[1.75rem]">{lesson.text}</p>
      {lesson.context ? <p className="mt-2 break-words text-[1rem] text-os-muted">{lesson.context}</p> : null}
      <div className="mt-2.5 flex flex-wrap items-center justify-between gap-x-3">
        <span className="text-[0.875rem] text-os-faint">Suggested {dayLabel(lesson.suggested_at)}</span>
        <div className="flex gap-6">
          <button type="button" disabled={busy} onClick={() => dismiss.mutate(lesson.id)} aria-label={`Dismiss: ${lesson.text}`} className="os-focus min-h-[44px] rounded text-[1rem] text-os-muted hover:text-os-ink disabled:opacity-50">
            Dismiss
          </button>
          <button type="button" disabled={busy} onClick={() => approve.mutate(lesson.id)} aria-label={`Approve: ${lesson.text}`} className="os-focus min-h-[44px] rounded text-[1rem] font-medium text-os-accent hover:underline disabled:opacity-50">
            {approve.isPending ? "Approving…" : "Approve"}
          </button>
        </div>
      </div>
      {approve.isError || dismiss.isError ? (
        <p role="alert" className="text-[0.875rem] text-os-danger">That didn&rsquo;t save. Try again.</p>
      ) : null}
    </li>
  );
}

function LessonMenu({ lesson, onFix, onDelete }: { lesson: Lesson; onFix: () => void; onDelete: () => void }) {
  const [open, setOpen] = useState(false);
  const ref = useRef<HTMLDivElement>(null);
  const triggerRef = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    if (!open) return;
    const onDown = (e: MouseEvent) => {
      if (!ref.current?.contains(e.target as Node)) setOpen(false);
    };
    const onEsc = (e: KeyboardEvent) => {
      if (e.key !== "Escape") return;
      setOpen(false);
      triggerRef.current?.focus();
    };
    document.addEventListener("mousedown", onDown);
    document.addEventListener("keydown", onEsc);
    return () => {
      document.removeEventListener("mousedown", onDown);
      document.removeEventListener("keydown", onEsc);
    };
  }, [open]);
  const choose = (action: () => void) => {
    setOpen(false);
    // The chosen item unmounts, so leave focus somewhere the dialog can return it.
    triggerRef.current?.focus();
    action();
  };
  const item = "os-focus flex min-h-[44px] w-full items-center rounded-xl px-3 text-left text-[0.9375rem] hover:bg-os-accent-soft";
  return (
    <div ref={ref} className="relative shrink-0">
      <button
        ref={triggerRef}
        type="button"
        onClick={() => setOpen((v) => !v)}
        aria-label={`Fix or delete: ${lesson.text}`}
        aria-expanded={open}
        className="os-focus flex h-11 w-11 items-center justify-center rounded-full text-os-muted hover:text-os-ink"
      >
        <svg width="20" height="20" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true">
          <circle cx="5" cy="12" r="1.6" /><circle cx="12" cy="12" r="1.6" /><circle cx="19" cy="12" r="1.6" />
        </svg>
      </button>
      {open ? (
        <div className="absolute right-0 top-full z-20 w-44 rounded-2xl border border-os-hairline bg-os-surface-solid p-2">
          <button type="button" onClick={() => choose(onFix)} className={`${item} text-os-ink`}>Fix the words</button>
          <button type="button" onClick={() => choose(onDelete)} className={`${item} text-os-danger`}>Delete</button>
        </div>
      ) : null}
    </div>
  );
}

function FixLesson({ lesson, onDone }: { lesson: Lesson; onDone: () => void }) {
  const update = useUpdateLessonMutation();
  const [text, setText] = useState(lesson.text);
  const next = text.trim();
  const save = (e: FormEvent) => {
    e.preventDefault();
    if (next === lesson.text) onDone();
    else update.mutate({ id: lesson.id, text: next }, { onSuccess: onDone });
  };
  return (
    <form onSubmit={save} className="min-w-0 flex-1">
      <textarea
        autoFocus
        aria-label="Fix the words"
        value={text}
        onChange={(e) => setText(e.target.value)}
        onKeyDown={(e) => {
          if (e.key === "Escape" && !update.isPending) onDone();
        }}
        rows={3}
        className="os-focus block w-full resize-y rounded-xl border border-os-ring bg-transparent px-3 py-2.5 text-[1.0625rem] leading-normal text-os-ink"
      />
      <div className="mt-2 flex items-center justify-end gap-5">
        {update.isError ? <p role="alert" className="mr-auto text-[0.875rem] text-os-danger">That didn&rsquo;t save. Try again.</p> : null}
        <button type="button" disabled={update.isPending} onClick={onDone} className="os-focus os-btn-text rounded">Cancel</button>
        <button type="submit" disabled={!next || update.isPending} className="os-focus os-btn">{update.isPending ? "Saving…" : "Save"}</button>
      </div>
    </form>
  );
}

function LessonRow({ lesson, onDelete }: { lesson: Lesson; onDelete: () => void }) {
  const [fixing, setFixing] = useState(false);
  const rowRef = useRef<HTMLLIElement>(null);
  const doneFixing = () => {
    setFixing(false);
    requestAnimationFrame(() => rowRef.current?.querySelector("button")?.focus());
  };
  return (
    <li ref={rowRef} className="os-hairline-bottom flex min-h-[72px] items-center gap-3.5 py-3">
      {fixing ? (
        <FixLesson lesson={lesson} onDone={doneFixing} />
      ) : (
        <>
          <div className="min-w-0 flex-1">
            <p className="break-words text-[1.0625rem] leading-normal text-os-ink">{lesson.text}</p>
            <p className="mt-0.5 text-[0.875rem] text-os-faint">{dayLabel(lesson.created_at)}</p>
          </div>
          <LessonMenu lesson={lesson} onFix={() => setFixing(true)} onDelete={onDelete} />
        </>
      )}
    </li>
  );
}

/** Native modal: the browser traps focus, handles Escape and sits above everything. */
function DeleteDialog({ lesson, onClose, onDeleted }: { lesson: Lesson; onClose: () => void; onDeleted: () => void }) {
  const remove = useDeleteLessonMutation();
  const ref = useRef<HTMLDialogElement>(null);
  // Layout, not passive: closing must run while the dialog is still in the page,
  // or the browser can't hand focus back to the row that opened it.
  useLayoutEffect(() => {
    const dialog = ref.current;
    dialog?.showModal();
    return () => dialog?.close();
  }, []);
  return (
    <dialog
      ref={ref}
      aria-labelledby="delete-lesson-title"
      onCancel={(e) => {
        e.preventDefault();
        if (!remove.isPending) onClose();
      }}
      className="m-auto w-[calc(100vw-2.5rem)] max-w-[440px] rounded-3xl border border-os-hairline bg-os-surface-solid p-7 text-os-ink backdrop:bg-overlay"
    >
      <h2 id="delete-lesson-title" className="os-serif text-[2rem] leading-tight text-white">Delete this lesson for good?</h2>
      <p className="mt-3.5 max-h-[40dvh] overflow-y-auto break-words text-[1.0625rem]">&ldquo;{lesson.text}&rdquo;</p>
      <p className="mt-3.5 text-[1rem] text-os-muted">It will be erased from Constellation. You can&rsquo;t get it back.</p>
      {remove.isError ? <p role="alert" className="mt-3 text-[0.875rem] text-os-danger">It wasn&rsquo;t deleted. Try again.</p> : null}
      <div className="mt-6 flex flex-wrap justify-end gap-3">
        <button type="button" autoFocus disabled={remove.isPending} onClick={onClose} className="os-focus min-h-[48px] rounded-full border border-os-ring px-5 text-[1rem] disabled:opacity-50">
          Cancel
        </button>
        <button type="button" disabled={remove.isPending} onClick={() => remove.mutate(lesson.id, { onSuccess: onDeleted })} className="os-focus min-h-[48px] rounded-full border border-os-danger px-5 text-[1rem] text-os-danger hover:bg-os-danger/10 disabled:opacity-50">
          {remove.isPending ? "Deleting…" : "Delete for good"}
        </button>
      </div>
    </dialog>
  );
}

/** Constellation: what the assistant has learned, as a list grouped by theme. */
export function LessonsList() {
  const lessons = useLessonsQuery();
  const pending = usePendingLessonsQuery();
  const [deleting, setDeleting] = useState<Lesson | null>(null);
  const listRef = useRef<HTMLDivElement>(null);

  const themes = groupByTheme(lessons.data ?? []);
  const waiting = [...(pending.data ?? [])].sort((a, b) => Date.parse(b.suggested_at) - Date.parse(a.suggested_at));
  const hasNamedTheme = themes.some((t) => t.name);

  return (
    <div className="max-w-[640px] pb-4">
      <OpenSkyPageHeader title="Constellation" subtitle="What I&rsquo;ve learned about you" />
      <div ref={listRef} tabIndex={-1} className="space-y-11 pt-2 outline-none">
        {waiting.length ? (
          <Group title="Waiting for you" note="Your assistant uses a lesson only after you approve it.">
            {waiting.map((lesson) => <WaitingLesson key={lesson.id} lesson={lesson} />)}
          </Group>
        ) : null}
        {pending.isError ? <p role="alert" className="text-[1rem] text-os-muted">Couldn&rsquo;t check for lessons waiting for you.</p> : null}
        {themes.map((theme) => (
          <Group key={theme.name} title={theme.name || (hasNamedTheme ? "Other lessons" : undefined)}>
            {theme.lessons.map((lesson) => <LessonRow key={lesson.id} lesson={lesson} onDelete={() => setDeleting(lesson)} />)}
          </Group>
        ))}
        {lessons.isPending ? <p className="text-[1rem] text-os-muted">Loading your lessons…</p> : null}
        {lessons.isError && !lessons.data ? (
          <div role="alert">
            <p className="text-[1rem] text-os-ink">Couldn&rsquo;t load your lessons.</p>
            <button type="button" onClick={() => void lessons.refetch()} className="os-focus os-btn mt-3">Try again</button>
          </div>
        ) : null}
        {lessons.data && !themes.length ? (
          <p className="text-[1rem] text-os-muted">Nothing here yet. As you talk with your assistant, the lessons you approve appear here.</p>
        ) : null}
      </div>
      {deleting ? (
        <DeleteDialog
          key={deleting.id}
          lesson={deleting}
          onClose={() => setDeleting(null)}
          onDeleted={() => {
            setDeleting(null);
            // The row that opened the dialog is gone, so keep focus on the list.
            requestAnimationFrame(() => listRef.current?.focus({ preventScroll: true }));
          }}
        />
      ) : null}
    </div>
  );
}
