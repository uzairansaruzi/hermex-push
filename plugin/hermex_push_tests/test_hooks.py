import sys
import types

import pytest

from hermex_push.hooks import HermexPush, bot_name_for, MAX_TRACKED_SESSIONS
from hermex_push.privacy import unseal


@pytest.fixture
def push(keys, sender):
    clock = {"now": 1000.0}
    p = HermexPush(profile="work", sender=sender, keys_loader=lambda: keys, relay_url=lambda: "https://relay.test/",
                   now=lambda: clock["now"], schedule=lambda delay, fn: None, bot_name=lambda: "Inbox Triage")
    p.clock = clock
    return p


def notifications(sender):
    return [e for _, e in sender.events if e["kind"] != "progress"]


def run_turn(push, session_id="sess-1", platform="desktop", reply="Done.", **end):
    push.pre_llm_call(session_id=session_id, platform=platform, user_message="do it")
    if reply is not None:
        push.post_llm_call(session_id=session_id, user_message="do it", assistant_response=reply, platform=platform)
    push.on_session_end(session_id=session_id, completed=reply is not None, interrupted=False, failed=False,
                        turn_id="turn-1", platform=platform, **end)


def test_one_sealed_reply_per_completed_turn(push, sender, keys):
    run_turn(push)
    events = notifications(sender)
    assert len(events) == 1
    url, event = sender.events[-1]
    assert url == "https://relay.test/installs/" + keys.install_key + "/notify"
    assert event["kind"] == "reply" and event["source"] == "bot" and event["is_subagent"] is False
    assert "Done" not in str(event)
    inner = unseal(event["sealed"], preview_key=keys.preview_key, install_key=keys.install_key)
    assert inner == {"title": "Inbox Triage", "subtitle": "do it", "body": "Done.", "profile": "work",
                     "request_id": "", "bot_name": "Inbox Triage"}
    # Progress: turn start and turn end were status changes, so both went through.
    assert [e["status"] for _, e in sender.events if e["kind"] == "progress"] == ["running", "done"]


def reply_bodies(sender, keys):
    return [unseal(e["sealed"], preview_key=keys.preview_key, install_key=keys.install_key)["body"]
            for e in notifications(sender)]


@pytest.mark.parametrize("reply", ["[SILENT]", " NO_REPLY. "])
def test_a_reply_marked_silent_sends_no_reply_but_still_ends_the_activity(push, sender, reply):
    run_turn(push, reply=reply)
    assert notifications(sender) == []
    assert [e["status"] for _, e in sender.events if e["kind"] == "progress"] == ["running", "done"]


@pytest.mark.parametrize(("reply", "body"), [
    ("Here is the answer.\n\n[SILENT]", "Here is the answer."),
    ("I stayed SILENT because nothing changed.", "I stayed SILENT because nothing changed."),
])
def test_a_reply_loses_only_a_closing_silence_marker(push, sender, keys, reply, body):
    run_turn(push, reply=reply)
    assert reply_bodies(sender, keys) == [body]


def test_webui_turns_carry_the_webui_source(push, sender):
    run_turn(push, platform="webui")
    assert notifications(sender)[0]["source"] == "webui"


def test_interrupted_teardown_sends_nothing(push, sender):
    push.pre_llm_call(session_id="s", platform="desktop")
    push.post_llm_call(session_id="s", user_message="q", assistant_response="partial", platform="desktop")
    push.on_session_end(session_id="s", completed=False, interrupted=True, platform="tui")
    assert notifications(sender) == []
    assert [e["status"] for _, e in sender.events] == ["running", "done"]


def test_failed_turn_sends_turn_error(push, sender, keys):
    push.pre_llm_call(session_id="s", platform="desktop")
    push.on_session_end(session_id="s", completed=False, interrupted=False, failed=True, turn_id="t",
                        turn_exit_reason="max_iterations", platform="desktop")
    event = notifications(sender)[0]
    assert event["kind"] == "turn_error"
    assert unseal(event["sealed"], preview_key=keys.preview_key, install_key=keys.install_key)["body"] == "max_iterations"
    assert [e["status"] for _, e in sender.events if e["kind"] == "progress"][-1] == "failed"


def test_native_platform_sessions_are_skipped(push, sender):
    run_turn(push, platform="telegram")
    assert sender.events == []


def test_cron_turns_push_nothing(push, sender):
    # Hermes 0.22+ cron session: id is "local-<hash>", platform is "cron".
    run_turn(push, session_id="local-1f7a8d60", platform="cron")
    assert sender.events == []


def test_failed_cron_turn_still_pushes_turn_error(push, sender, keys):
    push.pre_llm_call(session_id="local-1f7a8d60", platform="cron")
    push.on_session_end(session_id="local-1f7a8d60", completed=False, interrupted=False, failed=True,
                        turn_id="t", turn_exit_reason="probe failed", platform="cron")
    events = notifications(sender)
    assert len(events) == 1 and events[0]["kind"] == "turn_error"
    inner = unseal(events[0]["sealed"], preview_key=keys.preview_key, install_key=keys.install_key)
    assert inner["body"] == "probe failed"
    # Progress stays suppressed on automation sessions, even when the turn fails.
    assert [e for _, e in sender.events if e["kind"] == "progress"] == []


def test_clarify_and_approval_push_and_mark_waiting(push, sender, keys):
    push.pre_llm_call(session_id="s", platform="desktop")
    push.pre_tool_call(tool_name="clarify", args={"questions": [{"question": "Which branch?", "choices": ["main", "dev"]}]},
                       session_id="s", tool_call_id="call-1")
    push.pre_approval_request(command="rm -rf build", description="Delete build dir", session_id="s", session_key="s",
                              surface="cli", request_id="req-1")
    kinds = [e["kind"] for e in notifications(sender)]
    assert kinds == ["clarify", "approval"]
    clarify, approval = notifications(sender)
    assert unseal(clarify["sealed"], preview_key=keys.preview_key, install_key=keys.install_key)["body"] == "Which branch?"
    inner = unseal(approval["sealed"], preview_key=keys.preview_key, install_key=keys.install_key)
    assert inner["body"] == "rm -rf build" and inner["request_id"] == "req-1"
    assert "rm -rf" not in str(approval)
    assert [e["status"] for _, e in sender.events if e["kind"] == "progress"] == ["running", "waiting"]
    push.post_approval_response(session_id="s", session_key="s", choice="once")
    assert [e["status"] for _, e in sender.events if e["kind"] == "progress"][-1] == "running"


def test_questions_are_flattened_but_approval_commands_stay_verbatim(push, sender, keys):
    command = "rm -rf __pycache__ && find . -name '*.md' -o -name '*.txt'"
    push.pre_llm_call(session_id="s", platform="desktop")
    push.pre_tool_call(tool_name="clarify", args={"question": "Deploy **now**?"}, session_id="s", tool_call_id="c")
    push.pre_approval_request(command=command, description="", session_id="s", surface="cli", request_id="r")
    clarify, approval = (unseal(e["sealed"], preview_key=keys.preview_key, install_key=keys.install_key)
                         for e in notifications(sender))
    assert clarify["body"] == "Deploy now?" and approval["body"] == command


def test_clarify_question_shapes():
    from hermex_push.hooks import clarify_question
    assert clarify_question({"questions": [{"question": "A?"}, {"question": "B?"}]}) == "A? (+1 more)"
    assert clarify_question({"question": "Legacy?"}) == "Legacy?"
    assert clarify_question({}) == "The agent has a question for you."


def test_unknown_platform_gets_nothing_and_session_keys_never_go_out_raw(push, sender, keys):
    push.pre_approval_request(command="ls", description="", session_key="default:whatsapp:dm:15551234567@c.us",
                              surface="cli")
    assert sender.events == []  # platform never seen: fail closed
    push.pre_llm_call(session_id="known", platform="desktop")
    push.pre_approval_request(command="ls", description="", session_id="known",
                              session_key="default:whatsapp:dm:15551234567@c.us", surface="cli")
    assert [e["kind"] for e in notifications(sender)] == ["approval"]
    assert "15551234567" not in str(sender.events)


def test_multimodal_user_message_still_pushes(push, sender, keys):
    parts = [{"type": "text", "text": "what is this"}, {"type": "image_url", "image_url": {"url": "data:..."}}]
    push.pre_llm_call(session_id="s", platform="desktop")
    push.post_llm_call(session_id="s", user_message=parts, assistant_response="A cat.", platform="desktop")
    push.on_session_end(session_id="s", completed=True, interrupted=False, turn_id="t", platform="desktop")
    event = notifications(sender)[0]
    inner = unseal(event["sealed"], preview_key=keys.preview_key, install_key=keys.install_key)
    assert inner["subtitle"] == "what is this" and inner["body"] == "A cat."


def test_seal_failure_sends_a_content_free_event(keys, sender, monkeypatch):
    import hermex_push.payload as payload
    monkeypatch.setattr(payload, "seal", lambda *a, **k: None)
    p = HermexPush(sender=sender, keys_loader=lambda: keys, relay_url=lambda: "https://r", schedule=lambda d, f: None)
    run_turn(p, reply="SECRET-REPLY-8f3a")
    event = notifications(sender)[0]
    assert event["sealed"] is None and "SECRET-REPLY-8f3a" not in str(sender.events)


