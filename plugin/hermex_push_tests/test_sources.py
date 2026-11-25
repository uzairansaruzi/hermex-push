import pytest

from hermex_push.sources import coarse_source, should_notify


@pytest.mark.parametrize("platform,expected", [
    ("ios", "bot"), ("desktop", "bot"), ("tui", "bot"), ("bot_room", "other"), ("webui", "webui"), ("cli", "other"), ("", "other"), (None, "other"),
])
def test_coarse_source(platform, expected):
    assert coarse_source(platform) == expected


def test_native_notifying_platforms_and_automation_sessions_are_skipped():
    assert should_notify("s1", "desktop")
    assert should_notify("s1", "webui")
    assert not should_notify("s1", "")  # unknown platform fails closed
    assert not should_notify("s1", "telegram")
    assert not should_notify("cron_job_1", "desktop")
    assert not should_notify("kanban_task", "desktop")
    assert not should_notify("", "desktop")


def test_automation_platforms_skip_replies_but_keep_failures():
    # Hermes 0.22+ cron/kanban sessions: id is "local-<hash>", the platform names the automation.
    assert not should_notify("local-1f7a8d60", "cron")  # progress calls omit the kind
    assert not should_notify("local-1f7a8d60", "cron", "reply")
    assert not should_notify("local-1f7a8d60", "cron", "clarify")
    assert not should_notify("local-1f7a8d60", "cron", "approval")
    assert should_notify("local-1f7a8d60", "cron", "turn_error")
    assert not should_notify("local-1f7a8d60", "kanban", "reply")
    assert should_notify("local-1f7a8d60", "kanban", "turn_error")
    # Old-style ids stay skipped on interactive platforms, whatever the kind.
    assert not should_notify("cron_job_1", "desktop", "reply")
    assert not should_notify("kanban_task", "desktop", "turn_error")
    # Interactive sessions are unaffected by the kind argument.
    assert should_notify("s1", "desktop", "reply")
    assert should_notify("s1", "webui", "turn_error")


# notify_cron mode matrix. Red/green legend (see test_hooks.py): the mode-parametrized cells
# are SIGNATURE-RED on base (new kwarg); test_the_default_mode_is_todays_gate is a
# REGRESSION-GUARD, green before and after by design.
MODES = ("off", "errors", "all")
KINDS = (None, "reply", "turn_error", "clarify", "approval")


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("platform", ("cron", "kanban"))
def test_automation_matrix_follows_the_mode(mode, kind, platform):
    expected = {"off": False, "errors": kind == "turn_error", "all": True}[mode]
    assert should_notify("local-1f7a8d60", platform, kind, notify_automation=mode) is expected


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("platform", ("desktop", "telegram", "", None, "mystery"))
def test_legacy_prefixes_stay_skipped_in_every_mode(mode, kind, platform):
    # 0.7.3's invariant: the id-prefix fallback never pushes, whatever the mode or platform —
    # including native-notify platforms (no double notification) and unknown ones (fail closed).
    assert not should_notify("cron_job_1", platform, kind, notify_automation=mode)
    assert not should_notify("kanban_task", platform, kind, notify_automation=mode)


@pytest.mark.parametrize("mode", MODES)
def test_empty_session_id_never_notifies_in_any_mode(mode):
    assert not should_notify("", "cron", "reply", notify_automation=mode)


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("kind", KINDS)
def test_unnamed_platform_fails_closed_in_every_mode(mode, kind):
    # Fail closed means no platform named yet (''/None); a non-empty unknown name is pushed
    # by design (the native list is the exclusion), exactly as in 0.7.3.
    for platform in ("", None):
        assert not should_notify("s1", platform, kind, notify_automation=mode)


@pytest.mark.parametrize("mode", MODES)
def test_interactive_platforms_ignore_the_mode(mode):
    assert should_notify("s1", "desktop", "reply", notify_automation=mode)
    assert should_notify("s1", "webui", None, notify_automation=mode)
    assert not should_notify("s1", "telegram", "reply", notify_automation=mode)


@pytest.mark.parametrize("kind", KINDS)
def test_unknown_mode_fails_closed_at_the_pure_gate(kind):
    # The reader normalizes invalid stored values to errors; the gate itself never opens on one.
    assert not should_notify("local-1f7a8d60", "cron", kind, notify_automation="bogus")


def test_legacy_id_on_an_automation_platform_uses_the_platform_branch():
    assert should_notify("cron_job_1", "cron", "reply", notify_automation="all")
    assert not should_notify("cron_job_1", "cron", "reply", notify_automation="errors")
    assert should_notify("cron_job_1", "cron", "turn_error", notify_automation="errors")


def test_the_default_mode_is_todays_gate():
    # REGRESSION-GUARD: the protected 0.7.3 assertions, restated without the kwarg — zero
    # change on upgrade. The one new source test green on base, by design.
    assert not should_notify("local-1f7a8d60", "cron")
    assert not should_notify("local-1f7a8d60", "cron", "reply")
    assert should_notify("local-1f7a8d60", "cron", "turn_error")
    assert not should_notify("cron_job_1", "desktop", "reply")
    assert not should_notify("kanban_task", "desktop", "turn_error")


@pytest.mark.parametrize("mode", MODES)
def test_a_non_empty_unknown_platform_is_pushed_in_every_mode(mode):
    # REGRESSION-GUARD: fail closed means no platform named yet; a non-empty name outside the
    # native list is pushed by design, exactly as in 0.7.3.
    assert should_notify("s1", "mystery", "reply", notify_automation=mode)
