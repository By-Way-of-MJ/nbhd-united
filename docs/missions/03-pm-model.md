# Missions · Who’s in, what’s done, and who checks it?

**Design recommendation for Opus and MJ · 17 December 2026**

“Set up the picnic tables by Saturday” is one **task**. “Could you help?” is an **ask**. Jo says yes. Sam suggests Sunday. The plan still has one task, Saturday is still the date, and only Jo has work in Horizons. If the organizer changes it to Sunday, both get a choice. Neither has agreed to Sunday yet.

Suppose both agree. Jo taps **My part is done**. Sam still has work. When Sam finishes, the organizer sees **Ready to close**, checks the result and taps **Verify and close**. Only then does the milestone advance. If setting up and collecting tables need different dates or checks, make two tasks.

This revises [decision 7](01b-decisions.md) and the [proposal](02-proposal.md). A task can exist without asking anyone. It can have several directed asks and one open call for help. An answer belongs to one person. Closing belongs to the task. Keep one plan, one calendar and one copy of the work.

## 1. Vocabulary and storage

Python paths below are relative to `apps/friends/` unless qualified. Lines refer to this worktree (`23ae15c3`). **Gate** means `origin/feat/missions-1a-gate-tests` at `822daa14`. Fields described as additions are proposals.

| Term | Meaning | Who creates it | Existing home and fit |
|---|---|---|---|
| Mission | A shared project has its own membership and access setting. | Creator becomes owner | Reuse `SharedGoal.status/target_date/version` and `SharedGoalMembership.role/status/muted` (`models.py:512–576`). Widen role for organizer, add access settings. |
| Milestone | A checkpoint groups tasks toward a target date. | Owner or organizer | Reuse `SharedGoalMilestone.target_date/reached_at` and step `milestone` (`models.py:754–781`). |
| Task | One result has one schedule, dependencies and close-out. | Owner or organizer | Rename Step in UI. Extend `SharedGoalStep.title/description/start_date/due_date/status/version` (`models.py:768–806`). Reuse `SharedGoalStepDependency.blocker/blocked` (`models.py:879–891`). |
| Ask | A request invites one member or anyone eligible to take part. | Owner or organizer | Directed uses `SharedGoalStepAssignment.membership/asked_by/asked_at/status/counter_start/counter_due/note` (`models.py:838–876`). Add withdrawal and open-call fields. |
| Participant | A member who says yes or volunteers controls their own part. | That member alone | Reuse `SharedGoalStepAssignment.status=accepted`, unique by step and membership (`models.py:838–876`). Add individual progress. Equal participants, no lead role or implied editing power. |
| Suggestion | A proposed task waits for organizer review. | Active member | Extend `PendingProjectAction.payload/status/expires_at/result` with audience. Keep `ProjectDraft.payload` private (`models.py:894–940`). |
| Note / proof | A note is shared discussion, while proof is what I submit for verification. | Member writes a note, participant supplies proof | Reuse `SharedGoalStepNote.text/author` and `SharedGoalStepNotePhoto.image` (`models.py:809–835`). Step `done_note/done_link` hold only one pair (`models.py:789–793`). Add proof on assignment. |
| Verification / close-out | A reviewer checks the outcome and closes or asks for clarification. | Owner or organizer | Reuse `in_review`, `reviewed_by`, `reviewed_at` and `completed_at` (`models.py:769–799`). Change rules. |
| Audit entry | A permanent record explains a change to the work or request. | Service, with actor | `SharedGoalUpdate.kind/text/payload/created_at` (`models.py:582–619`) feeds activity. Add one protected history table (§3). |
| Private to-do | A journal task may be an older personal copy of shared work. | Today the service can create it on yes | Preserve `journal.Task.tenant/status/related_ref` (`apps/journal/models.py:497–558`) and assignment `task` (`models.py:855`). Retire mirroring. |
| Prep | My assistant helps me prepare privately for work I took. | Participant starts it | Reuse `StepPrep.membership/step/brief/status/doc_slug` (`models.py:943–971`). Bind runs to current consent. |