def test_no_event_of_any_kind_carries_plaintext(push, sender):
    import json
    marker = "zq9v-marker-7f2e1c"
    push.pre_llm_call(session_id="s", platform="desktop", user_message=marker)
    push.pre_tool_call(tool_name="terminal", args={"command": marker}, session_id="s", tool_call_id="c1")
    push.post_tool_call(tool_name="terminal", result=marker, session_id="s")
    push.pre_tool_call(tool_name="clarify", args={"questions": [{"question": marker}]}, session_id="s", tool_call_id="c2")
    push.pre_approval_request(command=marker, description=marker, session_id="s", surface="cli", request_id="r")
    push.post_llm_call(session_id="s", user_message=marker, assistant_response=marker, platform="desktop")
    push.on_session_end(session_id="s", completed=True, interrupted=False, turn_id="t", platform="desktop")
    push.clock["now"] += 5
    push.flush_progress()
    assert len(sender.events) >= 6
    relayed = json.dumps([e for _, e in sender.events])
    assert marker not in relayed and "Inbox Triage" not in relayed


def test_every_banner_names_the_bot(push, sender, keys):
    push.pre_llm_call(session_id="s", platform="desktop")
    push.pre_approval_request(command="ls", description="", session_id="s", surface="cli", request_id="r")
    push.pre_tool_call(tool_name="clarify", args={"question": "Which?"}, session_id="s", tool_call_id="c")
    push.on_session_end(session_id="s", completed=False, interrupted=False, failed=True, turn_id="t1",
                        platform="desktop")
    run_turn(push, session_id="s")
    sealed = {e["kind"]: unseal(e["sealed"], preview_key=keys.preview_key, install_key=keys.install_key)
              for e in notifications(sender)}
    assert {kind: (inner["title"], inner["bot_name"]) for kind, inner in sealed.items()} == {
        "approval": ("Inbox Triage · Approval needed", "Inbox Triage"),
        "clarify": ("Inbox Triage · Question", "Inbox Triage"),
        "turn_error": ("Inbox Triage · Turn failed", "Inbox Triage"),
        "reply": ("Inbox Triage", "Inbox Triage"),
    }


def test_bot_name_follows_the_roster_chain(monkeypatch, tmp_path):
    """Desktop title, then display_name, then the slug, and "Hermes" for the default Profile."""
    metas = {
        "inbox": {"bot_title": "Inbox Triage", "display_name": "Inbox"},
        "ops": {"bot_title": "", "display_name": "Ops Desk"},
        "bare": {"bot_title": "", "display_name": ""},
        "default": {"bot_title": "", "display_name": ""},
    }
    profiles = types.ModuleType("hermes_cli.profiles")
    profiles.get_profile_dir = lambda name: tmp_path / name
    profiles.read_profile_meta = lambda profile_dir: metas[profile_dir.name]
    monkeypatch.setitem(sys.modules, "hermes_cli", types.ModuleType("hermes_cli"))
    monkeypatch.setitem(sys.modules, "hermes_cli.profiles", profiles)
    assert [bot_name_for(p) for p in ("inbox", "ops", "bare", "")] == ["Inbox Triage", "Ops Desk", "bare", "Hermes"]
    metas["default"] = {"bot_title": "", "display_name": "Main"}
    assert bot_name_for("") == "Main"
    # A host without the helpers, or one whose read fails, falls back to the slug.
    profiles.read_profile_meta = lambda profile_dir: 1 / 0
    assert [bot_name_for(p) for p in ("inbox", "")] == ["inbox", "Hermes"]


def test_default_profile_titles_as_hermes(keys, sender):
    p = HermexPush(profile="default", sender=sender, keys_loader=lambda: keys, relay_url=lambda: "https://r",
                   schedule=lambda d, f: None)
    run_turn(p)
    inner = unseal(notifications(sender)[0]["sealed"], preview_key=keys.preview_key, install_key=keys.install_key)
    assert inner["title"] == "Hermes" and inner["bot_name"] == "Hermes" and inner["profile"] == ""


def test_scheduler_failure_does_not_wedge_flushing(keys, sender):
    calls = {"n": 0}

    def schedule(delay, fn):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("no loop")
    p = HermexPush(sender=sender, keys_loader=lambda: keys, relay_url=lambda: "https://r", schedule=schedule)
    p.pre_llm_call(session_id="s", platform="desktop")
    p.pre_tool_call(tool_name="terminal", args={}, session_id="s")  # held; scheduling fails
    p.post_tool_call(tool_name="terminal", session_id="s")  # held again; scheduling retried
    assert calls["n"] == 2


def test_close_stops_the_relay_thread():
    from hermex_push.relay import RelaySender
    sender = RelaySender(post=lambda u, b: (200, "accepted"))
    p = HermexPush(sender=sender, keys_loader=lambda: None, relay_url=lambda: "", schedule=lambda d, f: None)
    sender.enqueue("https://r/installs/k/notify", {"kind": "reply"})
    sender.wait_idle()
    p.close()
    assert not sender._thread.is_alive()


def test_smart_approvals_do_not_push(push, sender):
    push.pre_approval_request(command="ls", description="", session_key="s", surface="smart")
    assert sender.events == []


def test_subagent_sessions_are_flagged(push, sender):
    push.subagent_start(parent_session_id="p", child_session_id="child-1")
    run_turn(push, session_id="child-1")
    assert notifications(sender)[0]["is_subagent"] is True


def test_routine_tool_progress_is_coalesced_then_flushed(keys, sender):
    clock, delays = {"now": 1000.0}, []
    push = HermexPush(sender=sender, keys_loader=lambda: keys, relay_url=lambda: "https://r",
                      now=lambda: clock["now"], schedule=lambda delay, fn: delays.append(delay))
    push.pre_llm_call(session_id="s", platform="desktop")
    clock["now"] += 3
    push.pre_tool_call(tool_name="terminal", args={"command": "secret"}, session_id="s")
    push.post_tool_call(tool_name="terminal", session_id="s")
    assert len(sender.events) == 1  # only the turn start went through
    assert delays == [2.0]  # one flush, when the turn start's five-second hold ends
    clock["now"] += 2
    push.flush_progress()
    assert len(sender.events) == 2
    last = sender.events[-1][1]
    assert last["tool_calls"] == 1 and "secret" not in str(last)


def test_nothing_is_sent_without_a_relay_url_or_keys(keys, sender):
    p = HermexPush(sender=sender, keys_loader=lambda: keys, relay_url=lambda: "", schedule=lambda d, f: None)
    run_turn(p)
    assert sender.events == []

    def broken():
        raise OSError("no home")
    p = HermexPush(sender=sender, keys_loader=broken, relay_url=lambda: "https://r", schedule=lambda d, f: None)
    run_turn(p)
    assert sender.events == []


def test_profile_without_its_own_relay_url_inherits_the_root_dotenv(hermes_home, monkeypatch):
    from hermex_push.hooks import relay_url_from_env
    (hermes_home / ".env").write_text("OTHER=1\nHERMEX_PUSH_RELAY_URL=https://root.test/\n")
    profile = hermes_home / "profiles" / "dev"
    profile.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(profile))
    assert relay_url_from_env() == "https://root.test/"
    monkeypatch.setenv("HERMEX_PUSH_RELAY_URL", "https://env.test")
    assert relay_url_from_env() == "https://env.test"


def test_relay_url_from_env_refuses_cleartext_to_remote_hosts(monkeypatch):
    from hermex_push.hooks import relay_url_from_env
    monkeypatch.setenv("HERMEX_PUSH_RELAY_URL", "http://relay.example")
    assert relay_url_from_env() == ""
    monkeypatch.setenv("HERMEX_PUSH_RELAY_URL", "https://relay.example")
    assert relay_url_from_env() == "https://relay.example"


def test_a_session_whose_hold_ends_first_is_not_kept_waiting_by_another(keys, sender):
    clock, delays = {"now": 1000.0}, []
    push = HermexPush(sender=sender, keys_loader=lambda: keys, relay_url=lambda: "https://r",
                      now=lambda: clock["now"], schedule=lambda delay, fn: delays.append(delay))
    push.pre_llm_call(session_id="b", platform="desktop")
    clock["now"] = 1002.0
    push.pre_llm_call(session_id="a", platform="desktop")
    clock["now"] = 1003.0
    push.pre_tool_call(tool_name="terminal", session_id="a")  # held until 1007
    clock["now"] = 1003.5
    push.pre_tool_call(tool_name="terminal", session_id="b")  # held until 1005
    assert delays == [4.0, 1.5]
    clock["now"] = 1005.0
    push.flush_progress()
    assert [e["session_id"] for _, e in sender.events] == ["b", "a", "b"]
    assert delays == [4.0, 1.5, 2.0]  # re-armed for a's hold


def test_an_unwatched_turn_sends_routine_progress_once_a_minute_after_the_grace(keys, sender):
    clock = {"now": 1000.0}
    push = HermexPush(sender=sender, keys_loader=lambda: keys, relay_url=lambda: "https://r",
                      now=lambda: clock["now"], schedule=lambda delay, fn: None)
    sender.result = "no_activity"  # no phone shows a Live Activity for this session
    push.pre_llm_call(session_id="s", platform="cli")
    for second in range(1, 170):  # a tool boundary every second
        clock["now"] = 1000.0 + second
        push.pre_tool_call(tool_name="terminal", session_id="s")
    push.pre_approval_request(command="ls", description="", session_id="s", surface="cli", request_id="r")
    progress = [(e["sent_at"] - 1000, e["status"]) for _, e in sender.events if e["kind"] == "progress"]
    # Five-second cadence through the 30 s grace, then one routine update a minute; waiting goes out at once.
    assert progress == [(t, "running") for t in (0, 5, 10, 15, 20, 25, 30, 90, 150)] + [(169, "waiting")]
    assert [e["kind"] for e in notifications(sender)] == ["approval"]


