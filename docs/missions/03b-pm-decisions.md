# Missions · Task and ask model — orchestrator decisions

Decided 2026-12-17 by the orchestrator (Opus 5.5) on astra's design (`03-pm-model.md`), under MJ's instruction that final calls rest with Opus. Every call is reversible; MJ can overrule any of them. Where this file and `03-pm-model.md` disagree, this file wins.

## Accepted from 03-pm-model.md

- **Two things, not one.** A *task* is the work (schedule, dependencies, close-out). An *ask* is a request that puts one person on a task, answered yes / no / different dates / smaller. This replaces "steps are asks" (01b item 7). A task can exist with nobody asked yet.
- **Storage:** task = `SharedGoalStep` (UI name "task"); a person on a task = `SharedGoalStepAssignment` (one row per person per task); directed ask = that row while `asked`/`countered`. No separate Ask table.
- **Each person finishes their own part** (`part_done_at`, `part_note`, `part_link` on the assignment). The task is *ready to close* when at least the minimum number of people are on it and every one of them has finished. It never closes by itself.
- **Close-out with verification** (MJ 2026-12-17): an organizer or the owner checks the parts and closes the task (`in_review` → `done`), or sends a question to one person, which reopens only that person's part. Early close is allowed with the same check and a short reason.
- **Cancel** is a new terminal task status (`cancelled`), separate from done. Legacy `skipped` stays as history.
- **Headcount on the task:** minimum (default 1), optional target, optional maximum (hard cap).
- **Audit history** (MJ 2026-12-17): one new insert-only table, `MissionAuditEntry` — who, when, what changed (before/after) for every create, edit, cancel, close and role change. Owners and organizers read it; members never see who declined or stepped back.
- **Suggestions** go through the existing proposal queue for organizer review; approving one creates a task, never consent.
- **Equal helpers.** No "lead" role on a task.
- Build order changes as in §6 of 03, with the changes below.

## Changed or simplified by the orchestrator

1. **Re-confirm only when the promise changes.** 03 asks everyone to re-confirm after any "material" edit. That's too much friction for friends. Only a **date change** or a **new blocker** asks people on the task "Still works for me / No thanks". A title, description or headcount edit keeps everyone on the task and sends the 1b "a step changed" ping. Each edit is still recorded in the audit history.
2. **Horizons keeps working in slice 3.** 03 turns off the private to-do copy for new missions until slice 4. Instead, keep the copy but change its meaning. Saying yes adds one private to-do. Ticking it means **"my part is done"**: it submits my part and never closes the shared task. A close, cancel or step-back by the organizer clears it. This fixes the root bug (a private tick used to close the whole shared task) without taking Horizons away from MJ.
3. **No terms_revision / round counters in slice 3.** A date change sets the people on the task back to *asked*, which is enough. Add revision counters only if a race shows up in tests.
4. **No open calls ("anyone can volunteer") until slice 5**, as planned. Slice 3 is directed asks only, one or several people.
5. **Names in small groups:** pending MJ's answer on the "switch to totals at 5" question. Until then the plan keeps names in invited missions with fewer than 5 members and totals at 5+. 03 suggests helpers opt in to being named even in small groups; this is one of the open questions below.
6. **Hidden-group verification below five** (03 Q3): take 03's recommendation A (combine checks by outcome). It only applies to large or link missions, which come in later slices. Not asking MJ.
7. **A helping organizer may verify their own task** (03 Q1, option A), with the close recorded in the audit history. A two-friend project must be able to finish.

## Slice 3 (first phone-usable version for MJ), restated

On two phones: MJ creates a mission, invites a friend, names an organizer, creates a task and asks one or two people. The friend sees it in *Needs you* and answers privately: yes, no, different dates or smaller. Yes puts it in their Horizons. Each person marks their part done, in the mission or by ticking their Horizons to-do. MJ sees *Ready to close*, checks each part and closes it, or sends a question back. MJ can also cancel, reopen, or edit, and every change shows in the task's history. Not in slice 3: open calls, cards, Sky changes, link joining.

## Open questions for MJ

1. **Names on a small task.** (a) In small invited missions, people on a task are shown by name automatically. (b) Each person chooses whether they're shown; otherwise only totals. Recommend **(a)**. These are friends who invited each other, and names help them coordinate.
2. **Big groups:** answered by MJ's reply to the "switch to totals at 5" comment, still open.
