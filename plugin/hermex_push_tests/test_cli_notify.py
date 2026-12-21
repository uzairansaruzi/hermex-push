"""Terminal (CLI) turns follow ``notify_cli``, which defaults to off; Hermex chats, webui and
cron/kanban keep their own behavior. The fixture is the hook kwargs of a real CLI turn."""

import copy
import json
import logging
import sys
import types
from pathlib import Path

import pytest
import yaml

from hermex_push.hooks import HermexPush, automation_mode
from hermex_push.privacy import unseal
from hermex_push.sources import AUTOMATION_MODES, should_notify

FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "cli_turn_hooks.json").read_text(encoding="utf-8"))
CLI_SESSION = FIXTURE["pre_llm_call"]["session_id"]
HERMEX_SESSION = "local-f3d379e4f35f968b3e254bd0d85aa26da8edce6977c87b31d71a4a0f1dc3e7cc"


def use_settings(monkeypatch, settings):
    """The host's hermex-push settings, as ``automation_mode`` reads them."""
    config = types.ModuleType("hermes_cli.config")
    config.load_config_readonly = lambda: {"plugins": {"entries": {"hermex-push": {"settings": settings}}}}
    monkeypatch.setitem(sys.modules, "hermes_cli", types.ModuleType("hermes_cli"))
    monkeypatch.setitem(sys.modules, "hermes_cli.config", config)


@pytest.fixture
def make_push(keys, sender, monkeypatch):
    def make(**settings):
        use_settings(monkeypatch, settings)
        return HermexPush(profile="work", sender=sender, keys_loader=lambda: keys,
                          relay_url=lambda: "https://relay.test/", now=lambda: 1000.0,
                          schedule=lambda delay, fn: None, bot_name=lambda: "Inbox Triage")
    return make


def replay(push, session_id=None, platform=None, failed=False):
    """The fixture's three hooks, optionally as another session/platform or as a failed turn."""
    hooks = copy.deepcopy(FIXTURE)
    for kwargs in hooks.values():
        if session_id:
            kwargs["session_id"] = kwargs["task_id"] = session_id
        if platform:
            kwargs["platform"] = platform
    if failed:
        hooks["on_session_end"].update(completed=False, failed=True, turn_exit_reason="max_iterations")
    push.pre_llm_call(**hooks["pre_llm_call"])
    if not failed:
        push.post_llm_call(**hooks["post_llm_call"])
    push.on_session_end(**hooks["on_session_end"])


def kinds(sender):
    return [e["kind"] for _, e in sender.events]


def suppressed(caplog):
    return [r.getMessage() for r in caplog.records if "suppressed" in r.getMessage()]


def test_a_cli_turn_pushes_nothing_by_default_and_says_so(make_push, sender, caplog):
    caplog.set_level(logging.INFO, logger="hermex_push")
    replay(make_push())
    assert sender.events == []  # no reply, no progress
    assert suppressed(caplog) == [
        f"hermex-push: suppressed reply for session {CLI_SESSION} platform='cli' notify_cli=off"]
    logged = caplog.text
    assert FIXTURE["pre_llm_call"]["user_message"] not in logged
    assert FIXTURE["post_llm_call"]["assistant_response"] not in logged


def test_cli_errors_pushes_only_failures(make_push, sender):
    push = make_push(notify_cli="errors")
    replay(push)
    assert sender.events == []
    replay(push, failed=True)
    assert kinds(sender) == ["turn_error"]


def test_cli_all_pushes_the_reply(make_push, sender, keys):
    replay(make_push(notify_cli="all"))
    replies = [e for _, e in sender.events if e["kind"] == "reply"]
    assert len(replies) == 1 and replies[0]["source"] == "other"
    inner = unseal(replies[0]["sealed"], preview_key=keys.preview_key, install_key=keys.install_key)
    assert inner["body"] == FIXTURE["post_llm_call"]["assistant_response"]