def test_a_status_change_probes_and_a_watched_answer_restores_the_cadence(keys, sender):
    clock = {"now": 1000.0}
    push = HermexPush(sender=sender, keys_loader=lambda: keys, relay_url=lambda: "https://r",
                      now=lambda: clock["now"], schedule=lambda delay, fn: None)
    sender.result = "no_activity"
    push.pre_llm_call(session_id="s", platform="desktop")
    clock["now"] = 1030.0
    push.pre_tool_call(tool_name="terminal", session_id="s")  # quiet until 1090
    clock["now"] = 1040.0
    push.pre_tool_call(tool_name="read_file", session_id="s")  # held
    sender.result = "accepted"  # the phone has registered its activity
    clock["now"] = 1041.0
    push.pre_approval_request(command="ls", description="", session_id="s", surface="cli", request_id="r")
    clock["now"] = 1042.0
    push.post_approval_response(session_id="s")
    clock["now"] = 1047.0
    push.pre_tool_call(tool_name="search", session_id="s")  # five seconds after the last send
    progress = [(e["sent_at"] - 1000, e["status"]) for _, e in sender.events if e["kind"] == "progress"]
    assert progress == [(0, "running"), (30, "running"), (41, "waiting"), (42, "running"), (47, "running")]


# -- notify_cron: off | errors | all ---------------------------------------------------------
#
# Red/green legend (plan §4; the owner renamed a #37 test that passed without the feature):
# - BEHAVIOR-RED: fails on clean 0.7.3 for the behavioral reason. The config-driven trio below
#   needs no new kwarg, so it runs in the clean venv and fails because 0.7.3 ignores the config.
# - SIGNATURE-RED: fails on clean 0.7.3 only because the notify_cron/notify_automation kwarg is
#   new (TypeError); behavioral proof lives in the config-driven trio and the paired controls.
# - REGRESSION-GUARD: green before and after by design (default-mode and interactive cells).


@pytest.fixture
def push_with(keys, sender):
    """A push whose notify_cron resolver returns ``mode``; None exercises the unset default."""
    def _make(mode):
        clock = {"now": 1000.0}
        p = HermexPush(profile="work", sender=sender, keys_loader=lambda: keys,
                       relay_url=lambda: "https://relay.test/", notify_automation=lambda platform: mode,
                       now=lambda: clock["now"], schedule=lambda delay, fn: None,
                       bot_name=lambda: "Inbox Triage")
        p.clock = clock
        return p
    return _make


def test_all_mode_cron_turn_pushes_reply_and_progress(push_with, sender, keys):
    push = push_with("all")
    run_turn(push, session_id="local-1f7a8d60", platform="cron")
    events = notifications(sender)
    assert len(events) == 1 and events[0]["kind"] == "reply"
    inner = unseal(events[0]["sealed"], preview_key=keys.preview_key, install_key=keys.install_key)
    assert inner["body"] == "Done."
    assert [e["status"] for _, e in sender.events if e["kind"] == "progress"] == ["running", "done"]


@pytest.mark.parametrize(("reply", "expected"), [("Done.", 1), ("[SILENT]", 0), (" NO_REPLY. ", 0)])
def test_all_mode_silent_cron_replies_push_nothing_but_normal_ones_do(push_with, sender, reply, expected):
    # The positive control makes the silent cells discriminating: on clean 0.7.3 every cell
    # emits zero, so the silent cells alone would pass without the feature (the #37 precedent).
    push = push_with("all")
    run_turn(push, session_id="local-1f7a8d60", platform="cron", reply=reply)
    assert len(notifications(sender)) == expected
    # Progress is not silence-gated: even a silent turn ends its Live Activity.
    assert [e["status"] for _, e in sender.events if e["kind"] == "progress"] == ["running", "done"]


def test_off_mode_failed_cron_turn_pushes_nothing(push_with, sender):
    push = push_with("off")
    push.pre_llm_call(session_id="local-1f7a8d60", platform="cron")
    push.on_session_end(session_id="local-1f7a8d60", completed=False, interrupted=False, failed=True,
                        turn_id="t", turn_exit_reason="probe failed", platform="cron")
    assert sender.events == []


def test_off_mode_cron_turn_pushes_nothing_at_all(push_with, sender):
    push = push_with("off")
    run_turn(push, session_id="local-1f7a8d60", platform="cron")
    assert sender.events == []


def test_unset_knob_keeps_todays_default(push_with, sender):
    push = push_with(None)
    run_turn(push, session_id="local-aaa", platform="cron")
    assert sender.events == []
    push.pre_llm_call(session_id="local-bbb", platform="cron")
    push.on_session_end(session_id="local-bbb", completed=False, interrupted=False, failed=True,
                        turn_id="t", turn_exit_reason="boom", platform="cron")
    assert [e["kind"] for e in notifications(sender)] == ["turn_error"]


def _push_modes(keys, sender, cron, kanban):
    """A push whose umbrella resolver returns each platform's own knob independently."""
    modes = {"cron": cron, "kanban": kanban}
    return HermexPush(sender=sender, keys_loader=lambda: keys, relay_url=lambda: "https://r",
                      notify_automation=lambda platform: modes.get(platform),
                      schedule=lambda d, f: None)


@pytest.mark.parametrize(("cron", "kanban", "platform", "expected"), [
    ("all", "off", "cron", 1),     # cron opted in, kanban silenced
    ("all", "off", "kanban", 0),
    ("off", "all", "cron", 0),     # the mirror: kanban opted in, cron silenced
    ("off", "all", "kanban", 1),
    ("all", "all", "cron", 1),
    ("off", "off", "kanban", 0),
    ("errors", "all", "cron", 0),  # cron keeps failures only; a success is dropped
    ("errors", "all", "kanban", 1),
])
def test_cron_and_kanban_knobs_are_independent(keys, sender, cron, kanban, platform, expected):
    # SIGNATURE-RED on base (no notify_automation kwarg). Each platform reads its OWN knob:
    # enabling one never enables the other, the whole point of the split.
    push = _push_modes(keys, sender, cron, kanban)
    run_turn(push, session_id="local-auto", platform=platform)
    assert len(notifications(sender)) == expected


@pytest.mark.parametrize(("kanban", "expected"), [("off", 0), ("all", 1)])
def test_kanban_child_inherits_the_kanban_knob_not_cron(keys, sender, kanban, expected):
    # cron is explicitly all, yet a kanban worker's child gates under notify_kanban alone.
    push = _push_modes(keys, sender, "all", kanban)
    push.pre_llm_call(session_id="kparent", platform="kanban")
    push.subagent_start(parent_session_id="kparent", child_session_id="kchild")
    run_turn(push, session_id="kchild", platform="subagent")
    assert len(notifications(sender)) == expected


@pytest.mark.parametrize(("cron", "kanban", "expected"), [
    ("off", "all", 0),   # unknown lineage: the restrictive off wins across both knobs
    ("all", "off", 0),   # off via KANBAN must silence even though cron is all (marker re-combines)
    ("all", "all", 1),   # both opted in: no off marker, unknown lineage keeps the subagent push
    ("errors", "all", 1),  # fail-closed engages only on explicit OFF (reviewed boundary); an
                           # explicit-errors orphan is not gated as automation, so it still pushes
])
def test_orphan_unknown_lineage_combines_both_knobs_fail_closed(keys, sender, cron, kanban, expected):
    # Parent never tracked (evicted before spawn): lineage unknown, so the child reads BOTH
    # knobs. An explicit off anywhere fails closed (silences); errors/all keep today's push.
    push = _push_modes(keys, sender, cron, kanban)
    push.subagent_start(parent_session_id="ghost", child_session_id="orphan")
    run_turn(push, session_id="orphan", platform="subagent")
    assert len(notifications(sender)) == expected


def test_orphan_both_unset_keeps_failure_passthrough(keys, sender):
    push = _push_modes(keys, sender, None, None)
    push.subagent_start(parent_session_id="ghost", child_session_id="orphan")
    push.pre_llm_call(session_id="orphan", platform="subagent")
    push.on_session_end(session_id="orphan", completed=False, interrupted=False, failed=True,
                        turn_id="t", turn_exit_reason="boom", platform="subagent")
    assert [e["kind"] for e in notifications(sender)] == ["turn_error"]


def test_reader_resolves_each_platform_key_independently(monkeypatch):
    # notify_kanban set, notify_cron unset: the cron reader sees None (default), the kanban
    # reader sees the explicit value. A non-automation platform has no knob at all.
    from hermex_push.hooks import notify_mode_from_config
    cfg = {"plugins": {"entries": {"hermex-push": {"settings": {"notify_kanban": "all"}}}}}
    config_mod = types.ModuleType("hermes_cli.config")
    config_mod.load_config_readonly = lambda: cfg
    monkeypatch.setitem(sys.modules, "hermes_cli", types.ModuleType("hermes_cli"))
    monkeypatch.setitem(sys.modules, "hermes_cli.config", config_mod)
    assert notify_mode_from_config("cron") is None
    assert notify_mode_from_config("kanban") == "all"
    assert notify_mode_from_config("desktop") is None


