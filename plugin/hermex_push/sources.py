"""Which sessions get a push, and the coarse ``source`` every payload carries.

``platform`` is the agent's platform string. Hermex's Bot connection runs through the Hermes
Desktop backend, whose sessions carry the source the creating client declared: ``ios`` for
sessions phone clients created (observed on the owner's host for a Hermex Bot turn), ``desktop``
or ``tui`` for its own surfaces; hermes-webui constructs its agents with ``platform="webui"``.
Group rooms (``bot_room``) and other clients stay ``other``. Chat platforms that already notify
natively are skipped, as are cron and kanban sessions, which never have a human waiting on a
phone — except a failed automation turn: ``turn_error`` is the one banner an automation still
deserves by default, because nothing else surfaces a broken run on the phone. The profile's
``notify_cron``/``notify_kanban`` settings (each off | errors | all) govern that default per
platform; see ``automation_allows``.
"""

from __future__ import annotations

BOT_PLATFORMS = frozenset({"ios", "desktop", "tui"})
WEBUI_PLATFORMS = frozenset({"webui"})

# Platforms whose own client already delivers notifications (built-in enum values plus the
# bundled chat plugins). Everything else is pushed.
NATIVE_NOTIFY_PLATFORMS = frozenset({
    "telegram", "discord", "whatsapp", "whatsapp_cloud", "slack", "signal", "mattermost", "matrix",
    "homeassistant", "email", "sms", "dingtalk", "feishu", "wecom", "wecom_callback", "weixin",
    "bluebubbles", "qqbot", "yuanbao", "irc", "line", "teams", "google_chat", "ntfy", "simplex",
    "buzz", "photon", "raft", "a2a",
})

SKIPPED_SESSION_PREFIXES = ("cron_", "kanban_")
# Hermes 0.22+ names cron and kanban sessions "local-<hash>" and sets their platform to
# "cron"/"kanban", so the id-prefix check alone no longer catches them.
AUTOMATION_PLATFORMS = frozenset({"cron", "kanban"})


def coarse_source(platform: str | None) -> str:
    """``bot`` / ``webui`` / ``other``."""
    name = (platform or "").strip().lower()
    if name in BOT_PLATFORMS:
        return "bot"
    if name in WEBUI_PLATFORMS:
        return "webui"
    return "other"


def automation_allows(mode: str, kind: str | None) -> bool:
    """One resolved automation mode's verdict for an automation turn. ``errors`` (the
    documented default, what 0.7.3 shipped) keeps the failure banner; ``all`` opens replies and
    progress too; ``off`` silences everything. Any unknown value fails closed."""
    if mode == "all":
        return True
    if mode == "errors":
        return kind == "turn_error"
    return False


def should_notify(session_id: str | None, platform: str | None, kind: str | None = None,
                  notify_automation: str = "errors") -> bool:
    """Fail closed: a session whose platform is unknown could be a chat platform that already
    notified the user, so it gets nothing until a turn hook names its platform. ``kind`` is the
    banner kind (progress calls omit it). ``notify_automation`` is the profile's resolved
    per-platform mode (``notify_cron`` for cron, ``notify_kanban`` for kanban) and governs only
    the automation-platform branch; legacy ``cron_``/
    ``kanban_`` id prefixes stay skipped in every mode, preserving 0.7.3's invariant (pre-0.22
    hosts need an upgrade for the knob to act)."""
    if not session_id:
        return False
    name = (platform or "").strip().lower()
    if name in AUTOMATION_PLATFORMS:
        return automation_allows(notify_automation, kind)
    if session_id.startswith(SKIPPED_SESSION_PREFIXES):
        return False
    return bool(name) and name not in NATIVE_NOTIFY_PLATFORMS