def test_cli_off_drops_approvals_and_questions(make_push, sender, caplog):
    caplog.set_level(logging.INFO, logger="hermex_push")
    push = make_push()
    push.pre_llm_call(**FIXTURE["pre_llm_call"])
    push.pre_approval_request(command="rm -rf build", description="clean", session_id=CLI_SESSION,
                              surface="cli", request_id="r1")
    push.pre_tool_call(tool_name="clarify", args={"question": "Vilken gren?"}, session_id=CLI_SESSION,
                       tool_call_id="c1")
    assert sender.events == []
    assert suppressed(caplog) == [
        f"hermex-push: suppressed {kind} for session {CLI_SESSION} platform='cli' notify_cli=off"
        for kind in ("approval", "clarify")]


def test_a_subagent_of_a_cli_session_inherits_off(make_push, sender):
    push = make_push()
    push.pre_llm_call(**FIXTURE["pre_llm_call"])
    push.subagent_start(child_session_id="child-1", parent_session_id=CLI_SESSION)
    replay(push, session_id="child-1", platform="subagent")
    replay(push, session_id="child-1", platform="subagent", failed=True)
    assert sender.events == []


@pytest.mark.parametrize("platform", ["desktop", "gui"])
def test_hermex_chats_still_push_sealed_replies(make_push, sender, keys, caplog, platform):
    caplog.set_level(logging.INFO, logger="hermex_push")
    replay(make_push(notify_cli="off"), session_id=HERMEX_SESSION, platform=platform)
    replies = [e for _, e in sender.events if e["kind"] == "reply"]
    assert len(replies) == 1 and replies[0]["source"] == "bot"
    assert replies[0]["sealed"] is not None
    inner = unseal(replies[0]["sealed"], preview_key=keys.preview_key, install_key=keys.install_key)
    assert inner["title"] == "Inbox Triage"
    assert inner["body"] == FIXTURE["post_llm_call"]["assistant_response"]
    assert any(e["kind"] == "progress" for _, e in sender.events)
    assert suppressed(caplog) == []


@pytest.mark.parametrize("platform", ["cron", "kanban"])
@pytest.mark.parametrize("cli", ["off", "all"])
def test_cron_and_kanban_keep_errors_whatever_notify_cli_says(make_push, sender, platform, cli):
    push = make_push(notify_cli=cli)
    replay(push, session_id="local-job", platform=platform)
    assert sender.events == []
    replay(push, session_id="local-job", platform=platform, failed=True)
    assert kinds(sender) == ["turn_error"]


@pytest.mark.parametrize("stored, mode", [
    ({}, "off"), ({"notify_cli": False}, "off"), ({"notify_cli": "loud"}, "off"),
    ({"notify_cli": "Errors"}, "errors"), ({"notify_cli": "all"}, "all"),
])
def test_automation_mode_defaults_cli_to_off(monkeypatch, stored, mode):
    use_settings(monkeypatch, stored)
    assert automation_mode("cli") == mode
    assert automation_mode("cron") == "errors"


def test_an_unreadable_config_falls_back_to_each_platforms_default(monkeypatch):
    config = types.ModuleType("hermes_cli.config")

    def broken():
        raise OSError("unreadable")
    config.load_config_readonly = broken
    monkeypatch.setitem(sys.modules, "hermes_cli", types.ModuleType("hermes_cli"))
    monkeypatch.setitem(sys.modules, "hermes_cli.config", config)
    assert automation_mode("cli") == "off"
    assert automation_mode("kanban") == "errors"


def test_should_notify_without_a_mode_uses_the_platform_default():
    assert not should_notify("s1", "cli", "reply")
    assert not should_notify("s1", "cli", "turn_error")
    assert not should_notify("s1", "cli")
    assert should_notify("s1", "cron", "turn_error")
    assert should_notify("s1", "cli", "turn_error", "errors")


def test_the_manifest_offers_notify_cli_defaulting_to_off():
    manifest = yaml.safe_load((Path(__file__).resolve().parents[1] / "plugin.yaml").read_text())
    setting = manifest["config_schema"]["notify_cli"]
    assert tuple(setting["choices"]) == AUTOMATION_MODES
    assert setting["default"] == "off" and setting["type"] == "str"
    assert setting["label"] == "Terminal (CLI) notifications"