@pytest.mark.parametrize("cron,kanban,parent_platform,expect_reply",
                         [("off", "all", "kanban", True), ("all", "errors", "cron", True),
                          ("all", "off", "kanban", False)])
def test_reappeared_parent_overrides_the_cron_fail_closed_marker(
        keys, sender, cron, kanban, parent_platform, expect_reply):
    # sol/kimi/glm split finding: parent evicted at spawn gives the child a cron=off fail-closed
    # marker; when the real parent is re-tracked before the child's turn, the child must inherit
    # the parent's OWN platform knob (asymmetric knobs included), not stay stranded under cron.
    push = _push_modes(keys, sender, cron, kanban)
    push.pre_llm_call(session_id="parent", platform=parent_platform)
    for i in range(MAX_TRACKED_SESSIONS):
        push.pre_llm_call(session_id=f"flood-{i}", platform="desktop")
    push.subagent_start(parent_session_id="parent", child_session_id="child")
    push.pre_llm_call(session_id="parent", platform=parent_platform)  # parent re-tracked
    run_turn(push, session_id="child", platform="subagent")
    assert push._sessions["child"]["inherited"] == parent_platform
    assert push._sessions["child"]["lineage_seen"] is True
    replies = [e["kind"] for e in notifications(sender) if e["session_id"] == "child"]
    assert (replies == ["reply"]) is expect_reply


def test_stale_seal_does_not_clobber_a_newer_platforms_pin(keys, sender):
    # sol split finding 2: an unpinned cron seal (mode all) resolves while a newer kanban claim
    # pins off. The seal must not write its stale mode back over the newer pin, or a later
    # approval leaks under notify_kanban=off.
    import threading
    phase = {"name": "setup"}
    started = threading.Event()
    release = threading.Event()

    def resolver(platform):
        if phase["name"] == "seal" and platform == "cron":
            started.set()
            release.wait(5)
            return "all"
        if phase["name"] == "new":
            return "off" if platform == "kanban" else "all"
        return "all"

    push = HermexPush(sender=sender, keys_loader=lambda: keys, relay_url=lambda: "https://r",
                      notify_automation=resolver, schedule=lambda d, f: None)
    push.pre_llm_call(session_id="s", platform="cron")
    push.post_llm_call(session_id="s", user_message="old", assistant_response="old reply",
                       platform="cron")
    push._sessions["s"]["pin_turn"] = -1  # model a skipped/stale claim pin
    phase["name"] = "seal"
    t = threading.Thread(target=push.on_session_end, kwargs=dict(
        session_id="s", completed=True, turn_id="old", platform="cron"))
    t.start()
    assert started.wait(5)
    phase["name"] = "new"
    push.pre_llm_call(session_id="s", platform="kanban")  # newer claim pins kanban off
    release.set()
    t.join(5)
    assert push._sessions["s"]["mode"] == "off"  # newer pin preserved
    push.pre_approval_request(command="echo ok", description="probe", session_id="s",
                              surface="cli", request_id="r")
    assert "approval" not in [e["kind"] for e in notifications(sender)]


@pytest.mark.parametrize("cron,kanban", [("all", "off"), (None, "off"), ("off", "all")])
@pytest.mark.parametrize("failed", [False, True])
def test_orphan_synthetic_marker_does_not_confirm_a_grandchild(keys, sender, cron, kanban, failed):
    # kimi/glm split finding: an unknown-lineage orphan's inherited="cron" is a synthetic fail-closed
    # marker, not real cron lineage. A grandchild delegated from it must stay unknown-lineage and
    # re-combine the knobs (the off knob silences it), not read only cron and leak. Covers reply and
    # failed turns, cron unset, and both knob orientations (glm orderings G1-G5).
    push = _push_modes(keys, sender, cron, kanban)
    push.subagent_start(parent_session_id="evicted-parent", child_session_id="orphan")
    run_turn(push, session_id="orphan", platform="subagent")
    push.subagent_start(parent_session_id="orphan", child_session_id="grandchild")
    assert push._sessions["grandchild"]["lineage_seen"] is False
    push.pre_llm_call(session_id="grandchild", platform="subagent", user_message="do it")
    if not failed:
        push.post_llm_call(session_id="grandchild", user_message="do it",
                           assistant_response="Done.", platform="subagent")
    push.on_session_end(session_id="grandchild", completed=not failed, interrupted=False,
                        failed=failed, turn_id="t", platform="subagent",
                        turn_exit_reason="boom" if failed else "")
    assert [e for e in sender.events if e["session_id"] == "grandchild"] == []


def test_confirmed_cron_grandchild_still_pushes_under_all(keys, sender):
    # Control for the above: a CONFIRMED cron lineage (root cron -> child -> grandchild) must keep
    # pushing under cron=all; the synthetic-marker guard must not over-suppress real lineage.
    push = _push_modes(keys, sender, "all", "off")
    push.pre_llm_call(session_id="root", platform="cron")
    push.subagent_start(parent_session_id="root", child_session_id="child")
    push.subagent_start(parent_session_id="child", child_session_id="grandchild")
    run_turn(push, session_id="grandchild", platform="subagent")
    assert "reply" in [e["kind"] for e in notifications(sender) if e["session_id"] == "grandchild"]


def test_interrupted_cron_turn_under_all_sends_only_progress(push_with, sender):
    push = push_with("all")
    push.pre_llm_call(session_id="local-1f7a8d60", platform="cron")
    push.post_llm_call(session_id="local-1f7a8d60", user_message="q", assistant_response="partial",
                       platform="cron")
    push.on_session_end(session_id="local-1f7a8d60", completed=False, interrupted=True, platform="cron")
    assert notifications(sender) == []
    assert [e["status"] for _, e in sender.events if e["kind"] == "progress"] == ["running", "done"]


def test_clarify_and_approval_on_cron_under_all(push_with, sender, keys):
    push = push_with("all")
    sid = "local-1f7a8d60"
    push.pre_llm_call(session_id=sid, platform="cron")
    push.pre_tool_call(tool_name="clarify", args={"questions": [{"question": "Which branch?"}]},
                       session_id=sid, tool_call_id="call-1")
    push.pre_approval_request(command="rm -rf build", description="Delete build dir", session_id=sid,
                              surface="cli", request_id="req-1")
    assert [e["kind"] for e in notifications(sender)] == ["clarify", "approval"]
    clarify, approval = notifications(sender)
    assert unseal(clarify["sealed"], preview_key=keys.preview_key, install_key=keys.install_key)["body"] == "Which branch?"
    assert unseal(approval["sealed"], preview_key=keys.preview_key, install_key=keys.install_key)["body"] == "rm -rf build"
    assert [e["status"] for _, e in sender.events if e["kind"] == "progress"][-1] == "waiting"


def test_subagent_of_cron_inherits_off_when_explicitly_set(push_with, sender):
    push = push_with("off")
    push.pre_llm_call(session_id="parent", platform="cron")
    push.subagent_start(parent_session_id="parent", child_session_id="child-1")
    run_turn(push, session_id="child-1", platform="subagent")
    assert sender.events == []


def test_subagent_of_cron_errors_mode_keeps_only_failures(push_with, sender):
    push = push_with("errors")
    push.pre_llm_call(session_id="parent", platform="cron")
    push.subagent_start(parent_session_id="parent", child_session_id="child-1")
    run_turn(push, session_id="child-1", platform="subagent")
    assert notifications(sender) == []
    push.subagent_start(parent_session_id="parent", child_session_id="child-2")
    push.pre_llm_call(session_id="child-2", platform="subagent")
    push.on_session_end(session_id="child-2", completed=False, interrupted=False, failed=True,
                        turn_id="t", turn_exit_reason="child failed", platform="subagent")
    assert [e["kind"] for e in notifications(sender)] == ["turn_error"]


def test_subagent_of_cron_still_pushes_when_the_knob_is_unset(push_with, sender):
    # Migration guard: upgrading changes nothing until the user touches the knob.
    push = push_with(None)
    push.pre_llm_call(session_id="parent", platform="cron")
    push.subagent_start(parent_session_id="parent", child_session_id="child-1")
    run_turn(push, session_id="child-1", platform="subagent")
    events = notifications(sender)
    assert [e["kind"] for e in events] == ["reply"]
    assert events[0]["is_subagent"] is True


def test_subagent_of_interactive_session_is_unaffected_by_the_mode(push_with, sender):
    push = push_with("off")
    push.pre_llm_call(session_id="parent", platform="desktop")
    push.subagent_start(parent_session_id="parent", child_session_id="child-1")
    run_turn(push, session_id="child-1", platform="subagent")
    assert [e["kind"] for e in notifications(sender)] == ["reply"]


def test_nested_subagent_inherits_through_the_chain(push_with, sender):
    push = push_with("off")
    push.pre_llm_call(session_id="parent", platform="kanban")
    push.subagent_start(parent_session_id="parent", child_session_id="child-1")
    push.pre_llm_call(session_id="child-1", platform="subagent")
    push.subagent_start(parent_session_id="child-1", child_session_id="grandchild")
    run_turn(push, session_id="grandchild", platform="subagent")
    assert sender.events == []


