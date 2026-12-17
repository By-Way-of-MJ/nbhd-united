# Missions: continuity

Design docs: `docs/missions/` (00 directive, 01 discovery, 01b decisions, 02 proposal, 03 + 03b PM model).
PM doc: https://claude.ai/artifact/QcL3SAeA56pFyrKkBEWFNc · mockup v2.4: https://claude.ai/artifact/YTHzwpCgMZZDyk1eTVxukg
Before/after proof page: https://claude.ai/artifact/4R8aM48Sj289sfKuSQg3oR (shots in `~/Projects/Marketing/proof/2026-12-17/nbhd-united-1898-*`)

## State, 2026-12-17 ~17:40 JST (handoff, MJ away)

- **MERGED:** PR #1898 = 0a + 0b + 0c + 0d + 1a + 1b combined. MJ typed "merge" and said yes to migration 0024. Merge commit `d6fb665a` is on main.
  - #1887–#1891 show as merged (their commits are in main). #1892 was closed with a note.
- **NOT DEPLOYED.** The push-to-main CI run 50001777413 failed `backend-test` on one test, so deploy-backend was skipped.
  - Prod is still on `66e1cdc6` (revision nbhd-django-westus2--0001603).
  - Migration 0024 has NOT run in prod.
- **The failing test:** `apps/router/test_panels.py::PanelPersistenceTests::test_cron_fences_strip_before_markers_and_transport_on_every_channel`, on the telegram, enabled=True, block() subtest. It got `[]` panels but expected PANELS.
  - It's unrelated to Missions. It passed on the PR run of the same tree, and it passes alone locally (3/3).
  - It has never failed before in recent CI history.
  - Suspected root cause (NOT yet reproduced): the test picks "the row just written" with `ProactiveOutbound.objects.filter(tenant=...).latest("created_at")`.
  - `created_at` is `auto_now_add`, so it uses the wall clock. If the clock in the CI Docker VM steps backwards between two posts, `latest()` returns the previous subtest's row, whose panels are `[]`.
  - Fix idea: pick the new row by id (ids before vs after the post), not by clock order. That's a test-only change and needs reviewer sign-off.
  - Local repeat runs on new main (`../shots-main` @ d6fb665a): the test alone failed 0 of 25 times, and the whole `apps.router` suite (2248 tests) passed. So it is NOT reproduced locally; it only showed up in CI's full parallel run.
  - Rule: no fix without repro. Show the mechanism first, e.g. a decreasing `timezone.now` makes it fail.
- **Waiting on MJ:** either (a) approve the flaky-test fix PR, then merging it deploys, or (b) re-run the failed job once to deploy now and fix the test after. Opus recommends (a). Global rule: a flaky test is fixed at the root, not re-run.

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
