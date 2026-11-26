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

Diff vs 2b5ecbf: 13 files, +1385/−37 (≈180 source lines, ≈700 test lines, docs, version,
plus the two local review artifacts — drop both before any PR).

## Verification (all run locally, post round-1 fixes)

| Check | Result |
|---|---|
| Clean venv suite (feature branch, rebuilt venv) | **306 passed, 30 skipped** |
| Clean venv suite (clean main baseline) | 119 passed, 8 skipped |
| Hermes-env suite (feature branch) | **332 passed, 4 failed + 1 teardown error, 0 skipped** |
| Hermes-env suite (clean main, same env) | 123 passed, **identical** 4 failures + 1 error |
| Red-green: new tests on clean 0.7.3 | **186 failed / 120 passed / 30 skipped** = 180 signature-red TypeErrors + **4 behavior-red AssertionErrors** (kwarg-free config-driven discriminators) + **1 behavior-red KeyError** (clean-venv manifest schema test) + 1 signature-derived AssertionError (scopes test, labeled); 120 green = 119 original + 1 labeled regression guard |

Hermes-env interpreter note (glm caught this): the PM environment named in earlier briefs
(3523bd86…) was pruned mid-panel; the active env per the install's facts.json is
`ccb991a93e7c48e8af98386c7ed7998b`. All final hermes-env numbers use it.