def test_mode_is_pinned_for_the_turn(keys, sender):
    clock = {"now": 1000.0}
    mode = {"value": "errors"}
    push = HermexPush(profile="work", sender=sender, keys_loader=lambda: keys,
                      relay_url=lambda: "https://relay.test/", notify_automation=lambda platform: mode["value"],
                      now=lambda: clock["now"], schedule=lambda delay, fn: None)
    push.pre_llm_call(session_id="local-1f7a8d60", platform="cron")
    mode["value"] = "all"  # a config edit mid-turn
    push.post_llm_call(session_id="local-1f7a8d60", user_message="q", assistant_response="Done.",
                       platform="cron")
    push.on_session_end(session_id="local-1f7a8d60", completed=True, turn_id="t", platform="cron")
    assert notifications(sender) == []  # the turn keeps its pinned mode
    run_turn(push, session_id="local-2", platform="cron")  # the next turn picks up the edit
    assert [e["kind"] for e in notifications(sender)] == ["reply"]


def test_unwatched_cron_progress_backs_off_under_all(keys, sender):
    clock = {"now": 1000.0}
    push = HermexPush(sender=sender, keys_loader=lambda: keys, relay_url=lambda: "https://r",
                      notify_automation=lambda platform: "all", now=lambda: clock["now"], schedule=lambda delay, fn: None)
    sender.result = "no_activity"
    push.pre_llm_call(session_id="local-1f7a8d60", platform="cron")
    for second in range(1, 170):
        clock["now"] = 1000.0 + second
        push.pre_tool_call(tool_name="terminal", session_id="local-1f7a8d60")
    push.pre_approval_request(command="ls", description="", session_id="local-1f7a8d60",
                              surface="cli", request_id="r")
    progress = [(e["sent_at"] - 1000, e["status"]) for _, e in sender.events if e["kind"] == "progress"]
    assert progress == [(t, "running") for t in (0, 5, 10, 15, 20, 25, 30, 90, 150)] + [(169, "waiting")]
    assert [e["kind"] for e in notifications(sender)] == ["approval"]


def test_cron_tool_progress_coalesces_under_all(keys, sender):
    clock, delays = {"now": 1000.0}, []
    push = HermexPush(sender=sender, keys_loader=lambda: keys, relay_url=lambda: "https://r",
                      notify_automation=lambda platform: "all", now=lambda: clock["now"],
                      schedule=lambda delay, fn: delays.append(delay))
    push.pre_llm_call(session_id="local-1f7a8d60", platform="cron")
    clock["now"] += 3
    push.pre_tool_call(tool_name="terminal", args={"command": "secret"}, session_id="local-1f7a8d60")
    push.post_tool_call(tool_name="terminal", session_id="local-1f7a8d60")
    assert len(sender.events) == 1  # only the turn start went through
    assert delays == [2.0]
    clock["now"] += 2
    push.flush_progress()
    assert len(sender.events) == 2
    last = sender.events[-1][1]
    assert last["tool_calls"] == 1 and "secret" not in str(last)


# -- notify_cron config reader (needs hermes-agent importable) -------------------------------


def test_notify_cron_reader_unset_returns_none(monkeypatch):
    pytest.importorskip("hermes_cli.plugins_state")
    from hermex_push.hooks import notify_cron_from_config
    monkeypatch.setattr("hermes_cli.config.load_config_readonly", lambda: {})
    assert notify_cron_from_config() is None


@pytest.mark.parametrize(("raw", "expected"), [
    ("all", "all"), (" ALL ", "all"), ("Errors", "errors"), ("off", "off"), ("", "errors"),
])
def test_notify_cron_reader_normalizes(monkeypatch, raw, expected):
    pytest.importorskip("hermes_cli.plugins_state")
    import hermex_push.hooks as hooks_mod
    from hermex_push.hooks import notify_cron_from_config
    monkeypatch.setattr(hooks_mod, "_WARNED_NOTIFY_CRON_VALUES", set())
    cfg = {"plugins": {"entries": {"hermex-push": {"settings": {"notify_cron": raw}}}}}
    monkeypatch.setattr("hermes_cli.config.load_config_readonly", lambda: cfg)
    assert notify_cron_from_config() == expected


def test_notify_cron_reader_invalid_warns_once_per_value(monkeypatch, caplog):
    pytest.importorskip("hermes_cli.plugins_state")
    import hermex_push.hooks as hooks_mod
    cfg = {"plugins": {"entries": {"hermex-push": {"settings": {"notify_cron": "loud"}}}}}
    monkeypatch.setattr("hermes_cli.config.load_config_readonly", lambda: cfg)
    monkeypatch.setattr(hooks_mod, "_WARNED_NOTIFY_CRON_VALUES", set())
    with caplog.at_level("WARNING", logger="hermex_push"):
        assert hooks_mod.notify_cron_from_config() == "errors"
        assert hooks_mod.notify_cron_from_config() == "errors"
    assert sum("notify_cron" in r.message for r in caplog.records) == 1


def test_notify_cron_reader_reads_the_legacy_config_subtree(monkeypatch):
    pytest.importorskip("hermes_cli.plugins_state")
    from hermex_push.hooks import notify_cron_from_config
    cfg = {"plugins": {"entries": {"hermex-push": {"config": {"notify_cron": "all"}}}}}
    monkeypatch.setattr("hermes_cli.config.load_config_readonly", lambda: cfg)
    assert notify_cron_from_config() == "all"


def test_a_profile_config_file_drives_the_gate(hermes_home, keys, sender):
    pytest.importorskip("hermes_cli.plugins_state")
    import yaml
    (hermes_home / "config.yaml").write_text(yaml.safe_dump(
        {"plugins": {"entries": {"hermex-push": {"settings": {"notify_cron": "all"}}}}}))
    push = HermexPush(profile="default", sender=sender, keys_loader=lambda: keys,
                      relay_url=lambda: "https://relay.test/", schedule=lambda d, f: None)
    run_turn(push, session_id="local-1f7a8d60", platform="cron")
    assert [e["kind"] for e in notifications(sender)] == ["reply"]


# -- behavior-red discriminators: drive the DEFAULT reader, no new kwarg ---------------------
# On clean 0.7.3 these modules are never read, so the config is ignored and each assertion
# fails for the behavioral reason (not a TypeError). They run in the clean venv too.


def _fake_host_config(monkeypatch, mode):
    cfg = {"plugins": {"entries": {"hermex-push": {"settings": {"notify_cron": mode}}}}}
    config_mod = types.ModuleType("hermes_cli.config")
    config_mod.load_config_readonly = lambda: cfg
    monkeypatch.setitem(sys.modules, "hermes_cli", types.ModuleType("hermes_cli"))
    monkeypatch.setitem(sys.modules, "hermes_cli.config", config_mod)


def _default_push(keys, sender):
    return HermexPush(profile="work", sender=sender, keys_loader=lambda: keys,
                      relay_url=lambda: "https://relay.test/", schedule=lambda d, f: None)


def test_config_all_mode_pushes_a_cron_reply(keys, sender, monkeypatch):
    # BEHAVIOR-RED: clean 0.7.3 ignores the config and pushes nothing.
    _fake_host_config(monkeypatch, "all")
    run_turn(_default_push(keys, sender), session_id="local-1f7a8d60", platform="cron")
    assert [e["kind"] for e in notifications(sender)] == ["reply"]


def test_config_off_mode_silences_a_failed_cron_turn(keys, sender, monkeypatch):
    # BEHAVIOR-RED: clean 0.7.3 pushes the turn_error banner.
    _fake_host_config(monkeypatch, "off")
    push = _default_push(keys, sender)
    push.pre_llm_call(session_id="local-1f7a8d60", platform="cron")
    push.on_session_end(session_id="local-1f7a8d60", completed=False, interrupted=False, failed=True,
                        turn_id="t", turn_exit_reason="probe failed", platform="cron")
    assert sender.events == []


def test_config_off_mode_gates_a_cron_subagent(keys, sender, monkeypatch):
    # BEHAVIOR-RED: clean 0.7.3 pushes the delegated child's reply.
    _fake_host_config(monkeypatch, "off")
    push = _default_push(keys, sender)
    push.pre_llm_call(session_id="parent", platform="cron")
    push.subagent_start(parent_session_id="parent", child_session_id="child-1")
    run_turn(push, session_id="child-1", platform="subagent")
    assert sender.events == []


def test_evicted_off_mode_session_still_silences_its_failure(keys, sender, monkeypatch):
    # BEHAVIOR-RED: the seal re-resolves on the scoped hook thread when the pin was evicted,
    # so explicit off survives >4096 intervening sessions; clean 0.7.3 pushes turn_error.
    _fake_host_config(monkeypatch, "off")
    push = _default_push(keys, sender)
    push.pre_llm_call(session_id="local-victim", platform="cron")
    for i in range(MAX_TRACKED_SESSIONS):
        push.pre_llm_call(session_id=f"flood-{i}", platform="cron")
    push.on_session_end(session_id="local-victim", completed=False, interrupted=False, failed=True,
                        turn_id="t", turn_exit_reason="boom", platform="cron")
    assert sender.events == []


