# Feature plan v2: `notify_cron: off | errors | all`

Follow-up to hermex-push #37 (merged 2026-11-24 as 0.7.3, commit 2b5ecbf).
Implements the opt-in RadCod3 asked for in #31: he runs Telegram + hermex and wants
to drop Telegram for cron notifications.

**Revision 2 (2026-11-25):** rewritten after three independent reviews (upstream
maintainer fit, adversarial correctness, test strategy), all approve-with-changes.
One blocker and five majors found and resolved below; review provenance in §8.
Baseline suite on clean 0.7.3: **119 passed, 8 skipped** (scratch venv
`hermex-review-venv`; skips need hermes-agent importable).

## 1. Semantics

One setting governs the automation platforms (`cron`, `kanban`) on Hermes 0.22+
(session ids `local-<hash>`, platform names the automation).

| Mode | reply | turn_error | progress (Live Activity) | clarify / approval¹ |
|---|---|---|---|---|
| `off` | – | – | – | – |
| `errors` (default) | – | ✓ | – | – |
| `all` | ✓² | ✓ | ✓³ | ✓¹ |

¹ Included for completeness; automation runs unattended and cron strips the
  clarify toolset, so these paths essentially never fire (kanban approvals
  likewise). Not a promise of interactive-style automation prompts.
² `[SILENT]` replies stay suppressed in every mode: #40's silence filter runs in
  `on_session_end` upstream of the gate. `all` means every non-silent automation
  REPLY, not literally every turn.
³ Progress is not silence-gated: under `all`, even a silent turn emits its
  running→done Live Activity updates. The coalescer and the relay's `no_activity`
  backoff bound routine updates, but status changes bypass the hold; a
  high-frequency cron host emits ≥2 progress events per fire whether or not a
  phone watches. This is the traffic `all` actually produces.

**Default `errors` is exactly today's 0.7.3 behavior — zero change on upgrade.**
This claim is now true in full because v2 keeps two things v1 would have changed:

- **Legacy `cron_`/`kanban_` id prefixes stay unconditionally skipped**, in every
  mode (preserves #37's shipped, tested invariant, test_sources.py:32-34). The
  knob governs the AUTOMATION_PLATFORMS branch only. Pre-0.22 hosts need an
  upgrade for the knob to act; document that. If the maintainer wants legacy
  coverage later, apply the knob to legacy only when explicitly set — the host's
  migration-guard pattern (plugins/AGENTS.md: "when a plugin changes a default,
  add a migration guard keyed on an 'existing config' signal").
- **Delegated children inherit the gate only when the setting is explicitly
  configured** (see §2, decision D4). Unset → today's behavior, including
  subagent replies from cron jobs.

`off` is STRICTER than 0.7.3's documented "off, with failure passthrough" wording:
a user who reads #37 and sets `off` loses failure banners. Say so plainly in the
README and the PR. `errors` is the name for what #37 shipped.

### Coverage boundary (document, don't overpromise)

Banners cover in-turn events only. `no_agent` script jobs write no session;
preflight/credential blocks return before agent construction; interrupted turns
seal nothing. Those failures stay with cron's own delivery (`failure_deliver`).
`deliver` does not affect hermex-push banners at all — the only per-job banner
control today is the `[SILENT]` marker. Per-job targeting arrives with V1.1
`deliver: hermex` (hermex#566), which stays out of scope here.

Kanban note: dispatcher-worker hooks fire in the WORKER process, so the plugin
must be installed in the assignee profile; scopes.py sharing does not cross
process boundaries. Pre-existing coverage gap, unchanged by this feature.

## 2. Design decisions (settled by review)

**D1 — Config surface: plugin settings API, not an env var.** (review A1, B1)
Declare in plugin.yaml:

```yaml
config_schema:
  notify_cron:
    type: str
    choices: ["off", "errors", "all"]
    default: "errors"
    label: "Cron & kanban notifications"
    description: >
      Push banners for automation turns (cron and kanban). off: nothing.
      errors: failed turns only (default). all: every non-silent reply,
      failures, and Live Activity progress.
```

Stored under `plugins.entries.hermex-push.settings.notify_cron` in the profile's
config.yaml; rendered as a picker in Desktop Settings→Plugins and
`hermes plugins config`. `config_schema` (2026-08-12) and `ctx.get_config`
(2026-08-08) both predate the plugin's `requires_hermes: >=0.21.2` floor, so every
host that can run hermex-push has this surface. Read via `ctx.get_config` for the
register()-created instance; a `load_config_readonly()`-based reader with the same
entry lookup for scopes.py-created instances (profile-scope-aware under bound
hook scopes, file-signature-cached by the host — no plugin-side TTL needed).

No env override in v1. The v1 env-resolver design carried a BLOCKER: mirroring
`relay_url_from_env`'s `except → os.environ` branch leaks the launch profile's
value onto unscoped threads (the flush timer is a raw `threading.Timer`;
contextvars do not propagate), and a shared 5s cache spreads the wrong mode to
other profiles' banners under multiplex — a privacy leak for a profile that chose
`off`. The config.yaml surface removes the whole class: no `.env` reads, no
environ borrow, no `_root_dotenv_value` extension. Headless users edit
config.yaml or use `hermes plugins config`. An env override can follow later if
the maintainer wants relay-URL parity, with guarded resolution (catch
`UnscopedSecretError`, never borrow environ).

**D2 — Default `errors`, three distinct modes.** (A3) Option A confirmed as most
defensible: hanpulse's "defaulting to off" meant the documented intent INCLUDING
failure passthrough — i.e. today's `errors`. A strict-off default would regress
the failure banners #37 shipped. State the mapping plainly in the issue/PR.

**D3 — Legacy prefixes unchanged.** (A2, B3, C1, C2) See §1. v1's "legacy follows
the knob" contradicted its own zero-change claim, flipped test_sources.py:34,
and (implemented literally) dropped the native-notify exclusion and fail-closed
guard for legacy ids on chat platforms. All three problems disappear by leaving
the branch alone.

**D4 — Subagent inheritance, migration-guarded.** (B2) delegate_task children of
cron/kanban jobs carry `platform='subagent'` (delegate_tool.py:319-322) and pass
today's gate in every kind — so v1's `off` was not strict silence for delegating
jobs. The `subagent_start` payload carries `parent_session_id`
(delegate_tool.py:399, verified), so the plugin can map child → parent's
automation platform and gate the child as automation. Because gating children at
the UNSET default would change today's behavior, inheritance applies only when
`notify_cron` is explicitly set (host migration-guard pattern). Unset → children
push as today. Simpler alternative if the maintainer prefers: no inheritance in
v1, document that the knob governs top-level automation turns only. Recommend
the guarded inheritance; either way add mode×subagent tests.

**D5 — Per-turn mode pinning.** (B1, B8) Resolve the mode once at `pre_llm_call`
(a scoped hook thread) and store it per session alongside `_reply_by_session`.
`_notify` and `_emit_progress` use the pinned value for that turn; the flush
timer reuses it and never resolves config on an unscoped thread. A config edit
applies at the next turn, not mid-turn; no shared TTL cache, no cross-profile
poisoning, no progress/reply mode disagreement. Sessions with no pinned mode
fail closed, as unknown platforms do today.

**D6 — Naming.** (A4) Keep `notify_cron` for continuity with #31; offer
`notify_automation` as the alternative in the issue and let the maintainer pick.
Whichever wins, the label/description must say it governs kanban too (that text
is all the Desktop picker shows). One knob, no per-platform splits now.

## 3. Implementation sketch

- `plugin.yaml`: `config_schema` block (D1) + version bump.
- `hermex_push/hooks.py`:
  - mode reader: `ctx.get_config('notify_cron', 'errors')` equivalent via
    `load_config_readonly()` + the plugin-settings entry lookup; normalize
    strip/lower; unknown value → `errors` + warning once per distinct raw value
    (module-level set; a typo'd value must not re-warn every turn).
  - pin mode per session at `pre_llm_call`; `_notify`/`_emit_progress` consume
    the pin; `subagent_start` records child → parent automation platform when
    the setting is explicitly configured (D4).
  - constructor kwarg `notify_cron: Optional[Callable[[], str]]` for test
    injection, mirroring `relay_url`; an `explicitly_configured` signal for the
    migration guard (reader returns value + was-set flag, or a sentinel).
- `hermex_push/sources.py`: `should_notify(session_id, platform, kind=None,
  notify_automation="errors")` stays pure; automation branch calls:

  ```python
  def automation_allows(mode: str, kind: str | None) -> bool:
      if mode == "all":
          return True
      if mode == "errors":
          return kind == "turn_error"
      return False  # off, and any unknown value: fail closed
  ```

  Legacy-prefix branch and native-notify/fail-closed ordering untouched.
  Remove or repurpose `KINDS_ALLOWED_ON_AUTOMATION` (dead otherwise; no
  test-only constants).
- Invalid values, two layers, both tested: the reader normalizes and falls back
  to `errors` with a warning; the pure gate fails closed on any unknown string
  (defense in depth — the layers must not contradict each other, v1's did).
- Version 0.7.3 → **0.8.0** in all four files `test_plugin.py` checks
  (`hermex_push/__init__.py`, `plugin.yaml`, `pyproject.toml`,
  `dashboard/manifest.json`). Re-check the number at PR time — the owner hit
  "0.7.1 and 0.7.2 are already taken" on #37.
- `requires_env` unchanged (the knob is optional behavior, not a required
  endpoint). No `_root_dotenv_value` extension. README section with the
  semantics table, the `off`-is-stricter warning, and the coverage boundary.
- Keep the `should_notify` change minimal and additive: open issue #35 redesigns
  the same gate (per-turn client scoping); a parameter addition rebases cleanly,
  a restructure would not. #34 (one-shot `--source tool` turns, platform='cli')
  is adjacent gate scope this knob does NOT cover — name both boundaries in the
  PR body.

Files: plugin.yaml, hooks.py, sources.py, README.md, pyproject.toml,
dashboard/manifest.json, hermex_push/__init__.py + tests (§4). ~60 source lines.

## 4. Tests

Baseline to report against: **119 passed, 8 skipped** on clean 0.7.3 (clean venv:
pytest, cryptography, fastapi, httpx, pyyaml). Also run against a hermes-agent
venv and diff any failures vs clean main, as #37 did.

Every new test gets a red/green label (the owner renamed a #37 test because #40
made it pass without the gate — don't repeat that):

- **Behavior-red discriminators** (fail on clean 0.7.3 for the right reason):
  `all`-mode cron reply/progress push; `off`-mode failed cron turn → zero events
  (clean emits turn_error); explicit-config subagent gating.
- **Signature-red only** (TypeError on the new kwarg — trivially cured, NOT
  behavioral proof): label as such; pair with a behavior-red assertion.
- **Regression guards** (green before and after, by design): the `errors`-default
  matrix, the two protected hook tests (`test_cron_turns_push_nothing`,
  `test_failed_cron_turn_still_pushes_turn_error` — both verified unchanged),
  legacy-skip cells, interactive-platform cells, fail-closed cells.

Matrix and cases:

1. `test_sources.py`: mode × kind (reply, turn_error, clarify, approval, None) ×
   platform (cron, kanban, desktop, webui, telegram, '', None, 'mystery') ×
   id style (local-hex, cron_/kanban_ prefix, ''). Legacy ids stay skipped in
   every mode on every platform (pin the cells v1 would have flipped, including
   legacy-on-telegram and legacy-with-unknown-platform). Empty session_id never
   notifies in any mode. Unknown mode string fails closed at the pure gate.
   Legacy id on an automation platform uses the platform branch.
2. `test_hooks.py` end-to-end (injected resolver + clock, CapturingSender,
   unseal): `all` cron turn → one reply + progress running/done; **paired
   positive control** parametrization ('Done.', 1), ('[SILENT]', 0),
   (' NO_REPLY. ', 0) — the silent cell alone passes without the feature;
   `off` failed turn → zero events incl. progress; interrupted turn under `all`
   → zero banners, progress running/done; hook-level clarify/approval on cron
   under `all` (pins the shared `_notify` path); subagent of a cron session
   under explicit `off`/`errors`/`all` and under unset (today's behavior).
3. Config read path: unset → errors; invalid → errors + warning (pin cadence:
   once per distinct raw value across repeated reads); normalization
   (' ALL '→all, 'Errors'→errors); settings isolated in the tmp HERMES_HOME
   config.yaml (conftest), not env.
4. Per-turn pinning: mode flip between pre_llm_call and on_session_end → the
   turn keeps its pinned mode; next turn picks up the new value.
5. `test_scopes.py`: two profiles with different modes via the served fixture's
   make_push → independent behavior, two instances; default reader resolves the
   active profile's settings (fake hermes_cli.config pattern from
   test_bot_name_follows_the_roster_chain).
6. Progress safety ports (the "spam is bounded" claim, tested not asserted):
   port the no_activity cadence test and the tool-coalescing test to
   platform='cron' + mode all.
7. `test_plugin.py`: four-file version sync (dynamic, no edit beyond the bump);
   required_env stays ['HERMEX_PUSH_RELAY_URL'].

## 5. Rollout

Owner style (from #37): merges fast, repairs contributor branches himself, runs
his own agent review loop (sol-loop) that cross-checks upstream hermes-agent
conventions. A clean, convention-aligned PR with the semantics table is likely
to land quickly; a pre-issue is optional, not required.

1. Caleb decides: feature issue first (surfaces D2/D4/D6 for the maintainer) or
   PR directly with the decisions stated and alternatives noted.
2. PR body: semantics table, zero-change claim with its two guards, #34/#35
   boundaries, version re-check, credits by plain name. Human-reviewed,
   deslopped prose. NO cold @mentions.
3. RadCod3: one short human-written reply in his own #31 thread after merge (no
   @mention), or leave notifying him to the owner — he has documented hostility
   to bot prose, and #31 closed with his ask unimplemented. Don't poke the bear
   with generated text.
4. Post-merge local verification per the hermex-push-ops skill: pinned reinstall,
   builtin cron tick with CHANGED monitor output (a suppressed run proves
   nothing), fresh-session first-sight line.

## 6. Open decisions

- **Q1 (maintainer):** key name `notify_cron` (thread continuity) vs
  `notify_automation` (accuracy). Either acceptable; label covers kanban.
- **Q2 (maintainer/Caleb):** subagent inheritance with explicit-config guard
  (recommended) vs document-only boundary in v1.
- **Q3 (Caleb):** issue-first vs PR-direct.
- Version number re-check at PR time (0.8.0 may be taken).

## 7. What v1 got wrong (review delta)

| v1 claim | Finding | v2 resolution |
|---|---|---|
| env resolver "mirrors relay URL exactly" | BLOCKER: cross-profile leak via unscoped timer + environ borrow + shared TTL cache (B1) | config_schema surface, no env reads (D1); per-turn pinning (D5) |
| "legacy follows the knob" + "zero change on upgrade" | Contradiction; flips #37's tested invariant; drops native-skip/fail-closed ordering (A2, B3, C1, C2) | legacy untouched (D3) |
| `off` = strict silence | subagent children pass in every mode (B2) | guarded inheritance (D4) |
| "invalid → errors semantics" at the gate | contradicts fail-closed sketch (C3) | two layers: reader falls back, gate fails closed |
| "all + [SILENT] → zero" as a feature test | passes without the feature (#37 rename precedent, C4) | paired positive control + red/green labels |
| "progress spam is bounded" / "deliver + silence markers for per-job control" | progress not silence-gated; deliver never gated banners (B5, B6) | honest wording in §1 |
| "per-profile comes free" | untested; resolution topology-dependent (A6, B4, C9) | scopes-fixture tests; config.yaml per-profile home |
| local-host aside (0.7.0 installed) | stale (A7) | dropped; host now on 0.7.3 |

## 8. Review provenance

Three independent reviewers, 2026-11-25, all approve-with-changes on v1:
A — upstream maintainer fit (7 findings; config_schema API and migration-guard
convention verified against hermes-agent source by the orchestrator);
B — adversarial correctness (11 findings, 1 blocker; probes in
scratch/notify_cron_review_probes.py; cron/kanban platform names confirmed on
this host); C — test strategy (10 findings; baseline suite run, protected tests
verified, red-green discriminators probed in scratch/notify_cron_probe.py).
All findings applied or explicitly decided above.
