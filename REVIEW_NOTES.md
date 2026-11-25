# notify_cron — implementation review notes

Branch: `feat/notify-cron` in `/home/ubuntu/repos/hermex-push` (base: 2b5ecbf = upstream main, 0.7.3).
**Nothing pushed, no issue/PR/comment created.** Local commits only.
Plan contract: `NOTIFY_CRON_PLAN.md` (v2, post three-reviewer plan review).

## What was built

`notify_cron: off | errors | all` (default `errors` = exactly 0.7.3 behavior), a per-profile
plugin setting under `plugins.entries.hermex-push.settings.notify_cron`:

- **plugin.yaml** — `config_schema` with choices/default/label/description → Desktop
  Settings→Plugins picker + `hermes plugins config`. `requires_env` untouched.
- **hermex_push/sources.py** — `should_notify(..., notify_automation="errors")` +
  `automation_allows(mode, kind)`. Legacy prefixes, native-notify exclusion, fail-closed
  ordering all unchanged. `KINDS_ALLOWED_ON_AUTOMATION` removed (no references left).
- **hermex_push/hooks.py** —
  - `notify_cron_from_config()`: reads via `load_config_readonly` + `_plugin_settings_entry`
    (the `ctx.get_config` path), legacy `config` subtree fallback, None when unset,
    strip/lower normalization, invalid → `errors` + one warning per distinct raw value.
    No env var, no `.env` reads (the plan-review blocker class is gone by construction).
  - Per-turn pinning at `pre_llm_call` (scoped hook thread, outside the lock);
    `_notify`/`_emit_progress` consume the pin; the unscoped flush timer never reads config.
    Missing pin → `("errors", False)` = today's behavior, no resolution.
  - Migration-guarded subagent inheritance: `subagent_start` maps child→parent automation
    platform only when the knob is explicitly set; nested chains work; unset = 0.7.3 behavior.
- **README.md** — "Cron and kanban notifications" section: semantics table, off-is-stricter
  warning, [SILENT] reply-only suppression, progress traffic under `all`, subagent guard,
  legacy note, kanban worker-process note, coverage boundary.
- **Version 0.8.0** in all four files `test_plugin.py` checks. Re-check the number at PR time.

Diff: 10 files, +527/−21 (≈60 source lines, ≈160 test lines, docs, version).

## Verification (all run locally)

| Check | Result |
|---|---|
| Clean venv suite (feature branch) | **270 passed, 18 skipped** |
| Clean venv suite (clean main baseline) | 119 passed, 8 skipped |
| Hermes-env suite (feature branch) | **284 passed, 4 failed + 1 teardown error** |
| Hermes-env suite (clean main, same env) | 123 passed, **identical** 4 failures + 1 error |
| Red-green: new tests on clean 0.7.3 | **150 failed / 120 passed** — 40 behavior-red discriminators; the 120 green = 119 original + 1 intentional regression guard |

The 4 hermes-env failures + teardown error are pre-existing (host `.env`/key leakage into
tmp-home fixtures, documented in PR #37); zero new failures in either environment.
Clean-main worktree for comparison: `~/.hermes/cache/scratch/hermex-main-check`.
Test venv: `~/.hermes/cache/scratch/hermex-review-venv`.

Two test bugs found and fixed during local runs (both mine, not code bugs):
fail-closed expectation for non-empty unknown platforms (0.7.3 pushes those by design),
and a scopes-test helper called with the wrong object type.

## Model-reviewer passes

- Round 1: kimi-k3.1 (commandcode provider) — correctness/security vs plan + host conventions;
  glm-5.4 (zai provider) — code quality/upstream fit/tests. Results and applied fixes below.

_(pending — filled in as rounds complete)_

## Deviations from the plan (deliberate)

- Missing-pin fallback is `("errors", False)` rather than fail-closed: fail-closed would drop
  `turn_error` banners for evicted sessions and break zero-change-on-upgrade. No config
  resolution happens on the fallback path, so the blocker class stays closed.
- No env override shipped (plan D1 left it optional); config.yaml + picker + CLI editor cover
  headless. Can follow later with guarded resolution if the maintainer wants relay-URL parity.

## For the morning review

- `git log` / `git diff 2b5ecbf` on the branch; plan in `NOTIFY_CRON_PLAN.md`.
- Open decisions still parked for the maintainer: key name (`notify_cron` vs
  `notify_automation`), subagent inheritance vs document-only, issue-first vs PR-direct.
- Before any PR: drop `NOTIFY_CRON_PLAN.md` and this file from the commit (local review
  artifacts, not upstream content), re-check 0.8.0 isn't taken, name #34/#35 boundaries.