def test_the_resolver_never_runs_on_flush_or_drain_threads(keys, sender):
    # SIGNATURE-RED on base (kwarg); pins the design's central thread-safety claim.
    import threading
    calls = []

    def resolver(platform):
        calls.append(threading.current_thread().name)
        return "all"

    clock = {"now": 1000.0}
    push = HermexPush(sender=sender, keys_loader=lambda: keys, relay_url=lambda: "https://r",
                      notify_automation=resolver, now=lambda: clock["now"], schedule=lambda d, f: None)
    push.pre_llm_call(session_id="local-1f7a8d60", platform="cron")
    push.pre_tool_call(tool_name="terminal", session_id="local-1f7a8d60")  # held update
    push.pre_tool_call(tool_name="terminal", session_id="never-pinned")  # no pre_llm_call pin
    flush = threading.Thread(target=push.flush_progress, name="flush-sim")
    flush.start(); flush.join()
    drain = threading.Thread(target=push._progress_answered, args=("local-1f7a8d60", "no_activity"),
                             name="drain-sim")
    drain.start(); drain.join()
    push.on_session_end(session_id="local-1f7a8d60", completed=True, turn_id="t", platform="cron")
    assert calls == ["MainThread"]


def test_subagent_of_cron_under_explicit_all_pushes(push_with, sender):
    # REGRESSION-GUARD: base also pushes a subagent reply; completes the plan's mode×subagent matrix.
    push = push_with("all")
    push.pre_llm_call(session_id="parent", platform="cron")
    push.subagent_start(parent_session_id="parent", child_session_id="child-1")
    run_turn(push, session_id="child-1", platform="subagent")
    assert [e["kind"] for e in notifications(sender)] == ["reply"]


@pytest.mark.parametrize("raw", [["all"], {"mode": "all"}, True, 3])
def test_notify_cron_reader_non_scalar_values_never_raise(monkeypatch, raw):
    pytest.importorskip("hermes_cli.plugins_state")
    import hermex_push.hooks as hooks_mod
    monkeypatch.setattr(hooks_mod, "_WARNED_NOTIFY_CRON_VALUES", set())
    cfg = {"plugins": {"entries": {"hermex-push": {"settings": {"notify_cron": raw}}}}}
    monkeypatch.setattr("hermes_cli.config.load_config_readonly", lambda: cfg)
    assert hooks_mod.notify_cron_from_config() == "errors"


def test_notify_cron_reader_loader_failure_is_unset(monkeypatch):
    pytest.importorskip("hermes_cli.plugins_state")
    from hermex_push.hooks import notify_cron_from_config

    def boom():
        raise OSError("no config")

    monkeypatch.setattr("hermes_cli.config.load_config_readonly", boom)
    assert notify_cron_from_config() is None


def test_notify_cron_reader_null_settings_key_is_unset_without_legacy_fallback(monkeypatch):
    # Mirrors ctx.get_config's presence sentinel: a present-but-null settings key wins over legacy.
    pytest.importorskip("hermes_cli.plugins_state")
    from hermex_push.hooks import notify_cron_from_config
    cfg = {"plugins": {"entries": {"hermex-push": {
        "settings": {"notify_cron": None}, "config": {"notify_cron": "all"}}}}}
    monkeypatch.setattr("hermes_cli.config.load_config_readonly", lambda: cfg)
    assert notify_cron_from_config() is None


def test_reader_follows_the_bound_scope_on_a_worker_thread(hermes_home, monkeypatch):
    # The multiplex path: the host binds the profile home via contextvar, not process env.
    pytest.importorskip("hermes_cli.plugins_state")
    hermes_scope = pytest.importorskip("hermes_scope")
    import threading
    import yaml
    from hermex_push.hooks import notify_cron_from_config
    homes = {}
    for name, mode in (("alpha", "all"), ("beta", "off")):
        home = hermes_home / "profiles" / name
        home.mkdir(parents=True)
        (home / "config.yaml").write_text(yaml.safe_dump(
            {"plugins": {"entries": {"hermex-push": {"settings": {"notify_cron": mode}}}}}))
        homes[name] = home
    monkeypatch.setenv("HERMES_HOME", str(homes["alpha"]))
    assert notify_cron_from_config() == "all"
    result = {}

    def worker():
        token = hermes_scope.push_state(home=str(homes["beta"]))
        try:
            result["bound"] = notify_cron_from_config()
        finally:
            hermes_scope.pop_state(token)
        result["after"] = notify_cron_from_config()

    thread = threading.Thread(target=worker)
    thread.start(); thread.join()
    assert result == {"bound": "off", "after": "all"}


# -- round-2 regressions (Kimi-K3.1-Pro review) ----------------------------------------------


def test_manifest_choices_survive_yaml_11_and_the_settings_editor(hermes_home):
    # The host parses manifests as YAML 1.1: unquoted `off` becomes False and the picker
    # cannot save strict-off. Quote the choices; prove it through the real editor + writer.
    hermes_yaml = pytest.importorskip("hermes_yaml")
    # Flat module on older hosts, package (re-exporting the same names) on newer ones.
    fields_mod = pytest.importorskip("hermes_cli.plugins_settings")
    from pathlib import Path
    plugin_dir = Path(__file__).resolve().parents[1]
    manifest = hermes_yaml.safe_load((plugin_dir / "plugin.yaml").read_text())
    assert manifest["config_schema"]["notify_cron"]["choices"] == ["off", "errors", "all"]
    fields = fields_mod.plugin_settings_fields("hermex-push", plugin_dir)
    field = next(f for f in fields if f["key"] == "notify_cron")
    assert field["choices"] == ["off", "errors", "all"]
    assert fields_mod.save_plugin_settings("hermex-push", plugin_dir, {"notify_cron": "off"}) == ["notify_cron"]
    from hermex_push.hooks import notify_cron_from_config
    assert notify_cron_from_config() == "off"


def test_config_backend_outage_fails_closed_to_off(monkeypatch, keys, sender):
    # ConfigBackendUnavailable is a SystemExit subclass: it must never escape the hook, and
    # the outage maps to off (the unavailable config might say off), not to the errors default.
    backend = pytest.importorskip("hermes_cli.config_backend")
    from hermex_push.hooks import notify_cron_from_config

    def outage():
        raise backend.ConfigBackendUnavailable("probe outage")

    monkeypatch.setattr("hermes_cli.config.load_config_readonly", outage)
    assert notify_cron_from_config() == "off"
    push = HermexPush(profile="work", sender=sender, keys_loader=lambda: keys,
                      relay_url=lambda: "https://relay.test/", schedule=lambda d, f: None)
    push.pre_llm_call(session_id="local-1f7a8d60", platform="cron")
    push.on_session_end(session_id="local-1f7a8d60", completed=False, interrupted=False, failed=True,
                        turn_id="t", turn_exit_reason="boom", platform="cron")
    assert sender.events == []


def test_seal_keeps_its_own_mode_when_a_new_turn_pins_mid_resolve(keys, sender):
    # SIGNATURE-RED on base (kwarg). Deterministic two-thread race: the ending turn's resolver
    # is paused while a newer pre_llm_call re-pins the shared record; the seal must gate on its
    # OWN resolved mode, not the newer pin.
    import threading
    phase = {"name": "flood"}
    started = threading.Event()
    release = threading.Event()

    def resolver(platform):
        if phase["name"] == "seal":
            started.set()
            release.wait(5)
            return "off"
        return "errors" if phase["name"] == "newturn" else "off"

    push = HermexPush(sender=sender, keys_loader=lambda: keys, relay_url=lambda: "https://r",
                      notify_automation=resolver, schedule=lambda d, f: None)
    push.pre_llm_call(session_id="victim", platform="cron")
    for i in range(MAX_TRACKED_SESSIONS):
        push.pre_llm_call(session_id=f"flood-{i}", platform="cron")
    phase["name"] = "seal"
    end = threading.Thread(target=push.on_session_end, kwargs=dict(
        session_id="victim", completed=False, interrupted=False, failed=True,
        turn_id="t", turn_exit_reason="boom", platform="cron"))
    end.start()
    assert started.wait(5)
    phase["name"] = "newturn"
    push.pre_llm_call(session_id="victim", platform="cron")  # re-pins errors mid-resolve
    release.set()
    end.join(5)
    assert sender.events == []


def test_orphan_child_under_explicit_off_fails_closed(push_with, sender):
    push = push_with("off")
    push.pre_llm_call(session_id="parent", platform="cron")
    for i in range(MAX_TRACKED_SESSIONS):
        push.pre_llm_call(session_id=f"flood-{i}", platform="cron")
    push.subagent_start(parent_session_id="parent", child_session_id="child-1")
    run_turn(push, session_id="child-1", platform="subagent")
    assert sender.events == []


def test_orphan_child_unset_keeps_todays_push(push_with, sender):
    # REGRESSION-GUARD for zero-change: unset never gates an orphaned child.
    push = push_with(None)
    push.pre_llm_call(session_id="parent", platform="cron")
    for i in range(MAX_TRACKED_SESSIONS):
        push.pre_llm_call(session_id=f"flood-{i}", platform="cron")
    push.subagent_start(parent_session_id="parent", child_session_id="child-1")
    run_turn(push, session_id="child-1", platform="subagent")
    assert [e["kind"] for e in notifications(sender)] == ["reply"]


def test_lineage_rederived_when_parent_returns_after_spawn_eviction(push_with, sender):
    # The parent was evicted at spawn (errors mode: no fail-closed marker), then tracked again
    # by its own next turn; the child's gate re-derives the lineage lazily.
    push = push_with("errors")
    push.pre_llm_call(session_id="parent", platform="cron")
    for i in range(MAX_TRACKED_SESSIONS):
        push.pre_llm_call(session_id=f"flood-{i}", platform="cron")
    push.subagent_start(parent_session_id="parent", child_session_id="child-1")
    push.pre_llm_call(session_id="parent", platform="cron")  # parent tracked again
    run_turn(push, session_id="child-1", platform="subagent")
    assert notifications(sender) == []