## 2. Lifecycles

**Who can act.** Below, “organizer” includes every owner and covers work created by another organizer. Only owners manage membership, roles, access mode and mission lifecycle. Audit those changes. Push invitations and role changes only to their subjects. An invitee can inspect a minimal invitation, join or decline. Joining never accepts work. Active members can suggest, respond to their own asks, volunteer, write permitted notes and leave. An organizer who helps uses exactly the same personal actions.

**How to read the tables.** Each row names the audit event. Administrative events include the field changes in §3. Personal events are private. “None” means no push. “Add” means one live row in my Horizons and eligibility for Sky Next steps when due and unblocked. “Remove” drops active work from both, stops prep and nudges, and invalidates work pins. My submitted part can still appear in Horizons history. Needs you lives inside Mission. It never puts work on Sky.

### Ask · Do you want to help?

| Transition and actor | History | Push | Personal effect |
|---|---|---|---|
| Organizer sends to one eligible active member → `asked`. Selecting three creates a batch with three independent answers. | Directed ask created | Target only | Needs you only |
| Recipient answers `dates` or `smaller` from asked or countered → `countered`. | Counter submitted or revised | None | Off both. Organizer sees only proposed terms and a reply handle. |
| Organizer adopts or dismisses counter → `asked` on revised or original terms respectively. Split smaller work into a separate task if needed. | Offer revised or counter dismissed | Revised offer to recipient only, plus material edit rule below | Needs you, still awaiting explicit yes |
| Recipient answers yes from asked or countered → `accepted` on displayed terms. | Accepted | None | Add |
| Recipient says no or dismisses either pending state → `declined`. Legacy `other` means no. | Declined | None | Clear request. No referral or follow-up. |
| Organizer retracts a pending directed ask → withdrawn. | Ask withdrawn | None | Clear request. No change to task or other people. |
| Organizer publishes open call → available. Any active eligible member can volunteer in one tap. | Call published, then private acceptance per volunteer | None | Only volunteers add work |
| At capacity → filled. Space returns → available while recruiting. | Capacity crossing with triggering event | None | Pause or restore take actions only |
| Organizer withdraws open call → ended. | Call withdrawn | Only current volunteers from that call | No new takes. Existing promises stand. |

A directed yes settles that request. An organizer cannot retract someone’s yes. End the work with **Cancel task**, or let the participant step back. A volunteer with a pending direct request settles it in the same transaction. A prior no or release blocks repeat targeting, including batch retries. Hide suppressed recipients in management history and omit per-target delivery results. Return a neutral receipt so sending cannot probe answers. Only the member may opt back in under a still-valid offer. Treat that as a fresh yes with the same capacity check, audit and feed effect. Never require a reason.

**Headcount belongs to the task.** Minimum defaults to one. Optional target is a planning aim. Optional maximum is a hard cap. Require positive values, minimum ≤ target ≤ maximum where present, and minimum ≤ maximum. Invitations reserve nothing. Reject a cap below current participation. Filling pauses all takes, including directed yes, without turning unanswered requests into declines. Meeting target never closes work.

### Participant · Have I finished my part?

| Transition and actor | History | Push | Personal effect |
|---|---|---|---|
| I accept or volunteer → working, one active part per task | Same acceptance as above | None | Add once |
| Working → submitted by me, with optional note or web link. I can revise proof. | Part submitted or revised | None | Remove active work |
| I undo before close, or organizer returns my submission with a specific question during review → working | Undo or review question | Only the questioned participant | Restore my work, show any question and clear my done timestamp. Others keep their credit. I can resubmit. |
| I step back from working, submitted, questioned or awaiting renewed consent → `released` | Private release | None | Remove, clear current proof and credit, free slot |
| I leave or owner removes me | Membership change and private releases | None | End pending offers and participation, revoke access and grants immediately. Rejoining restores nothing. |

