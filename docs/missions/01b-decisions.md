# Missions · decisions after Phase 1

Decided 2026-12-16 by the orchestrator (Opus 5.5) under MJ's instruction: "use best decisions … final decision rests with opus 5.5". Every decision here is reversible and is listed so MJ can overrule any one of them. Phase 1 findings were spot-checked against code before deciding (`project_services.ask` has no role check; `MAX_PROJECT_PEOPLE = 12`; `join_mission` blocks only `achieved`, so a left member can re-join an abandoned project).

## Phase 1 is accepted

`01-discovery.md` is accepted as the basis for Phase 2. Live migration state was not checked; Phase 2 must not assume it.

## Answers to the open questions (directive §8)

1. **Decline visibility:** counts only. Owners and organizers see "12 of 20 filled" and "3 stepped back this week" style totals. Nobody sees who declined or withdrew. A member sees only their own state.
2. **Organizer scope:** organizers can create, edit and cancel any ask in their mission. Only the owner names or removes organizers and can delete or archive the mission. Cancelling an ask notifies only people who had taken it on. **MJ 2026-12-17 (mockup comment): organizers may edit each other's asks as long as there is an audit record.** Every create, edit and cancel of an ask writes an append-only audit row: who, when, which fields changed, old and new values. Owners and organizers can see the history of an ask; members see only the current ask. The row is written in the same transaction as the change and never edited or deleted (removed only with the project).
3. **Member suggestions:** yes (**confirmed by MJ 2026-12-17, mockup comment: "members can suggest tasks"**). A member can suggest an ask; it lands in an organizer review queue (reuse the existing proposal queue, `project_assistant` proposals, rather than a new table if it fits). A suggestion never reaches anyone else's Horizons or Sky until an organizer turns it into an ask and a person takes it on.
4. **Minimum group size for totals:** 5. Any total that counts people (participants, completions, "N people volunteered") is shown as "fewer than 5" below that size. Asks/steps counts are not people counts and are always shown.
5. **Discovery / joining:** this round keeps invite-only through existing connections (current behaviour). A join link for large missions is a LATER slice and is planned in Phase 2 but not built first. When it comes: link-joiners need no Connection with the owner, see totals only, and are never listed by name to others. **MJ 2026-12-17 (mockup comment): like cloud storage sharing, each mission has its own access setting — some are invite only, others link only.** The owner picks per mission: *Invite only* (default; people join through an invitation from a connection) or *Anyone with the link* (revocable, expiring link; no invitation list). The setting is shown on the mission's sharing screen and can be changed by the owner; switching to invite only revokes the link at once. Link mode ships in the links slice (12); until then every mission is invite only.
6. **Completion of multi-person asks:** each participant marks their own part done. The ask becomes done when every current participant is done and the minimum (if any) is met, or when an organizer closes it. A participant's "done" is never shown by name in a big mission (only counts, rule 14). **MJ 2026-12-17 (mockup comment) — revises the auto-close: everyone marks their own work done, and an organizer or the owner closes the ask out with verification.** When every current participant is done (and any minimum is met), the ask does not close by itself: it moves to *ready to close*, reusing today's second-look flow (`in_review` → confirm, `project_services` confirm/question paths). An organizer or the owner checks the work (each person's done note/link) and confirms, or sends a question back. They may also close early with the same check. The close is recorded in the ask's audit history.
7. **Existing behaviour marked "Conflicts":** the directive wins on product behaviour. Change it in small slices, keeping small friend projects working the whole way:
   - Roles: today's owner/co-owners stay `owner`; add `organizer`. Existing projects get no organizers until the owner names some; owners can do everything organizers can.
   - Asks: today's steps ARE asks. Add mode (directed/open), min/max and counters to the existing step + assignment tables rather than new parallel tables.
   - The private Task mirror (req. 7): stop creating new mirrors once the app reads a filtered "asks I've taken on" list; keep reading old links until then; never delete a user's existing private tasks automatically.
   - 12-person cap and per-member USER.md refresh: replace with read-time assembly before raising the cap. The cap stays until the fan-out is gone.
   - Pushes: only to people an event directly involves. Milestone and named-withdrawal broadcasts stop.
   - Nudges: only the recipient's own assistant, at most one per accepted ask before due, "Not now" silences, per-mission off switch. The platform's own due-tomorrow/overdue project pushes stop for v2 projects.

## Security findings to fix first (slice 0)

These are live today, independent of Missions, and go first as their own small PRs with red-then-green tests:
- Re-entry after delete: `join_mission` must refuse abandoned projects (`apps/friends/services.py:2058-2076`).
- Residual reads after leaving: pending-action / proposal lists and prep stop/choose must require active membership (`01-discovery.md` Risks 2).
- Private task link integrity: project context must check the Task's tenant equals the member's tenant (`01-discovery.md` Risks 3).
- Partial allowlists: mission/plan outputs get a final explicit public allowlist with a guard test pinning the key set (portfolio code standard 1).

## UI reference

The approved-direction mockup is https://claude.ai/artifact/YTHzwpCgMZZDyk1eTVxukg (8 screens: Mission home with Needs you, big mission member and organizer views, new ask sheet, ask page with private prep, small friends mission, per-mission sharing, how taken-on asks reach Horizons and Sky).

## Phase 2 accepted (2026-12-16, orchestrator)

`02-proposal.md` is accepted as written, including its §9 defaults (large = above 12 active+invited and stays large; no silent owner promotion; private Task edits stay private; 7-day links; workout completion is the only first sharing kind). Phase 3 starts with slice 0a–0d, one small PR each, red-then-green tests, nothing merged or deployed without MJ. Slice 3 is the first thing MJ can use on his phone.
