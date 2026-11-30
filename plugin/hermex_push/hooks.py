"""Hook callbacks. One :class:`HermexPush` instance owns the per-session state that turns
hermes-agent lifecycle hooks into relay events.

Per turn: ``pre_llm_call`` records the platform and starts progress, ``post_llm_call`` captures
the final reply text, ``on_session_end`` is the single boundary that sends exactly one ``reply``
or ``turn_error`` (or nothing, for an interrupted turn or a reply the agent marked silent). Approvals come from the
``pre_approval_request`` observer, questions from ``pre_tool_call`` on the ``clarify`` tool.
Every callback swallows its own errors: a push must never break a turn. A session whose
platform was never seen gets nothing (fail closed), so an evicted chat-platform session can
never be pushed to the phone by mistake. The profile's ``notify_cron`` and ``notify_kanban``
settings (each off | errors | all, default errors) govern automation banners per platform; each
is resolved on the scoped hook thread at ``pre_llm_call`` and pinned for the turn, so the
unscoped flush timer never reads config.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections import OrderedDict
from typing import Any, Callable, Optional

from . import PLUGIN_NAME, RELAY_URL_ENV
from .keys import Keys, hermes_root, load_or_create_keys
from .payload import notify_event, preview, progress_event
from .privacy import keyed_id
from .progress import ProgressCoalescer, ProgressSnapshot
from .relay import RelaySender, ResultFn, allowed_relay_url, notify_url
from .silence import is_intentional_silence_response, strip_trailing_silence_marker
from .sources import AUTOMATION_PLATFORMS, coarse_source, should_notify

logger = logging.getLogger("hermex_push")

CLARIFY_TOOL = "clarify"
# The hermes-agent hooks this plugin observes; each is a same-named ``HermexPush`` method.
HOOK_NAMES = (
    "pre_llm_call", "post_llm_call", "on_session_end", "pre_tool_call", "post_tool_call",
    "pre_approval_request", "post_approval_response", "subagent_start",
)
MAX_TRACKED_SESSIONS = 4096
RELAY_URL_CACHE_SECONDS = 5.0
# The English label after the bot's name in each sealed title; a reply is titled by the name
# alone. Hermex builds the same title in the phone's language from ``kind`` and ``bot_name``, so
# this English copy only shows on app builds that predate ``bot_name``.
TITLE_LABELS = {"approval": "Approval needed", "clarify": "Question", "turn_error": "Turn failed"}


def _root_dotenv_value(key: str) -> str:
    """``KEY=VALUE`` from ``<hermes root>/.env`` so profiles inherit the host's relay URL. This
    bypasses profile secret scoping on purpose and must only ever read a non-secret setting."""
    try:
        for line in (hermes_root() / ".env").read_text(encoding="utf-8").splitlines():
            name, sep, value = line.strip().partition("=")
            if sep and name.strip() == key:
                return value.strip().strip("'\"")
    except Exception:
        pass
    return ""


def relay_url_from_env() -> str:
    """``HERMEX_PUSH_RELAY_URL`` resolved the way hermes-agent resolves any managed credential:
    the active profile scope, then the process environment, then the active home's ``.env``
    (the step hosts such as hermes-webui need, since they never export the Hermes ``.env``).
    A profile without its own value falls back to the root ``.env``. Anything but https (or
    plain http to loopback, for local capture) is refused so the install key never travels in
    the clear."""
    try:
        from hermes_cli.config import get_env_value
        value = get_env_value(RELAY_URL_ENV)
    except Exception:
        value = os.environ.get(RELAY_URL_ENV, "")
    value = (value or "").strip() or _root_dotenv_value(RELAY_URL_ENV)
    if value and not allowed_relay_url(value):
        logger.warning("hermex-push: refusing %s=%r (https required, http only to loopback)", RELAY_URL_ENV, value)
        return ""
    return value


NOTIFY_CRON_MODES = frozenset({"off", "errors", "all"})
# Per-platform knobs under the automation umbrella: a cron session reads notify_cron, a
# kanban session reads notify_kanban. Each defaults to errors (today's gate) independently.
NOTIFY_KEYS = {"cron": "notify_cron", "kanban": "notify_kanban"}
# One warning per distinct (key, invalid value), not per turn: the reader re-runs every pre_llm_call.
_WARNED_NOTIFY_CRON_VALUES: set[str] = set()


def notify_mode_from_config(platform: str) -> Optional[str]:
    """The profile's ``plugins.entries.hermex-push.settings.notify_<platform>``, or None when unset.

    Reads through the host's profile-scope-aware, file-signature-cached config reader (the same
    path ``ctx.get_config`` uses), so a scoped hook thread gets its own profile's value and an
    edit applies at the next turn. None means "unset": the caller uses the documented default
    AND skips the migration-guarded subagent inheritance. Any stored value — including an
    invalid one, which normalizes to ``errors`` with one warning per distinct raw value —
    counts as explicitly set for that guard: the user touched the knob. A present-but-null
    settings key is unset, with no legacy fallback, exactly as ``ctx.get_config`` treats it.
    Outside hermes-agent, or on any read/normalize failure, the knob is unset: the documented
    default applies and the hook never raises. A host config outage (``ConfigBackendUnavailable``,
    a ``SystemExit`` subclass) fails closed to ``off`` — never the default, which could emit a
    failure banner the unavailable config actually opted out of. A platform outside the
    automation umbrella has no knob and reads as unset."""
    key = NOTIFY_KEYS.get((platform or "").strip().lower())
    if key is None:
        return None
    try:
        from hermes_cli.config import load_config_readonly
        config = load_config_readonly() or {}
        # Walk plugins.entries.<id> directly (the docs' plugin-author path) instead of the
        # private _plugin_settings_entry helper, so an upstream internal move cannot silently
        # revert an explicit off to failure banners.
        entries = config.get("plugins", {}).get("entries", {})
        entry = entries.get(PLUGIN_NAME) if isinstance(entries, dict) else None
        entry = entry if isinstance(entry, dict) else {}
        settings = entry.get("settings")
        if isinstance(settings, dict) and key in settings:
            raw = settings[key]
            if raw is None:
                return None
        else:
            legacy = entry.get("config")  # the legacy subtree ctx.get_config falls back to
            raw = legacy.get(key) if isinstance(legacy, dict) else None
        if raw is None:
            return None
        if raw is False:
            # YAML 1.1 parses unquoted off/no as False; the host coerces this spelling
            # elsewhere (approval_context, cli_init_mixin), so honor the user's intent.
            return "off"
        mode = str(raw).strip().lower()
        if mode in NOTIFY_CRON_MODES:
            return mode
        token = key + ":" + str(raw)  # hashable even when the stored value is a list/dict
        if token not in _WARNED_NOTIFY_CRON_VALUES:
            _WARNED_NOTIFY_CRON_VALUES.add(token)
            logger.warning("hermex-push: %s=%r is not off|errors|all; using errors", key, raw)
        return "errors"
    except SystemExit:
        # ConfigBackendUnavailable is a SystemExit subclass by host design, so `except Exception`
        # would let a config outage escape the hook and break the turn. Contain it and fail
        # closed to off: the unavailable config might say off.
        logger.debug("hermex-push: config backend unavailable; %s fails closed to off", key)
        return "off"
    except Exception:
        return None


def notify_cron_from_config() -> Optional[str]:
    """Back-compat: the cron knob. The umbrella reader is ``notify_mode_from_config(platform)``."""
    return notify_mode_from_config("cron")


def bot_name_for(profile: str) -> str:
    """The name Hermex's bot roster shows for a Profile: its Desktop title, then its
    ``display_name``, then the slug, with the default Profile as "Hermes". Read from the host's
    ``profile.yaml`` on every banner (hermes-agent caches the read by file signature), so a rename
    shows on the next one. ``hermes_cli.profiles`` is a hermes-agent internal: a host without it,
    or a read that fails, gets the slug."""
    fallback = profile if profile and profile != "default" else "Hermes"
    try:
        from hermes_cli.profiles import get_profile_dir, read_profile_meta
        meta = read_profile_meta(get_profile_dir(profile or "default"))
        names = (str(meta.get(key) or "").strip() for key in ("bot_title", "display_name"))
        return next((name for name in names if name), fallback)
    except Exception:
        return fallback


class _Recent(OrderedDict):
    """Bounded insertion-ordered map so long-lived gateways never grow without limit."""

    def remember(self, key: str, value: Any) -> None:
        self[key] = value
        self.move_to_end(key)
        while len(self) > MAX_TRACKED_SESSIONS:
            self.popitem(last=False)


def _blank_session() -> dict[str, Any]:
    """One session's gate state. Platform, mode pin and inherited automation live in ONE
    record so they evict together: an evicted automation session then has no platform and the
    gate's existing fail-closed branch applies, instead of a remembered platform meeting a
    fallen-back mode pin (which would leak a failure banner under an explicit ``off``)."""
    return {"platform": "", "mode": "errors", "explicit": False, "inherited": "", "subagent": False,
            "pinned": False, "parent": "", "gen": 0, "epoch": 0, "lineage_seen": False,
            "turn": 0, "pin_turn": -1}


def clarify_question(args: Optional[dict[str, Any]]) -> str:
    """The first question of a ``clarify`` call, canonical ``questions: [{question}]`` shape
    first, legacy top-level ``question`` second; a batch notes how many more there are."""
    args = args or {}
    questions = args.get("questions")
    if isinstance(questions, list) and questions:
        first = questions[0]
        text = str((first.get("question") if isinstance(first, dict) else first) or "")
        if text and len(questions) > 1:
            text += f" (+{len(questions) - 1} more)"
        if text:
            return text
    return str(args.get("question") or "") or "The agent has a question for you."


class HermexPush:
    # Marks this plugin's hook callbacks across module copies (see ``scopes``).
    is_hermex_push = True

    def __init__(
        self, *, profile: str = "", sender: Optional[RelaySender] = None,
        keys_loader: Callable[[], Keys] = load_or_create_keys,
        relay_url: Callable[[], str] = relay_url_from_env, now: Callable[[], float] = time.time,
        schedule: Optional[Callable[[float, Callable[[], None]], Any]] = None,
        bot_name: Optional[Callable[[], str]] = None,
        notify_automation: Optional[Callable[[str], Optional[str]]] = None,
    ) -> None:
        self._profile = "" if profile == "default" else profile
        self._bot_name = bot_name or (lambda: bot_name_for(self._profile))
        self._sender = sender or RelaySender()
        self._keys_loader = keys_loader
        self._relay_url = relay_url
        self._relay_url_cache: tuple[float, str] = (float("-inf"), "")
        self._notify_automation = notify_automation or notify_mode_from_config
        self._now = now
        self._schedule = schedule or self._timer
        self._lock = threading.RLock()
        self._keys: Optional[Keys] = None
        self._sessions = _Recent()  # session_id -> _blank_session record; gate state evicts as one
        self._reply_by_session = _Recent()
        # Instance-wide, never evicted: a per-record counter would reset on eviction and let a
        # stale worker reclaim the same generation (ABA). Tokens must be unique for the process.
        self._gen_counter = 0
        self._progress = ProgressCoalescer()
        self._flush_at: Optional[float] = None  # when the armed flush fires; None when unarmed
        self._flush_timer: Optional[threading.Timer] = None
        self._closed = False

    # -- wiring ---------------------------------------------------------------------------

    def hook_callbacks(self) -> dict[str, Callable[..., None]]:
        return {name: getattr(self, name) for name in HOOK_NAMES}

    def close(self) -> None:
        """Plugin unload: stop the flush timer and the relay thread so a reload leaks nothing."""
        with self._lock:
            self._closed = True
            timer, self._flush_timer = self._flush_timer, None
        if timer is not None:
            timer.cancel()
        self._sender.close()

    def _timer(self, delay: float, fn: Callable[[], None]) -> threading.Timer:
        timer = threading.Timer(delay, fn)
        timer.daemon = True
        timer.start()
        return timer

    def _keys_or_none(self) -> Optional[Keys]:
        if self._keys is None:
            try:
                self._keys = self._keys_loader()
            except Exception:
                logger.warning("hermex-push: keys unavailable; nothing will be sent", exc_info=True)
        return self._keys

    def _relay(self) -> str:
        """Relay URL, re-resolved at most every few seconds so the turn path never re-reads a file."""
        with self._lock:
            resolved_at, url = self._relay_url_cache
            if self._now() - resolved_at < RELAY_URL_CACHE_SECONDS:
                return url
        url = self._relay_url()
        with self._lock:
            self._relay_url_cache = (self._now(), url)
        return url

    def _send(self, event: dict[str, Any], on_result: Optional[ResultFn] = None) -> bool:
        url = self._relay()
        keys = self._keys_or_none()
        if not url or keys is None or self._closed:
            logger.debug("hermex-push: relay not configured; dropping a %s event", event.get("kind"))
            return False
        return self._sender.enqueue(notify_url(url, keys.install_key), event, on_result)

    def _session(self, session_id: str) -> tuple[str, str, bool]:
        record = self._sessions.get(session_id)
        platform = record["platform"] if record else ""
        return platform, coarse_source(platform), bool(record and record["subagent"])

    def _mode_for(self, session_id: str) -> str:
        """The turn's pinned mode. A session with no record — evicted, or one whose
        ``pre_llm_call`` never fired — gets today's default without resolving anything: config
        reads happen only on scoped hook threads, never on the unscoped flush timer. At seal
        time an unpinned record is re-resolved on the scoped thread before any banner goes out."""
        record = self._sessions.get(session_id)
        return record["mode"] if record else "errors"

    def _resolve_mode(self, session_id: str, platform: str, record: Optional[dict]) -> Optional[str]:
        """Resolve the automation knob for this session's EFFECTIVE platform: a cron session
        reads ``notify_cron``, a kanban session ``notify_kanban``. The resolver is called for every
        session (the real reader short-circuits non-automation platforms to unset, so an interactive
        turn does no config IO); a delegated child whose lineage is still unknown reads both knobs
        and fails closed to the most restrictive explicit choice, so an evicted automation parent
        cannot leak a banner under off. Runs on a scoped hook thread, outside the lock."""
        gate = self._gate_platform(session_id, platform)
        if (record is not None and record["subagent"] and record["parent"]
                and not record["lineage_seen"]):
            # Unknown lineage (parent evicted/untracked): re-combine BOTH knobs every resolve.
            # A fail-closed marker (inherited="cron") only picks the gate platform; it must not
            # make us re-read cron's knob alone, which could be "all" while kanban's "off" was
            # what silenced the orphan. Real inherited children have lineage_seen=True and read
            # their own platform's knob below.
            return self._resolve_orphan()
        return self._notify_automation(gate)

    def _resolve_orphan(self) -> Optional[str]:
        """Unknown-lineage child: combine both knobs, most restrictive wins (off > errors > all).
        None only when BOTH are unset, preserving 0.7.3's failure-passthrough default; any explicit
        setting marks the child explicit so the fail-closed orphan guard can engage. An orphan of an
        ``all`` parent reads errors when the other platform is more restrictive — a bounded-memory
        boundary that errs toward silence, never toward a leak."""
        modes = [self._notify_automation(p) for p in ("cron", "kanban")]
        if all(m is None for m in modes):
            return None
        normalized = [m if m in NOTIFY_CRON_MODES else "errors" for m in modes]
        for restrictive in ("off", "errors"):
            if restrictive in normalized:
                return restrictive
        return "all"

    def _gate_platform(self, session_id: str, platform: str) -> str:
        """A delegated child of an automation session gates as automation when the profile set
        that platform's knob (``notify_cron``/``notify_kanban``) explicitly (``subagent_start``
        records the inheritance); otherwise the session's own platform decides. Lineage is
        re-derived lazily so a parent that was
        evicted at spawn time but tracked again later still gates the child."""
        record = self._sessions.get(session_id)
        if record is None:
            return platform
        is_child = record["subagent"] and record["parent"]
        parent = self._sessions.get(record["parent"]) if is_child else None
        # A reappeared CONFIRMED parent overrides any fail-closed marker: confirm the REAL
        # platform's lineage so a kanban child is not stranded under a cron=off marker. An
        # unconfirmed orphan parent carries only a synthetic marker, so it must not re-confirm
        # a grandchild (which would read one knob and bypass the combine that silenced it).
        if parent is not None and parent["explicit"] \
                and (not parent["subagent"] or parent["lineage_seen"]):
            name = (parent["inherited"] or parent["platform"]).strip().lower()
            if name in AUTOMATION_PLATFORMS:
                record["inherited"] = name
                record["lineage_seen"] = True
                return name
        if record["inherited"]:
            return record["inherited"]  # confirmed inheritance, or a fail-closed orphan marker
        if is_child and parent is None and record["explicit"] and record["mode"] == "off" \
                and not record["lineage_seen"]:
            record["inherited"] = "cron"  # lineage never observed; fail closed under explicit off
            return "cron"
        return platform

    def _seal_gate(self, session_id: str, platform: str, seal_mode: tuple[str, bool]) -> str:
        """The ending turn's OWN gate-platform decision, computed under the lock from its own
        resolved mode — a newer claim's pin must not change this seal's orphan verdict."""
        record = self._sessions.get(session_id)
        if record is None:
            return platform
        is_child = record["subagent"] and record["parent"]
        parent = self._sessions.get(record["parent"]) if is_child else None
        if parent is not None and parent["explicit"] \
                and (not parent["subagent"] or parent["lineage_seen"]):
            name = (parent["inherited"] or parent["platform"]).strip().lower()
            if name in AUTOMATION_PLATFORMS:
                return name  # reappeared confirmed parent overrides a fail-closed marker
        if record["inherited"]:
            return record["inherited"]
        if is_child and parent is None and seal_mode[1] and seal_mode[0] == "off" \
                and not record["lineage_seen"]:
            return "cron"  # lineage never observed; the ending turn resolved explicit off
        return platform

    def _notify(self, kind: str, session_id: str, event_ref: str,
                _mode_override: Optional[tuple[str, bool]] = None,
                _gate_override: Optional[str] = None, **content: Any) -> None:
        """Seal one banner. ``content`` is the ``preview`` fields besides the title, which is
        the bot's name and the kind's label; the name is only read when a banner goes out.
        ``_mode_override``/``_gate_override`` carry the ending turn's own resolved mode and gate
        decision when its pin was evicted and a newer claim may have moved the shared record."""
        platform, source, is_subagent = self._session(session_id)
        mode = (_mode_override[0] if _mode_override else None) or self._mode_for(session_id)
        gate = _gate_override if _gate_override is not None else self._gate_platform(session_id, platform)
        if not should_notify(session_id, gate, kind, mode):
            return
        keys = self._keys_or_none()
        if keys is None:
            return
        name = self._bot_name() or self._profile or "Hermes"
        label = TITLE_LABELS.get(kind)
        sealed = preview(title=f"{name} · {label}" if label else name, bot_name=name,
                         profile=self._profile, **content)
        self._send(notify_event(
            kind=kind, session_id=session_id, event_ref=event_ref, source=source, is_subagent=is_subagent,
            keys=keys, preview=sealed, now=self._now(),
        ))

    # -- progress -------------------------------------------------------------------------

    def _emit_progress(self, snapshot: Optional[ProgressSnapshot],
                       _mode_override: Optional[tuple[str, bool]] = None,
                       _gate_override: Optional[str] = None) -> None:
        if snapshot is None:
            self._arm_flush()
            return
        platform, source, is_subagent = self._session(snapshot.session_id)
        mode = (_mode_override[0] if _mode_override else None) or self._mode_for(snapshot.session_id)
        gate = (_gate_override if _gate_override is not None
                else self._gate_platform(snapshot.session_id, platform))
        if not should_notify(snapshot.session_id, gate, None, mode):
            return
        keys = self._keys_or_none()
        if keys is None:
            return
        session_id = snapshot.session_id
        self._send(progress_event(
            session_id=session_id, source=source, is_subagent=is_subagent, keys=keys,
            status=snapshot.status, tool=snapshot.tool, tool_calls=snapshot.tool_calls,
            started_at=snapshot.started_at, now=self._now(),
        ), on_result=lambda result: self._progress_answered(session_id, result))

    def _progress_answered(self, session_id: str, result: str) -> None:
        """The relay's answer to a delivered progress event (drain thread). ``no_activity`` means
        no phone shows a Live Activity for the session, so its routine updates quiet down; any
        other answer, including an older relay's ``accepted``, keeps the normal cadence."""
        with self._lock:
            if result == "no_activity":
                self._progress.unwatched(session_id, self._now())
            else:
                self._progress.watched(session_id)
        self._arm_flush()

    def _arm_flush(self) -> None:
        """Schedule a flush for when the earliest held update's hold ends, replacing an armed
        flush that would fire later (another session's hold can end first). A stray flush is
        harmless: it sends only what is due and re-arms."""
        with self._lock:
            if self._closed:
                return
            now = self._now()
            delay = self._progress.flush_delay(now)
            if delay is None or (self._flush_at is not None and self._flush_at <= now + delay):
                return
            self._flush_at = now + delay
            replaced, self._flush_timer = self._flush_timer, None
        if replaced is not None:
            replaced.cancel()
        try:
            timer = self._schedule(delay, self.flush_progress)
        except Exception:
            with self._lock:
                self._flush_at = None
            logger.debug("hermex-push: could not schedule a progress flush", exc_info=True)
            return
        with self._lock:
            self._flush_timer = timer if isinstance(timer, threading.Timer) else None

    def flush_progress(self) -> None:
        with self._lock:
            self._flush_at = None
            self._flush_timer = None
            snapshots = self._progress.due(self._now())
        for snapshot in snapshots:
            self._emit_progress(snapshot)
        self._arm_flush()

    # -- hook callbacks (kwargs only; unknown kwargs ignored) ------------------------------

    def _remember_platform(self, session_id: str, platform: str) -> bool:
        """Record a session's platform; True the first time a platform is seen for the session."""
        record = self._sessions.get(session_id)
        first_sight = record is None or not record["platform"]
        if record is None:
            record = _blank_session()
        if platform:
            record["platform"] = platform
        self._sessions.remember(session_id, record)
        return first_sight and bool(platform)

    def pre_llm_call(self, *, session_id: str = "", platform: str = "", **_: Any) -> None:
        try:
            # Claim under the lock BEFORE the slow resolve: a unique generation token, the
            # current epoch, the platform (so spawn-time inheritance sees it even if this
            # worker is abandoned), and the reply pop at 0.7.3 timing. The host runs this hook
            # in an abandonable timeout worker and suppresses it for 60s after a timeout, so a
            # newer claim may never arrive: the commit must ALSO drop when the turn's own
            # lifecycle (post_llm_call / on_session_end) has bumped the epoch.
            with self._lock:
                record = self._sessions.get(session_id)
                if record is None:
                    record = _blank_session()
                self._gen_counter += 1
                gen = self._gen_counter
                record["gen"] = gen
                epoch = record["epoch"]
                first_sight = not record["platform"] and bool(platform)
                if platform:
                    record["platform"] = platform
                # A new claim invalidates the previous turn's pin: if this resolve is abandoned,
                # the record must read as unresolved so tool progress falls back to the default
                # and the seal re-resolves the CURRENT config instead of trusting a stale mode.
                record["pinned"] = False
                record["mode"] = "errors"
                record["explicit"] = False
                self._sessions.remember(session_id, record)
                self._reply_by_session.pop(session_id, None)
                # Progress state at claim time (0.7.3 timing): an abandoned resolve must not cost
                # the turn its Live Activity. Interactive running goes out now; automation
                # running is deferred to the commit, which knows the resolved mode. Gate on the
                # EFFECTIVE platform (a cron child defers), and defer an orphan whose lineage was
                # never observed so a config flip cannot leak its running under off.
                snapshot = self._progress.turn_started(session_id, self._now())
                gate = self._gate_platform(session_id, platform)
                defer_orphan = (record["subagent"] and record["parent"] and not record["inherited"]
                                and not record["lineage_seen"])
                claim_emitted = not defer_orphan and should_notify(session_id, gate, None, "errors")
            if first_sight:  # ids and platform only, never content
                logger.info("hermex-push: session %s platform=%r source=%s", session_id, platform,
                            coarse_source(platform))
            if claim_emitted:
                self._emit_progress(snapshot)
            # Resolve on the calling (scoped hook) thread, outside the lock: the host's config
            # reader is profile-scope-aware and file-signature-cached.
            raw = self._resolve_mode(session_id, platform, record)
            mode = raw if raw in NOTIFY_CRON_MODES else "errors"
            with self._lock:
                record = self._sessions.get(session_id)
                if record is None or record["gen"] != gen or record["epoch"] != epoch:
                    return  # stale worker: a newer turn claimed, or this turn already moved on
                record["mode"], record["explicit"] = mode, raw is not None
                record["pinned"] = True
                record["pin_turn"] = record["turn"]  # this pin belongs to the current turn
                self._sessions.remember(session_id, record)
            if not claim_emitted:
                self._emit_progress(snapshot)
        except Exception:
            logger.warning("hermex-push: pre_llm_call failed", exc_info=True)

    def post_llm_call(self, *, session_id: str = "", user_message: Any = "", assistant_response: Any = "",
                      platform: str = "", **_: Any) -> None:
        try:
            with self._lock:
                self._remember_platform(session_id, platform)
                record = self._sessions.get(session_id)
                if record is not None:
                    record["epoch"] += 1  # the turn moved on; any in-flight pre commit is stale
                self._reply_by_session.remember(session_id, (user_message, assistant_response))
        except Exception:
            logger.warning("hermex-push: post_llm_call failed", exc_info=True)

    def on_session_end(self, *, session_id: str = "", completed: bool = False, interrupted: bool = False,
                       failed: bool = False, turn_id: str = "", turn_exit_reason: str = "",
                       platform: str = "", **_: Any) -> None:
        try:
            seal_mode: Optional[tuple[str, bool]] = None
            seal_gate: Optional[str] = None
            with self._lock:
                self._remember_platform(session_id, platform)
                record = self._sessions.get(session_id)
                current_turn = record["turn"] if record is not None else 0
                # A pin belongs to the turn that committed it. The host can skip pre_llm_call
                # entirely (60s suppression after a timeout), so a stale pin from an earlier
                # turn must not govern this seal: compare the pin's turn, not just `pinned`.
                needs_pin = record is not None and record["pin_turn"] != current_turn
                if record is not None:
                    record["epoch"] += 1  # the turn moved on; any in-flight pre commit is stale
                    if not needs_pin:
                        # Snapshot the pinned mode AND gate decision under the same lock: a
                        # newer claim must not flip this seal between the epoch bump and the IO.
                        seal_mode = (record["mode"], record["explicit"])
                        seal_gate = self._seal_gate(session_id, platform, seal_mode)
                    record["turn"] += 1  # this seal consumes the turn; the next needs a fresh pin
                captured = self._reply_by_session.pop(session_id, None)
                snapshot = self._progress.turn_ended(session_id, self._now(), failed=bool(failed))
            if needs_pin:
                raw = self._resolve_mode(session_id, platform, record)
                seal_mode = (raw if raw in NOTIFY_CRON_MODES else "errors", raw is not None)
                with self._lock:
                    record = self._sessions.get(session_id)
                    # Only pin the consumed turn if no newer claim has pinned it or a later turn.
                    # `!= current_turn` would also match a NEWER claim's later pin_turn and let this
                    # stale seal clobber it (leaking events under the newer platform's off). `<`
                    # writes solely when the pin is still older than the turn this seal consumed.
                    if record is not None and record["pin_turn"] < current_turn:
                        record["mode"], record["explicit"] = seal_mode
                        record["pinned"] = True
                        record["pin_turn"] = current_turn
                    # Snapshot the ending turn's own gate decision too: a newer claim committing
                    # during the resolve must not flip this seal's orphan verdict.
                    seal_gate = self._seal_gate(session_id, platform, seal_mode)
            # The ending turn gates on its OWN resolved mode even if a concurrent pre_llm_call
            # re-pinned the shared record while the resolver ran (the host can abandon a
            # timed-out hook without joining it). Never overwrite the newer pin.
            self._emit_progress(snapshot, _mode_override=seal_mode, _gate_override=seal_gate)
            if interrupted:
                return
            ref = turn_id or str(int(self._now()))
            if failed:
                self._notify("turn_error", session_id, ref, _mode_override=seal_mode,
                             _gate_override=seal_gate,
                             body=turn_exit_reason or "The agent stopped without finishing.")
            elif completed and captured is not None:
                user_message, reply = captured
                if not is_intentional_silence_response(reply):
                    self._notify("reply", session_id, ref, _mode_override=seal_mode,
                                 _gate_override=seal_gate,
                                 subtitle=user_message,
                                 body=strip_trailing_silence_marker(reply))
        except Exception:
            logger.warning("hermex-push: on_session_end failed; a push was dropped", exc_info=True)

    def pre_tool_call(self, *, tool_name: str = "", args: Optional[dict[str, Any]] = None, session_id: str = "",
                      tool_call_id: str = "", **_: Any) -> None:
        try:
            now = self._now()
            if tool_name == CLARIFY_TOOL:
                with self._lock:
                    snapshot = self._progress.waiting(session_id, now)
                self._emit_progress(snapshot)
                self._notify("clarify", session_id, tool_call_id or f"{tool_name}:{int(now)}",
                             body=clarify_question(args), request_id=tool_call_id)
                return
            with self._lock:
                snapshot = self._progress.tool_started(session_id, tool_name, now)
            self._emit_progress(snapshot)
        except Exception:
            logger.warning("hermex-push: pre_tool_call failed", exc_info=True)

    def post_tool_call(self, *, tool_name: str = "", session_id: str = "", **_: Any) -> None:
        try:
            with self._lock:
                if tool_name == CLARIFY_TOOL:
                    snapshot = self._progress.resumed(session_id, self._now())
                else:
                    snapshot = self._progress.tool_finished(session_id, self._now())
            self._emit_progress(snapshot)
        except Exception:
            logger.warning("hermex-push: post_tool_call failed", exc_info=True)

    def _approval_session(self, session_id: str, session_key: str) -> str:
        """The agent session id when the host bound one, else an opaque id derived from the
        gateway session key, which can embed chat ids or phone numbers and must never go out raw."""
        if session_id:
            return session_id
        keys = self._keys_or_none()
        if not session_key or keys is None:
            return ""
        return keyed_id("session", session_key, install_key=keys.install_key)

    def pre_approval_request(self, *, command: str = "", description: str = "", session_key: str = "",
                             session_id: str = "", surface: str = "", request_id: str = "",
                             tool_call_id: str = "", **_: Any) -> None:
        if surface == "smart":  # auxiliary-model decision, nobody is waiting
            return
        try:
            sid = self._approval_session(session_id, session_key)
            with self._lock:
                snapshot = self._progress.waiting(sid, self._now())
            self._emit_progress(snapshot)
            ref = request_id or tool_call_id or f"approval:{int(self._now())}"
            # The command is shell, not markdown: flattening would turn `*.md` or `__pycache__`
            # into a different command than the one awaiting approval.
            self._notify("approval", sid, ref, subtitle=description, body=command, request_id=request_id,
                         markdown=False)
        except Exception:
            logger.warning("hermex-push: pre_approval_request failed", exc_info=True)

    def post_approval_response(self, *, session_key: str = "", session_id: str = "", **_: Any) -> None:
        try:
            with self._lock:
                snapshot = self._progress.resumed(self._approval_session(session_id, session_key), self._now())
            self._emit_progress(snapshot)
        except Exception:
            logger.warning("hermex-push: post_approval_response failed", exc_info=True)

    def subagent_start(self, *, child_session_id: Optional[str] = None, parent_session_id: str = "",
                       **_: Any) -> None:
        try:
            if not child_session_id:
                return
            with self._lock:
                child = self._sessions.get(child_session_id)
                if child is None:
                    child = _blank_session()
                    self._sessions.remember(child_session_id, child)
                child["subagent"] = True
                child["parent"] = parent_session_id or ""
                # Migration-guarded inheritance (host convention for changed defaults): only an
                # explicitly set notify_cron/notify_kanban gates delegated children as automation.
                # Unset keeps 0.7.3 behavior — children of cron jobs push — so upgrading changes
                # nothing until the user touches the knob. The host payload carries parent_session_id.
                parent = self._sessions.get(parent_session_id) if parent_session_id else None
                parent_platform = ""
                # A root automation session is confirmed by its platform; a delegated child is
                # confirmed only by observed lineage. An unconfirmed orphan's inherited="cron"
                # is a synthetic fail-closed marker, NOT real cron lineage, so it must not
                # propagate to a grandchild as confirmed (which would read only cron and bypass
                # the kanban=off that silenced the orphan).
                parent_confirmed = False
                unresolved_automation = False
                if parent is not None:
                    parent_confirmed = not parent["subagent"] or parent["lineage_seen"]
                    if parent_confirmed:
                        # Spawn observed a confirmed parent: a later eviction must not reclassify
                        # this child as unknown-lineage (a desktop parent's child keeps pushing).
                        child["lineage_seen"] = True
                        parent_platform = (parent["inherited"] or parent["platform"]).strip().lower()
                        if parent["explicit"] and parent_platform in AUTOMATION_PLATFORMS:
                            child["inherited"] = parent_platform
                    # An automation parent whose pin has not committed yet (abandoned pre_llm_call)
                    # is present-but-unresolved, not "missing": re-resolve here so an explicit off
                    # still gates the child. subagent_start runs on the caller thread, unbounded.
                    unresolved_automation = (parent_confirmed and not parent["explicit"]
                                             and parent_platform in AUTOMATION_PLATFORMS)
                # An unconfirmed-orphan parent leaves the grandchild's lineage unknown too.
                unknown_parent = parent is not None and not parent_confirmed
                orphan = bool(parent_session_id) and (
                    parent is None or unresolved_automation or unknown_parent)
            if orphan:
                raw = (self._notify_automation(parent_platform)
                       if parent_platform in AUTOMATION_PLATFORMS else self._resolve_orphan())
                if raw is not None:
                    with self._lock:
                        child = self._sessions.get(child_session_id)
                        if child is not None and not child["inherited"]:
                            if parent_platform in AUTOMATION_PLATFORMS:
                                child["inherited"] = parent_platform
                            elif raw == "off":
                                # Parent evicted: lineage unknown. Fail closed under explicit
                                # off rather than emit a possibly-automation turn; bounded like
                                # reply-capture eviction. Unset/errors keep 0.7.3 behavior.
                                child["inherited"] = "cron"
        except Exception:
            logger.warning("hermex-push: subagent_start failed", exc_info=True)