Allow quiet decline or release even during review, after close or cancellation, and in finished or archived missions. Recompute live counts. Never undo a terminal task or historical verification on withdrawal. No public hand-off line.

### Task · Is the result ready?

Evaluate after every relevant write, including release. Let P count current, consenting participants and D their submitted parts. **Ready to close requires P ≥ minimum and D = P.** Zero people never qualifies. Below minimum, recruitment continues and finished parts stay submitted. At two finished out of two with minimum two and target four, review starts. If a third joined first, wait for all three.

| Transition and actor | History | Push | Personal effect |
|---|---|---|---|
| Organizer creates → `open`, optionally sends asks separately | Created | None | None |
| First acceptance → `in_progress`. Last release → `open`. | Started or unstaffed | None | Acceptance or release effect only |
| Rule met → `in_review`. Pause outstanding asks and volunteering. | Submitted for review | None | Organizer’s Needs you. No new personal work. |
| Rule no longer met → `in_progress` if P > 0, else `open`. Resume eligible asks. | Review returned | Only a direct question as above | Recompute only affected rows |
| Organizer reviews submissions and confirms current version → `done` (Closed) | Verified and closed | None | Remove from both |
| Organizer closes early from open or in progress after the same check, recording what sufficed despite gaps → `done` | Verified early, rationale and counts | Current participants only | Remove. Never mark unfinished parts done. |
| Organizer cancels any unfinished task → `cancelled` | Cancelled | Current participants only | Remove and end all asks. Retain history. |
| Organizer reopens done → `open` | Reopened, previous verification retained in history | None | Fresh round, no revived asks, credit, prep or commitments |

Normal close and early close both end recruitment. Clear outstanding asks from Needs you without recording imaginary declines. Verify the result even if nobody attached proof. If no work is needed, cancel. Cancellation is terminal. Preserve legacy `skipped` as history. A reviewer can be a participant under the recommended rule in §7. Never auto-confirm when no reviewer is available.

**Edits.** An organizer can edit any live task or ask. Order and milestone grouping change only the plan. Log both, keep consent, send nothing. Treat changes to title, description, dates, required work, headcount or added prerequisites as material. Preview the impact. Saving advances the terms revision, invalidates old taps, resets counteroffers to awaiting answer and returns the task to open. Previous participants see **Still works for me / No thanks** in Mission. Remove active work and invalidate prior proof. Yes restores work without credit, No thanks releases it. Log either as a private answer. Neither pushes. Push the change only to those who had taken it on. Pending recipients read current terms before answering. Replacing a target means retract then send. Never transfer consent.

**Calendar.** Organizers add/remove same-mission edges, reject cycles and require start ≤ due. Keep calendar days, same-day handoffs, unknown finishes, downstream slip and critical slack ≤ 0 (`plan_projection.py:68–144,169–199`). Forecasts never rewrite promises. Allow taking blocked work, show it waiting in Horizons, keep it off Next steps. A part may finish early. Require resolved blockers for verification, including early close. Adding a prerequisite requires renewed consent. Removing one only relaxes a constraint. Log it and refresh the schedule without resetting submissions. Review still blocks successors. Done, cancelled and legacy skipped resolve edges. Reopening reblocks unfinished successors without undoing verified work. Log block changes, refresh both views, no push.

Organizers create, edit or remove milestones. Removing one ungroups its tasks. Log each change. Recompute both affected groups on moves. Set `reached_at` only for a nonempty set of included tasks all verified closed. Exclude cancelled and skipped. Clear on regression. Record reached or reopened once per crossing. No push or personal item. Today even an all-skipped group can qualify and reaching sends a notification (`access.py:1910–1915`, `project_services.py:689–703`).

## 3. Implementation boundaries