def test_evicted_child_record_is_a_documented_bounded_memory_boundary(push_with, sender):
    # REGRESSION-GUARD for the README caveat: a child whose WHOLE record is evicted before its
    # turn ends loses its lineage; the rebuilt record gates on its own subagent platform.
    push = push_with("off")
    push.pre_llm_call(session_id="parent", platform="cron")
    push.subagent_start(parent_session_id="parent", child_session_id="child-1")
    push.pre_llm_call(session_id="child-1", platform="subagent")
    for i in range(MAX_TRACKED_SESSIONS):
        push.pre_llm_call(session_id=f"flood-{i}", platform="cron")
    push.post_llm_call(session_id="child-1", user_message="q", assistant_response="Done.",
                       platform="subagent")
    push.on_session_end(session_id="child-1", completed=True, turn_id="t", platform="subagent")
    assert [e["kind"] for e in notifications(sender)] == ["reply"]


@pytest.mark.parametrize(("stale_mode", "fresh_mode", "expected", "evict"), [
    ("all", "off", 0, False), ("off", "all", 1, False),
    ("all", "off", 0, True), ("off", "all", 1, True),  # ABA: eviction must not recycle tokens
])
def test_stale_pre_llm_call_worker_cannot_overwrite_a_newer_turns_pin(keys, sender, stale_mode, fresh_mode, expected, evict):
    # SIGNATURE-RED on base (kwarg). The host runs pre_llm_call in an abandonable timeout
    # worker: a slow stale resolver must not replace the pin a newer turn already committed —
    # even when the session record was evicted and rebuilt in between (unique instance-wide
    # generation tokens, not a per-record counter that resets on eviction).
    import threading
    phase = {"name": "stale"}
    started = threading.Event()
    release = threading.Event()

    def resolver(platform):
        if phase["name"] == "stale":
            started.set()
            release.wait(5)
            return stale_mode
        return fresh_mode

    push = HermexPush(sender=sender, keys_loader=lambda: keys, relay_url=lambda: "https://r",
                      notify_automation=resolver, schedule=lambda d, f: None)
    old = threading.Thread(target=push.pre_llm_call, kwargs=dict(session_id="s", platform="cron"))
    old.start()
    assert started.wait(5)
    phase["name"] = "fresh"
    if evict:
        for i in range(MAX_TRACKED_SESSIONS):
            push.pre_llm_call(session_id=f"flood-{i}", platform="cron")
    push.pre_llm_call(session_id="s", platform="cron")  # newer turn commits its own pin
    release.set()
    old.join(5)  # stale worker finishes late; it must drop out
    push.post_llm_call(session_id="s", user_message="q", assistant_response="Done.", platform="cron")
    push.on_session_end(session_id="s", completed=True, turn_id="t", platform="cron")
    assert len(notifications(sender)) == expected


def test_stale_commit_after_post_llm_call_does_not_steal_the_reply(keys, sender):
    # SIGNATURE-RED on base (kwarg). The host suppresses a timed-out pre_llm_call for 60s, so
    # no newer claim may arrive: the epoch bump at post_llm_call must drop the stale commit
    # before it pops the captured reply (0.7.3 popped at claim time, before any slow work).
    import threading
    phase = {"name": "stale"}
    started = threading.Event()
    release = threading.Event()

    def resolver(platform):
        if phase["name"] == "stale":
            started.set()
            release.wait(5)
        return "errors"

    push = HermexPush(sender=sender, keys_loader=lambda: keys, relay_url=lambda: "https://r",
                      notify_automation=resolver, schedule=lambda d, f: None)
    old = threading.Thread(target=push.pre_llm_call, kwargs=dict(session_id="s", platform="desktop"))
    old.start()
    assert started.wait(5)
    phase["name"] = "fresh"
    push.post_llm_call(session_id="s", user_message="q", assistant_response="Done.", platform="desktop")
    release.set()
    old.join(5)  # stale commit lands after post; the epoch moved, so it must drop out
    push.on_session_end(session_id="s", completed=True, turn_id="t", platform="desktop")
    assert [e["kind"] for e in notifications(sender)] == ["reply"]


def test_stale_commit_after_seal_does_not_resurrect_progress(keys, sender):
    # SIGNATURE-RED on base (kwarg). A commit landing after on_session_end must not call
    # turn_started on an ended turn (Live Activity resurrection) nor overwrite the seal's pin.
    import threading
    phase = {"name": "stale"}
    started = threading.Event()
    release = threading.Event()

    def resolver(platform):
        if phase["name"] == "stale":
            started.set()
            release.wait(5)
        return "errors"

    push = HermexPush(sender=sender, keys_loader=lambda: keys, relay_url=lambda: "https://r",
                      notify_automation=resolver, schedule=lambda d, f: None)
    old = threading.Thread(target=push.pre_llm_call, kwargs=dict(session_id="s", platform="desktop"))
    old.start()
    assert started.wait(5)
    phase["name"] = "fresh"
    push.post_llm_call(session_id="s", user_message="q", assistant_response="Done.", platform="desktop")
    push.on_session_end(session_id="s", completed=True, turn_id="t", platform="desktop")
    release.set()
    old.join(5)
    assert [e["kind"] for e in notifications(sender)] == ["reply"]
    # Claim-time progress (0.7.3 timing) gives running+done even though the resolve was
    # abandoned; the stale commit must not add a LATE running after the seal.
    assert [e["status"] for _, e in sender.events if e["kind"] == "progress"] == ["running", "done"]


def test_uncommitted_automation_parent_still_gates_child_under_off(keys, sender):
    # SIGNATURE-RED on base (kwarg). Production order for an abandoned pre_llm_call: the claim
    # inserts a blank parent record, subagent_start runs before the pin commits. The spawn must
    # re-resolve on its caller thread so explicit off gates the child anyway.
    import threading
    phase = {"name": "parent"}
    started = threading.Event()
    release = threading.Event()

    def resolver(platform):
        if phase["name"] == "parent":
            started.set()
            release.wait(5)
        return "off"

    push = HermexPush(sender=sender, keys_loader=lambda: keys, relay_url=lambda: "https://r",
                      notify_automation=resolver, schedule=lambda d, f: None)
    parent = threading.Thread(target=push.pre_llm_call, kwargs=dict(session_id="parent", platform="cron"))
    parent.start()
    assert started.wait(5)
    phase["name"] = "spawn"
    push.subagent_start(parent_session_id="parent", child_session_id="child-1")
    run_turn(push, session_id="child-1", platform="subagent")
    assert sender.events == []
    release.set()
    parent.join(5)


def test_uncommitted_parent_unset_keeps_todays_push(keys, sender):
    # REGRESSION-GUARD for zero-change: unset never gates a child, even mid-resolution.
    import threading
    phase = {"name": "parent"}
    started = threading.Event()
    release = threading.Event()

    def resolver(platform):
        if phase["name"] == "parent":
            started.set()
            release.wait(5)
        return None

    push = HermexPush(sender=sender, keys_loader=lambda: keys, relay_url=lambda: "https://r",
                      notify_automation=resolver, schedule=lambda d, f: None)
    parent = threading.Thread(target=push.pre_llm_call, kwargs=dict(session_id="parent", platform="cron"))
    parent.start()
    assert started.wait(5)
    phase["name"] = "spawn"
    push.subagent_start(parent_session_id="parent", child_session_id="child-1")
    run_turn(push, session_id="child-1", platform="subagent")
    assert [e["kind"] for e in notifications(sender)] == ["reply"]
    release.set()
    parent.join(5)


@pytest.mark.parametrize(("raw", "expected"), [(False, "off"), (True, "errors")])
def test_notify_cron_reader_yaml11_booleans(monkeypatch, raw, expected):
    # Unquoted off/no parse as False under the host's YAML 1.1 loader; honor that intent.
    # true/yes have no mode and stay on the invalid path.
    pytest.importorskip("hermes_cli.plugins_state")
    import hermex_push.hooks as hooks_mod
    monkeypatch.setattr(hooks_mod, "_WARNED_NOTIFY_CRON_VALUES", set())
    cfg = {"plugins": {"entries": {"hermex-push": {"settings": {"notify_cron": raw}}}}}
    monkeypatch.setattr("hermes_cli.config.load_config_readonly", lambda: cfg)
    assert hooks_mod.notify_cron_from_config() == expected


# -- round-5 regressions (Kimi-K3.1-Pro reproduction panel) ----------------------------------