The 4 hermes-env failures + teardown error are pre-existing (host `.env`/key leakage into
tmp-home fixtures, documented in PR #37); zero new failures in either environment.
Clean-main worktree for comparison: `~/.hermes/cache/scratch/hermex-main-check`.
Test venv: `~/.hermes/cache/scratch/hermex-review-venv`.

Bugs found and fixed during local runs: fail-closed expectation for non-empty unknown
platforms (0.7.3 pushes those by design), a scopes-test helper called with the wrong object
type, and the round-1 reviewer findings below.

## Model-reviewer passes

**Round 1** (2026-11-25, default model — the delegate dispatch dropped the intended model
pins; findings still valid and applied):
- Correctness reviewer: approve-with-changes. Major: reader crashed on unhashable stored
  values outside its try/except; red-green claim inflated (149/150 base failures were
  signature-red). Minors: eviction fail-open under explicit off, YAML 1.1 unquoted-off
  trap, null-settings divergence from ctx.get_config, test-matrix holes.
- Quality reviewer: approve-with-changes. Same reader crash and eviction findings;
  red/green labels absent; invalid-value-counts-as-explicit nit; missing explicit-all
  subagent cell; warned-set test isolation.

**All round-1 findings fixed:**
1. Reader: whole body guarded, str-keyed warning dedup, None on any failure; non-scalar
   values normalize to errors without raising; docstring documents invalid=explicit.
2. Eviction: ONE co-located `_sessions` record (platform/mode/explicit/inherited/subagent/
   pinned) so gate state evicts together; `on_session_end` re-resolves the mode on the
   scoped hook thread when unpinned — explicit off survives >4096-session eviction, unset
   keeps 0.7.3 behavior. (Co-eviction alone was insufficient: on_session_end re-remembers
   the platform, resurrecting a blank record — the pinned flag + scoped re-resolution
   closes that.)
3. Null-settings presence semantics mirror ctx.get_config exactly.
4. README: quoted `notify_cron: "off"` example + YAML 1.1 boolean note; bounded-inheritance
   caveat (parent session must still be tracked, like reply capture).
5. Tests: red/green legend; kwarg-free BEHAVIOR-RED discriminators via fake hermes_cli
   modules (config trio + eviction); thread-audit test (resolver only on the hook thread,
   never flush/drain); multiplex contextvar test (hermes_scope.push_state on a worker
   thread); reader robustness (non-scalar, loader-raises, null-settings); explicit-all
   subagent cell; non-empty-unknown-platform positive cell; warned-set isolation.

**Round 2** (pinned models, spawned as independent `hermes chat` processes after the
delegate serializer repeatedly dropped the model/provider fields):
- `moonshotai/Kimi-K3.1-Pro` via commandcode — correctness/security, verify fixes + hunt
  regressions. (Bare `kimi-k3.1`/`kimi-k3` 400 on this endpoint; the live /models list gave
  the prefixed, case-sensitive ID.)
- `glm-5.4` via zai — quality/upstream-fit/tests (ID confirmed against the live /models list).
Reports: `~/.hermes/cache/scratch/review-round2-kimi.md` / `review-round2-glm.md`.

**Round 2 — Kimi-K3.1-Pro (commandcode): approve-with-changes → ALL FIXED.**
Verified the round-1 fixes with live probes (reader robustness, eviction under off AND unset,
thread audit, real contextvar binding, default event-shape equivalence vs clean 0.7.3), then
found five issues round 1 missed:
1. MAJOR: the manifest's own unquoted `choices: [off, ...]` parses as YAML 1.1 → `False`;
   the Desktop/CLI picker could not save strict-off at all. Fixed: quoted choices; regression
   test parses plugin.yaml with the host's YAML 1.1 loader, renders the real settings field,
   and saves `off` through the real writer into an isolated home (passes in the hermes env).
2. MAJOR: `ConfigBackendUnavailable` is a `SystemExit` subclass — escaped every
   `except Exception` in reader/hook/wrapper, able to break a turn. Fixed: reader contains
   SystemExit and fails closed to `off` (not the default — the unavailable config might say
   off); direct-hook and no-own-copy-wrapper regression tests with the real exception class.
3. MINOR: seal-time race — a concurrent `pre_llm_call` could re-pin the shared record while
   the ending turn's resolver ran, and the seal used the newer mode. Fixed: the ending turn
   gates on its own resolved snapshot (`_mode_override`), never overwrites the newer pin;
   deterministic two-thread regression test.
4. MINOR: parent-evicted orphan child still pushed under explicit off. Fixed: orphan path
   re-resolves on the scoped hook thread and fails closed under explicit off; unset keeps
   0.7.3 behavior (both tested). README caveat updated.
5. MINOR: red/green accounting — the fifth base AssertionError was signature-derived (scopes
   wrapper swallowing the constructor TypeError), not a fifth behavioral discriminator.
   Corrected above; test labeled.

**Round 2 — glm-5.4 (zai): needs-rework on e1e5d6e → ALL ADDRESSED.**
Its sole blocker was the same YAML 1.1 `off` trap Kimi found (fixed in 4a09023 before this
report landed). Remaining findings, all fixed:
- MAJOR (process): the scratch review venv had lost packages (both reviewers hit it).
  Rebuilt deterministically (uv venv 3.14 + pytest cryptography fastapi httpx pyyaml); all
  numbers above re-verified with the rebuilt venv.
- MINOR: reader depended on the private `_plugin_settings_entry` — an upstream rename would
  silently revert explicit off to failure banners. Now walks `plugins.entries.<id>` directly
  from `load_config_readonly()` (the docs' plugin-author path); no private import remains.
- MINOR: README inheritance caveat named the wrong record. Corrected (parent tracked at
  spawn AND child record surviving its turn); added lazy lineage re-derivation in
  `_gate_platform` (a parent evicted at spawn but tracked again later still gates the child)
  with a regression test, plus a test pinning the documented whole-record-eviction boundary.
- MINOR: red/green legends now in all three test files; the default-mode guard tagged.
- NITs: `_mode_for` returns the mode string only (callers discarded the flag), docstring
  corrected; flood tests import MAX_TRACKED_SESSIONS instead of hardcoding 4096; thread-audit
  test strengthened with a never-pinned session flushed on the simulated timer thread;
  `default: "errors"` quoted for consistency; plan example quoted. The process-wide warned-set
  nit is accepted as-is (consistent with the module's other warnings).
- glm did not reproduce the teardown error (environment-dependent; it appears in our runs and
  Kimi's, and is identical on clean main).

**Final state: both round-2 reviewers' findings fully addressed; suites green (modulo the
four pre-existing host-leak failures identical to clean main).**

**Round 3 — muse-wonder / gemini-4-carbon attempted 2026-11-25, plan-gated (403
MODEL_NOT_IN_PLAN: Max+ / Pro+ respectively); skipped per Caleb. Re-run with gpt-5.6-sol
(commandcode) at Caleb's selection.**

**Round 3 — gpt-5.6-sol: needs-rework → FIXED.** Re-verified both suites and all prior-round
fixes, then found one major everyone missed:
1. MAJOR: a stale `pre_llm_call` worker can overwrite a newer turn's pin. The host runs the
   hook in an abandonable timeout worker (plugins_dispatch.py); a slow resolver finishing
   after a newer turn pinned its mode replaced that pin — sol's probe made a reply escape an
   explicit off. Fixed: per-session generation token claimed under the lock BEFORE resolving;
   the commit drops out if the generation moved on. Deterministic two-direction regression
   test (stale=all/fresh=off and stale=off/fresh=all). Sol's own probe re-run against the fix:
   `events: []`, `stored mode: off` (was `[progress done, reply]` / `all`).
2. MINOR: NOTIFY_CRON_PLAN.md / REVIEW_NOTES.md sit in the diff. Disposition: deliberate —
   Caleb asked for everything staged locally for his review; both are documented drop-before-PR
   artifacts (see below). No code change.

**Final state: three review rounds (five model passes) fully addressed; suites green modulo
the four pre-existing host-leak failures identical to clean main.**

**Round 4 — gpt-5.6-sol re-review: needs-rework → FIXED.** Confirmed the round-3 probe passes
and the ordinary two-worker race is closed, then found an ABA hole in the generation guard:
the counter lived in the evictable session record, so eviction reset it and a stale worker
could reclaim the same generation (deterministic probe escaped a reply under explicit off).
Fixed: instance-wide monotonic counter under the lock, unique token stored in the record;
the stale-worker test now covers the eviction scenario in both mode directions (4 cases).
Sol's ABA probe re-run: unique token 4098, `events: []`, pin intact. No other new material
issue; first-sight logging, seal re-resolution, eviction cases, thread expectations all pass.

**Round 4 — grok-4.7 (xai-oauth): needs-rework → ALL FIXED.** Reviewed tip f1f363a (the ABA
fix landed mid-pass; grok verified it holds). Found two majors in the abandon window plus a
minor:
1. MAJOR: the generation guard only dropped stale workers when a NEWER claim existed — but
   the host suppresses a timed-out pre_llm_call for 60s, so post_llm_call/on_session_end can
   move the turn on with no new claim. A same-token stale commit then popped the captured
   reply (interactive reply banners lost — a zero-change regression), resurrected Live
   Activity after the seal, or overwrote the seal's pin. Fixed: per-record epoch bumped by
   post_llm_call and on_session_end under the lock; the commit drops on gen OR epoch mismatch;
   platform stored and reply popped at CLAIM time (0.7.3 timing). Deterministic regression
   tests for the reply-steal and the resurrection; grok's probes re-run: reply preserved, no
   late running, seal pin intact.
2. MAJOR: an uncommitted parent record (claim inserted, pin not yet committed — the
   production order for an abandoned pre_llm_call) was present-but-not-explicit, so neither
   inheritance nor the orphan fail-closed ran and the child pushed under explicit off.
   Fixed: platform stored at claim; subagent_start re-resolves on its caller thread
   (unbounded) for a present-but-unresolved automation parent; non-None inherits, None keeps
   0.7.3. Blocked-resolver regression tests in both off and unset directions; grok's probe
   re-run: child silent under off.
3. MINOR: hand-edited unquoted `notify_cron: off` parses as YAML 1.1 False and normalized to
   errors — the failure banners the user tried to stop. Fixed: reader maps False → off (the
   host coerces this spelling elsewhere: approval_context, cli_init_mixin); True stays
   invalid. This overrides round-2 kimi's "documentation only" recommendation — grok's
   host-precedent argument wins; README reworded. Boolean regression tests.

**Final state: four review rounds (seven model passes) fully addressed; suites green modulo
the four pre-existing host-leak failures identical to clean main.**

## Round 5 — full reproduction panel (Caleb: every reviewer must reproduce findings)

Panel: Kimi-K3.1-Pro, glm-5.4, gpt-5.6-sol, grok-4.7, qwen4-max-preview (orchestrator's own
pass); muse-wonder-1.0 and gemini-4-carbon retried and still plan-gated (403 MODEL_NOT_IN_PLAN,
Max+/Pro+). Mandate: re-run all surviving probes + suites with actual output recorded; every
new finding requires a deterministic probe written and run by the reviewer.

**qwen4-max-preview: approve.** All probes/suites reproduce; fresh line-level read found no
new reproducible issue (one observation under the documented eviction boundary).
Report: scratch/review-round5-qwen.md.

**gpt-5.6-sol: approve, zero new findings.** Full reproduction table; fresh probe verified
default parity, ciphertext privacy, interrupted/failed lifecycles, close()-vs-resolver race.
Report: scratch/review-round5-sol.md.

**Kimi-K3.1-Pro: needs-rework → ALL FIXED.** Three reproduced findings (2 major, 1 minor):
1. MAJOR: a new claim kept the PREVIOUS turn's pin (pinned/mode/explicit not cleared), so an
   abandoned resolve under a changed config leaked off replies+progress (seal skipped
   re-resolution because needs_pin was false). Fixed: claim invalidates the pin to the
   neutral unresolved state; seal re-resolves current config. Two-direction regression.
2. MAJOR: moving turn_started behind the config resolve dropped default interactive
   progress when pre was abandoned (base [running,done,reply] vs head [reply] — zero-change
   regression). Fixed: progress state + interactive running at CLAIM time (0.7.3 timing);
   automation running deferred to the commit which knows the mode. Differential regression
   for completed/failed/interrupted desktop turns.
3. MINOR: the seal snapshotted its mode but not its orphan-lineage verdict; a newer claim
   committing all during the seal's resolve flipped an explicit-off orphan back to subagent.
   Fixed: _seal_gate computes the ending turn's own gate decision under the lock from its own
   resolved mode; _notify/_emit_progress accept _gate_override. Control+race regression.
All three kimi probes re-run against the fixes: pass. Probe paths:
scratch/review-round5-kimi-{stale-existing-pin,default-progress-regression,seal-lineage-race}.py.

**grok-4.7 (xai-oauth): needs-rework on bb1fe03 → ALL ADDRESSED.** Reviewed the committed
archive (correctly excluded the orchestrator's in-progress kimi fixes). Independently
reproduced kimi's two majors (abandoned-claim stale pin; lost interactive running) — both
already fixed in 0c94b0a, grok's proposed fix shape matches. NEW finding plus hardening:
1. MINOR (new): the lazy fail-closed branch over-suppressed a DESKTOP parent's child after
   the parent was evicted — off governs automation, not interactive subtrees. Fixed:
   `lineage_seen` flag set at spawn when the parent was observed; the unknown-lineage
   fail-closed branch (both _gate_platform and _seal_gate) runs only when lineage was never
   observed. Regression: desktop child keeps pushing after parent eviction under off.
2. Hardening (grok observation, not counted as a finding): an already-pinned seal now
   snapshots mode AND gate under the first lock, closing the gap between the epoch bump and
   the progress IO against a concurrent newer claim. Deterministic stalled-IO regression.
grok's hunt probe retargeted at the live code: abandoned re-pin suppressed under off,
failed-turn twin suppressed, desktop running restored, orphan seal replies 0.

**glm-5.4 (zai): approve-with-changes on bb1fe03 → ALL ADDRESSED.** Most rigorous pass:
15-scenario differential probe vs 0.7.3 with decrypted previews (0 differing at default),
all prior probes reproduced, archive-based review after detecting the moving tree. F2-F4
independently reproduced kimi's findings (already fixed; glm verified the in-flight patch
covers them). NEW:
1. F1 (Low, new): when the host SKIPS pre_llm_call entirely (60s suppression after a
   timeout, or 3 abandoned workers), no claim invalidates the old pin, so a previous turn's
   pin governs the seal — config all→off leaks turn 2's reply, thread-free. Fixed: pins are
   stamped with a per-record turn counter (`pin_turn`); the seal increments `turn` and
   re-resolves whenever `pin_turn != turn` — covers abandoned claims AND skipped claims.
   Thread-free regression in both directions plus a failed cell.
2. Two unverified predictions about the claim-time emit, both confirmed and hardened:
   (a) claim_emitted now gates on the EFFECTIVE platform (a cron child under all keeps its
   running via the commit); (b) an orphan whose lineage was never observed defers its claim
   emit to the commit, so a config flip cannot leak a transient running under off.
   Regressions for both.
glm's probe3 retargeted at the live code: skipped-claim turn silenced, seal re-resolved
(phases ['t1','seal']); probe1 differential: 15 scenarios, 0 differing from 0.7.3.
Also caught the pruned hermes-env interpreter (see note above).

**ROUND 5 COMPLETE. Panel: qwen approve, sol approve, kimi 3 findings fixed, grok 1 new +
hardening fixed, glm 1 new + 2 predictions fixed. Five model passes, every finding
reproduced by its reporter and re-verified after the fix. Suites green modulo the four
pre-existing host-leak failures identical to clean main; default behavior byte-equivalent
to 0.7.3 across glm's 15-scenario differential.**

## Deviations from the plan (deliberate)

- Missing-record fallback is `("errors", False)` without resolution (zero-change for a
  session whose `pre_llm_call` never fired); an *unpinned* record at seal time re-resolves
  on the scoped `on_session_end` thread, so explicit `off` survives eviction. Plan D5's
  "fail closed" wording would have dropped `turn_error` for evicted sessions and broken
  zero-change-on-upgrade; the re-resolution keeps both properties.
- Residual bounded-memory boundary (documented in README): subagent inheritance needs the
  parent record alive; >4096 concurrent sessions between parent turn start and delegation
  can drop it, same order as 0.7.3's existing reply-capture eviction boundary.
- No env override shipped (plan D1 left it optional); config.yaml + picker + CLI editor cover
  headless. Can follow later with guarded resolution if the maintainer wants relay-URL parity.

## For the morning review

- `git log` / `git diff 2b5ecbf` on the branch; plan in `NOTIFY_CRON_PLAN.md`.
- Open decisions still parked for the maintainer: key name (`notify_cron` vs
  `notify_automation`), subagent inheritance vs document-only, issue-first vs PR-direct.
- Before any PR: drop `NOTIFY_CRON_PLAN.md` and this file from the commit (local review
  artifacts, not upstream content), re-check 0.8.0 isn't taken, name #34/#35 boundaries.
