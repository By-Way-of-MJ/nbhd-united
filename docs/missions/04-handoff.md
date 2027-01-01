# Missions: continuity

Design docs: `docs/missions/` (00 directive, 01 discovery, 01b decisions, 02 proposal, 03 + 03b PM model).
PM doc: https://claude.ai/artifact/QcL3SAeA56pFyrKkBEWFNc · mockup v2.4: https://claude.ai/artifact/YTHzwpCgMZZDyk1eTVxukg
Before/after proof page: https://claude.ai/artifact/4R8aM48Sj289sfKuSQg3oR (shots in `~/Projects/Marketing/proof/2026-12-17/nbhd-united-1898-*`)

## State, 2026-12-17 evening: LIVE

- #1898 (0a–0d + 1a + 1b) is LIVE. Deployed with the merge of #1901 (commit 11443705), on MJ's "1. merge".
  - Azure revision: nbhd-django-westus2--0001604. Healthy, 100% traffic. projects-5b verified it.
- Migration friends.0024 applied. The log line reads "Applying friends.0024_retire_closed_step_preps... OK". No data was read.
- #1901 fixed the flaky test at its root. `test_panels` used to pick "the row just written" by `latest("created_at")`. When the clock steps backwards in the CI VM, that picks an older row.
  - It now picks the row by id, and `.get()` asserts exactly one row was written.
  - Proof: under a backwards clock, 10 failures before the fix and 0 after.
- Proof shots are in `Marketing/proof/2026-12-17/`:
  - `nbhd-united-1898-*-ios-*`: local before/after on fake accounts;
  - `nbhd-united-1898-after-web-1/2`: prod public pages.
- Ticket #1902 (low): prod serves DRF's browsable HTML API. Fix: JSON renderer only in prod.
- Laptop cleanup is done: worktrees 0a–0d, 1a, 1b, flaky-panels and shots-main; the nbhd_shots DB; the integ clone.

## After deploy (needs MJ's OK for any prod check)

- Migration 0024 runs as `ADMIN_DATABASE_URL`, which is set in prod. `shared_goal_steps` is FORCE RLS, with policies for `app_user` only.
  - If the admin role lacks BYPASSRLS, the cleanup matches 0 rows. That's harmless: old preps stay.
  - Check with `python manage.py check_friends_rls`. It only inspects the setup and reads no tenant data.
- Screenshot proof on staging or prod public pages, per the live-proof rule.

## Open for slice 1c

- Members-list filter (people lists only show who you can see).
- Rejoin without a fresh invite is still possible:
  - on a friendship-tied project;
  - for the creator of a friendship-less project.
  - Code: `access._invitation`.
- `authorize_mission` 404s for a tenant with no `user_id` before cron_delivery's stop-retry branch, so that tenant would get retries.

## Cleanup still to do

- Laptop:
  - test server on :18090 (integration code);
  - local DB `nbhd_shots`;
  - worktree `../shots-main` (detached on main);
  - scratch clone `scratchpad/missions/integ`;
  - worktrees missions-0a/0b/0c/0d/1a/1b (all merged).
- Basecamp: DONE 12-17. Sim 1CBC91BD deleted, nbhd-ios-mshots and ~/.mshots removed, tunnel closed.
- `~/sim-moments` on basecamp: delete by 2027-01-16, after projects-5b unlocks it.