@pytest.mark.parametrize(("first", "second", "expected"), [("all", "off", 0), ("off", "all", 1)])
def test_new_claim_invalidates_the_previous_pin_when_the_resolve_is_abandoned(keys, sender, first, second, expected):
    # SIGNATURE-RED on base (kwarg). Turn 1 pins `first`; the config changes; turn 2's claim
    # must invalidate that pin so an abandoned resolve cannot leak the old mode through tool
    # progress or the seal (which re-resolves the CURRENT config).
    import threading
    phase = {"name": "turn1"}
    started = threading.Event()
    release = threading.Event()

    def resolver(platform):
        if phase["name"] == "turn2":
            started.set()
            release.wait(5)
            return second
        if phase["name"] == "seal":
            return second
        return first

    push = HermexPush(sender=sender, keys_loader=lambda: keys, relay_url=lambda: "https://r",
                      notify_automation=resolver, schedule=lambda d, f: None)
    run_turn(push, session_id="s", platform="cron")  # turn 1 completes under `first`
    sender.events.clear()
    phase["name"] = "turn2"
    old = threading.Thread(target=push.pre_llm_call, kwargs=dict(session_id="s", platform="cron"))
    old.start()
    assert started.wait(5)
    push.pre_tool_call(tool_name="terminal", session_id="s")
    push.post_llm_call(session_id="s", user_message="q", assistant_response="Done.", platform="cron")
    phase["name"] = "seal"
    push.on_session_end(session_id="s", completed=True, turn_id="t2", platform="cron")
    assert len(notifications(sender)) == expected
    release.set()
    old.join(5)  # the stale commit drops on epoch; it must add nothing
    assert len(notifications(sender)) == expected


@pytest.mark.parametrize(("end", "kinds", "statuses"), [
    (dict(completed=True), ["reply"], ["running", "done"]),
    (dict(completed=False, failed=True, turn_exit_reason="boom"), ["turn_error"], ["running", "failed"]),
    (dict(completed=False, interrupted=True), [], ["running", "done"]),
])
def test_abandoned_resolve_keeps_default_interactive_progress(keys, sender, end, kinds, statuses):
    # SIGNATURE-RED on base (kwarg). 0.7.3 emitted the interactive running event before any
    # slow work; an abandoned config read must not cost the turn its Live Activity (base parity).
    import threading
    phase = {"name": "pre"}
    started = threading.Event()
    release = threading.Event()

    def resolver(platform):
        if phase["name"] == "pre":
            started.set()
            release.wait(5)
        return "errors"

    push = HermexPush(sender=sender, keys_loader=lambda: keys, relay_url=lambda: "https://r",
                      notify_automation=resolver, schedule=lambda d, f: None)
    old = threading.Thread(target=push.pre_llm_call, kwargs=dict(session_id="s", platform="desktop"))
    old.start()
    assert started.wait(5)
    phase["name"] = "seal"
    push.post_llm_call(session_id="s", user_message="q", assistant_response="Done.", platform="desktop")
    push.on_session_end(session_id="s", turn_id="t", platform="desktop", **end)
    assert [e["kind"] for e in notifications(sender)] == kinds
    assert [e["status"] for _, e in sender.events if e["kind"] == "progress"] == statuses
    release.set()
    old.join(5)


def test_seal_orphan_verdict_uses_its_own_resolved_mode_not_a_newer_claim(keys, sender):
    # SIGNATURE-RED on base (kwarg). The seal snapshots its mode AND its orphan-lineage verdict:
    # a newer claim committing `all` during the seal's resolve must not flip an explicit-off
    # orphan child back to an ordinary subagent.
    import threading
    phase = {"name": "setup"}
    started = threading.Event()
    release = threading.Event()

    def resolver(platform):
        if phase["name"] == "seal":
            started.set()
            release.wait(5)
            return "off"
        if phase["name"] == "newclaim":
            return "all"
        return "errors"

    push = HermexPush(sender=sender, keys_loader=lambda: keys, relay_url=lambda: "https://r",
                      notify_automation=resolver, schedule=lambda d, f: None)
    # Parent never tracked: under errors the orphan gets no marker; lineage stays unknown.
    push.subagent_start(parent_session_id="ghost", child_session_id="child")
    push.post_llm_call(session_id="child", user_message="q", assistant_response="Done.",
                       platform="subagent")
    phase["name"] = "seal"
    old = threading.Thread(target=push.on_session_end, kwargs=dict(
        session_id="child", completed=True, turn_id="t", platform="subagent"))
    old.start()
    assert started.wait(5)
    phase["name"] = "newclaim"
    push.pre_llm_call(session_id="child", platform="subagent")  # newer claim commits `all`
    release.set()
    old.join(5)
    assert notifications(sender) == []


def test_desktop_child_keeps_pushing_after_parent_eviction_under_off(push_with, sender):
    # REGRESSION-GUARD (grok round 5): off governs automation, not desktop subtrees. Spawn
    # observed a desktop parent (lineage_seen); a later parent eviction must not trip the
    # unknown-lineage fail-closed branch and silence an interactive child.
    push = push_with("off")
    push.pre_llm_call(session_id="parent", platform="desktop")
    push.subagent_start(parent_session_id="parent", child_session_id="child-1")
    push.pre_llm_call(session_id="child-1", platform="subagent")
    for i in range(MAX_TRACKED_SESSIONS - 1):  # evicts the parent (oldest), child survives
        push.pre_llm_call(session_id=f"flood-{i}", platform="cron")
    run_turn(push, session_id="child-1", platform="subagent")
    assert [e["kind"] for e in notifications(sender)] == ["reply"]


def test_pinned_seal_snapshots_mode_before_progress_io(keys, sender):
    # SIGNATURE-RED on base (kwarg). grok round-5 hardening: an already-pinned seal snapshots
    # mode+gate under the first lock, so a newer claim committing during the seal's progress IO
    # cannot flip the ending turn's verdict.
    import threading
    phase = {"name": "first"}
    started = threading.Event()
    release = threading.Event()

    def resolver(platform):
        return "off" if phase["name"] == "first" else "all"

    push = HermexPush(sender=sender, keys_loader=lambda: keys, relay_url=lambda: "https://r",
                      notify_automation=resolver, schedule=lambda d, f: None)
    push.pre_llm_call(session_id="s", platform="cron")  # pins off
    push.post_llm_call(session_id="s", user_message="q", assistant_response="Done.", platform="cron")
    original = push._emit_progress

    def stalled(snapshot, _mode_override=None, _gate_override=None):
        if snapshot is not None and snapshot.status in ("done", "failed"):
            started.set()
            release.wait(5)
        return original(snapshot, _mode_override=_mode_override, _gate_override=_gate_override)

    push._emit_progress = stalled
    seal = threading.Thread(target=push.on_session_end, kwargs=dict(
        session_id="s", completed=True, turn_id="t", platform="cron"))
    seal.start()
    assert started.wait(5)
    phase["name"] = "second"
    push.pre_llm_call(session_id="s", platform="cron")  # newer claim commits all mid-seal
    release.set()
    seal.join(5)
    assert notifications(sender) == []


# -- round-5 regressions (glm-5.4 reproduction panel) ----------------------------------------


@pytest.mark.parametrize(("first", "second", "expected", "failed"), [
    ("all", "off", 0, False), ("off", "all", 1, False), ("errors", "off", 0, True),
])
def test_turn_without_a_claim_re_resolves_at_seal(keys, sender, first, second, expected, failed):
    # SIGNATURE-RED on base (kwarg). glm F1: the host can SKIP pre_llm_call entirely (60s
    # suppression after a timeout), so no claim invalidates the old pin. The seal must compare
    # the pin's turn, not just `pinned`, and re-resolve the CURRENT config. Thread-free.
    phase = {"name": "t1"}

    def resolver(platform):
        return first if phase["name"] == "t1" else second

    push = HermexPush(sender=sender, keys_loader=lambda: keys, relay_url=lambda: "https://r",
                      notify_automation=resolver, schedule=lambda d, f: None)
    run_turn(push, session_id="s", platform="cron")  # turn 1 claims and pins `first`
    sender.events.clear()
    phase["name"] = "t2"
    # turn 2: NO pre_llm_call (host suppressed it)
    push.post_llm_call(session_id="s", user_message="q", assistant_response="Done.", platform="cron")
    push.on_session_end(session_id="s", completed=not failed, failed=failed,
                        turn_id="t2", turn_exit_reason="boom", platform="cron")
    assert len(notifications(sender)) == expected


def test_cron_child_running_under_all_arrives_via_the_commit(push_with, sender):
    # glm prediction (a): claim_emitted must gate on the EFFECTIVE platform, else a cron child
    # under all loses its first running (claim emit suppressed by the inherited gate, commit
    # emit skipped). The commit must deliver it.
    push = push_with("all")
    push.pre_llm_call(session_id="parent", platform="cron")
    push.subagent_start(parent_session_id="parent", child_session_id="child-1")
    run_turn(push, session_id="child-1", platform="subagent")
    child_progress = [e["status"] for _, e in sender.events
                      if e["kind"] == "progress" and e["session_id"] == "child-1"]
    assert child_progress == ["running", "done"]
    assert [e["kind"] for e in notifications(sender) if e["session_id"] == "child-1"] == ["reply"]


def test_orphan_child_claim_defers_running_under_a_flipped_off(keys, sender):
    # glm prediction (b): spawn saw no parent under errors (no marker); config flips to off
    # before the child's first claim. The claim must defer the orphan's running to the commit,
    # which gates it under the resolved off — no transient leak.
    phase = {"name": "spawn"}

    def resolver(platform):
        return "errors" if phase["name"] == "spawn" else "off"

    push = HermexPush(sender=sender, keys_loader=lambda: keys, relay_url=lambda: "https://r",
                      notify_automation=resolver, schedule=lambda d, f: None)
    push.subagent_start(parent_session_id="ghost", child_session_id="child-1")
    phase["name"] = "child"
    run_turn(push, session_id="child-1", platform="subagent")
    assert sender.events == []