**One task, many requests.** Replace the step-wide mode in 02 §1 with nullable `open_ask_id`, opener and opened time on the step. Clearing the ID ends that call. Give each directed offer a fresh `ask_id` on the reusable assignment. Add `withdrawn_at` distinct from `released_at`. Check the live ID on every reply so an old link cannot answer a replacement. Store volunteer origin as the call UUID and use self for required `asked_by`. A new call gets a new ID. No volunteer rows before a take. Current state plus audit covers successive offers without a separate Ask table.

Add `cancelled` to step status and add `min_participants`, `target_participants`, `max_participants`, `participant_count`, `done_count`, `declined_count`, `withdrawn_count`, `round` and `terms_revision`. On assignment add matching round and revision, `show_as_helper` (off by default), `part_done_at/part_note/part_link` and current review question. Keep `status=accepted` through submission. Derive withdrawn requests from `withdrawn_at`. Count only current-round member decisions in `declined_count` and `withdrawn_count` (releases), excluding organizer retractions. A prior revision’s acceptance in this round means awaiting consent. A prior round grants no rights. On reopen clear step completion and review stamps. Never reuse stale proof, counter or question fields on a fresh yes. Reset current counters on round change, and P/D on material edit, without rewriting the roster. Preserve opt-outs and lifetime reminder budget. Count tasks and verified tasks separately from calls and people. Never infer consent from a link to a journal task.

**Write once.** Under the mission lock, authorize again, lock affected memberships, steps and assignments in ID order, proposal last. Check terms, round, capacity and actor’s current state. Bind verification to a version that changes with submissions, proof and releases. Return conflict and refresh stale decisions. Apply only actual counter deltas, transition, audit and milestone effects atomically. Deduplicate retries by operation ID. After commit page direct recipients, dedupe per event and person, exclude actor, later joiners, withdrawals, blocks and mutes, recheck access. Generic copy only. No crew refresh.

**One new table proposed, `MissionAuditEntry`.** Use mission FK, stable task/ask references, actor ID snapshot, server time, operation ID and sequence, kind, visibility and typed before/after changes. Include every created field, edit and cancellation, even across authors. Record reviewer, decision, reviewed version and time. Unique operation/sequence, index by mission, task, time and ID. Insert only, enforce immutability in storage, purge only with mission. No cascading actor FK. Assignment fields would overwrite history. Activity text is rewritten on note edits and its tenant FK cascades (`project_notes.py:112–142`, `models.py:609–616`). Keep activity as safe references only. Even Gate `access.py:1427–1431` filters blocked authors without enforcing an audit audience.

Owners and organizers alone read management history. Separate private transitions from it, including actor, answer and timing. Never expose individual refusals or departures through correlated events, receipts or target history. Record system transitions as system actions. No proof body, private counter text, prep or journal content in history. Notes use author edits and existing moderation. Append note references on create/edit/removal, no push or feed change.

**Gate changes.** This checkout uses `access.py:1409–1440` and `project_permissions.py:8–31`. Build on Gate `access.py:1507–1645,1815–1884` and `mission_actions.py:25–71,140–156,173–188`. Route UI, bulk writes, drafts, assistant, jobs and pins through `authorize_mission`. Bind every child to the mission. Add explicit actions for volunteer, retract, part done/undo, early close, audit and suggestion review. Keep `TASK_ACTIONS` private to Journal. `SUGGEST` today means referral. Permit self-release on finished missions. Restrict structure and confirmation to organizers, replacing holder/creator edits, invited targets and any-member asks. Route delete to cancel. Disable the review toggle, “Still yours?” and whole-step completion for converted missions. Reopen requires organizer authority.

Gate `project_services.py:526–627,930–991` currently allows re-asking, creates mirrors, pushes answers and limits release. Replace those paths. Reuse `_set_step_status` (Gate lines 452–458, absent locally), including prep retirement on cancellation. Retire only my prep on submission or release. Invalidate stale runs immediately on revision changes and clean up in batches. For large tasks preserve that immediate denial even when physical prep retirement must be batched (Gate `access.py:2651–2665`). Replace `_finish`’s optional review and `question`’s reminder with mandatory review and a real return path (Gate lines 681–707,834–874). Set `reviewed_by`, `reviewed_at` and `completed_at` at close. Leave `completed_by` null for new shared closes. No single person gets everyone’s credit.

