"""Which sessions get a push, and the coarse ``source`` every payload carries.

``platform`` is the agent's platform string. Hermex's Bot connection runs through the Hermes
Desktop backend, whose sessions carry the source the creating client declared: ``gui`` for
Hermex, ``ios`` for other phone clients, ``desktop`` or ``tui`` for its own surfaces; hermes-webui
constructs its agents with ``platform="webui"``.
Group rooms (``bot_room``) and other clients stay ``other``. Chat platforms that already notify natively are skipped, as
are cron and kanban sessions, which never have a human waiting on a phone — except a failed
automation turn: ``turn_error`` is the one banner an automation still deserves, because nothing
else surfaces a broken run on the phone. Terminal (``cli``) turns have someone at the terminal,
so by default they push nothing at all.
"""

from __future__ import annotations

BOT_PLATFORMS = frozenset({"gui", "ios", "desktop", "tui"})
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
# Each platform here has a notify_<platform> setting: off, errors (only turn_error) or all, with
# this default when the setting is missing or unrecognized. Automations default to errors, because
# nothing else surfaces a broken run on the phone; a CLI user is at the terminal, so cli is off.
NOTIFY_MODE_DEFAULTS = {"cron": "errors", "kanban": "errors", "cli": "off"}
AUTOMATION_PLATFORMS = frozenset(NOTIFY_MODE_DEFAULTS)
AUTOMATION_MODES = ("off", "errors", "all")


def coarse_source(platform: str | None) -> str:
    """``bot`` / ``webui`` / ``other``."""
    name = (platform or "").strip().lower()
    if name in BOT_PLATFORMS:
        return "bot"
    if name in WEBUI_PLATFORMS:
        return "webui"
    return "other"


def should_notify(session_id: str | None, platform: str | None, kind: str | None = None,
                  mode: str | None = None) -> bool:
    """Fail closed: a session whose platform is unknown could be a chat platform that already
    notified the user, so it gets nothing until a turn hook names its platform. ``kind`` is the
    banner kind (progress calls omit it); ``mode`` is the cron/kanban/cli platform's setting,
    its default when omitted."""
    if not session_id:
        return False
    name = (platform or "").strip().lower()
    if name in AUTOMATION_PLATFORMS:
        mode = mode or NOTIFY_MODE_DEFAULTS[name]
        return mode == "all" or (mode == "errors" and kind == "turn_error")
    if session_id.startswith(SKIPPED_SESSION_PREFIXES):
        return False
    return bool(name) and name not in NATIVE_NOTIFY_PLATFORMS