**Suggestions.** Member submits a sanitized proposal explicitly → pending for organizers. Organizer approves once under lock → task, optionally an explicit ask. Reject or expire → nothing published. Log decisions privately, no personal work or push except actual requests. Keep existing proposals private by default (`project_assistant.py:598–621,758–773`). Never promote assistant drafts or legacy `PendingGoalAction` (`models.py:625–640`) implicitly.

## 4. What people can see

**Five governs people totals.** The [accepted policy](01b-decisions.md) uses a separate mission-size rule for names. The extra switch for small tasks below is proposed (§7).

- **Me.** Always show my own answer, progress, proof, questions and permitted actions. No public waiting-on names, overdue lists, comparisons or streaks.
- **Small invited group.** Allow familiar names on the mission roster and in the directed picker. For a task with 1–4 participants, offer voluntary “show me as helping” names only. Default private. At five switch the task to totals and keep names hidden if it shrinks. Store that choice on assignment and the permanent visibility limit on the step. Never label anyone asked, declined, withdrawn, done or unfinished.
- **Large or link mission.** Above 12 active plus invited, or on enabling links, latch mission `totals_only` permanently. No names even on tiny tasks, no roster, avatars, search, identifying notes/photos or named activity. Open calls for hidden members. Link joiners always stay anonymous.
- **Numbers.** Every people count from 0–4 reads “fewer than 5”. At 5+ show exact totals only when safe. For six participating and five finished, hide the split that reveals one unfinished. No raw numbers behind labels, remainders, percentages or per-reply events. Only organizers see thresholded decline and release totals. Count tasks and published asks exactly. Count one batch request once by operation ID on summaries. Its directed recipients count people. Never show a response breakdown by batch.
- **Verification.** Members see task state and “Verified”, never a checklist of people. Reviewers get submitted evidence separately, with opaque reply handles scoped to that task and revision. No empty slots, identities or exact small totals. In totals-only missions, collect structured checks instead of identifying links or free text. Below five submissions, combine checks by outcome with no per-person rows (§7). A question about a check goes privately only to its submitter(s), without exposing the audience. In small invited groups let reviewers check each submitted note/link. Explain its audience before submission. Named organizer actions stay in restricted audit.

## 5. Patterns worth borrowing

| Product | What to take into Missions |
|---|---|
| Asana | [One assignee and collaborators](https://help.asana.com/s/article/understanding-tasks?language=en-US), with [approval tasks](https://help.asana.com/s/article/approvals) for sign-off. Borrow “request changes” and let several people contribute equally. |
| Linear | [Triage](https://linear.app/docs/triage) accepts or declines incoming issues separately from [single-person assignment](https://linear.app/docs/assigning-issues). Borrow the suggestion queue. Accepting an idea commits nobody. |
| Basecamp | [A to-do](https://github.com/basecamp/bc-api/blob/master/sections/todos.md) can have several assignees and one completion. Keep one shared item, add each person’s own finish and a reviewer. |
| Trello | [Adding card members](https://support.atlassian.com/trello/docs/adding-a-member-to-a-card/) starts watching. [Checklist items](https://support.atlassian.com/trello/docs/adding-checklists-to-cards/) track pieces. Keep the simple interaction, ask first and avoid automatic subscriptions. |
| Jira Service Management | A [customer request and agent work item](https://support.atlassian.com/jira-service-management-cloud/docs/what-are-issues-and-requests/) give different views. [Approval](https://support.atlassian.com/jira-service-management-cloud/docs/what-are-approvals/) can gate a transition. Borrow one explicit check. Keep private preparation outside the workflow. |

## 6. Changes to the build order in 02

**0–1.** Keep safety fixes, quiet delivery, isolation and publishing checks first. Expand the gate matrix and output allowlists above. Treat mission text as untrusted. Never let an assistant consent, verify or publish from private context.

**2.** Renumber from the actual migration tip. Gate already has `0024_retire_closed_step_preps.py`. Add storage, audit and counters behind the mission flag. Backfill existing assignment history as directed, leave unstaffed tasks unadvertised. Preserve historical closures, credit only matching accepted completers with timestamps, resolve old reviews before conversion. Test reruns, count repair and rollback with safe readers retained.

**3 · First phone release.** Use the existing small invited project screens. On two phones MJ invites a connection, who joins. MJ can promote an organizer, create one task, send a directed ask, see its edit history and review the result. The friend answers privately in Needs you, suggests dates, accepts, opens private Prep, steps back or submits proof. MJ can question, verify, close early, cancel and reopen. Run again with two participants on one task. Neither checkbox closes it. Defer open calls, cards and any timeline redesign.

Ship the same directed flow with one or several selected members. Split **New ask** into “Choose or create task” then “Ask for help”. The ask page opens the task with my answer above private Prep. Replace optimistic whole-task ticks, implicit self-accept and named refusals. Decode cancelled explicitly, since unknown status falls back to open. Use server actions and my assignment independently of roster visibility. Update web controls and block incompatible writes. Replace `owners`, `assignments` and named `released` in converted plans with viewer-specific fields (`plan_projection.py:145–168`). Swift sources are from `nbhd-ios` origin/main `540814f9`, absent in the local checkout (`NBHD/Neighborhood/Projects/ProjectModels.swift:199–257,345–353,526–614`, `ProjectViewModel.swift:241–269,314–326,363–427,465–504`).

**Move one safeguard forward from 4.** For new slice 3 missions, keep work in Mission until live readers ship. Skip new mirrors and disable both completion callbacks immediately (`task_links.py:61–110`, `project_services.py:804–834`). Today a private completion can invoke `_finish` and a shared completion can tick the private copy. This change advances the cutoff in 02 only for the new cohort. Keep legacy missions compatible. **4** adds the filtered Horizons/Sky views described above, deduplicates verified old links by ID and preserves every private to-do. No private edits flow back.

**5–12.** Slice 5 adds one atomic volunteer action using the same capacity check as directed yes. Slice 6 adds suggestion review. Keep 7a–c before lifting caps, with paged task, ask, evidence and activity reads and a constant-write 5,000-member open-call test. Keep 8 sharing separate. In 9 allow only my assistant one pre-due mention per task across revisions and reacceptance. Honor Not now and mission opt-out. In 10–11 show task progress, address ask cards by request ID and resolve work pins against current participation on every render. In 12 add `access_mode` alongside 02’s `join_nonce` and `via_link`. In Sharing the owner picks Invite only (default, connections) or Anyone with the link (seven days, revocable, no invitation list or connection required). Disable pending invitations in link mode. Switching back revokes links immediately. Existing memberships keep their privacy.

**Regression checks.** Extend Gate `test_mission_access_matrix.py`, `test_mission_gate.py`, `test_project_children.py`, `test_projects_people_care.py`, `test_projects_v2.py`, `test_plan_projection.py`, `test_project_quiet_pushes.py` and iOS `MissionStepActionsTests` / `MissionNeedsYouTests`. Race last place, stale consent, release versus confirm and double approval. Assert audit rolls back with failed writes. Test threshold cases 0/1/4/5/6, hidden answers, pin revocation and isolation from journal completion.

## 7. Questions for MJ

1. **Can a helping organizer verify?** A. Allow a separate recorded confirmation. B. Require a different organizer. Recommend A so a two-friend project can finish.
2. **Show small-task helpers?** A. Opt-in names below five, then totals. B. Always private with thresholded totals. Recommend A for coordination in invited groups only.
3. **How should hidden groups verify fewer than five submissions?** A. Check evidence grouped by outcome. B. Allow anonymous individual evidence even though counting it reveals group size. Recommend A to preserve the threshold.
