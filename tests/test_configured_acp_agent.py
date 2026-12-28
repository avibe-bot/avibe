"""Exercise the configured (not vendor-specific) runtime against a real stdio peer."""

import asyncio
import json
from pathlib import Path

import pytest

from modules.agents.acp.agent import ConfiguredAcpAgent
from modules.agents.acp.models import parse_model_catalog
from tests.helpers.antigravity_harness import FakeController, app_config, make_request
from tests.helpers.fake_acp_server import fake_acp_server_command


pytestmark = pytest.mark.usefixtures("configured_service_lock")
BACKEND = "assistant-1234567890abcdef"


def adapter(tmp_path, config=None):
    controller = FakeController(app_config(None))
    argv = tuple(fake_acp_server_command(state_file=tmp_path / "state.json", config=config))
    return ConfiguredAcpAgent(controller, backend_id=BACKEND, argv=argv), controller, argv


def sessions(tmp_path):
    return json.loads((tmp_path / "state.json").read_text())["sessions"]


def test_picker_uses_wire_ids_and_does_not_invent_dependent_efforts():
    option = {
        "type": "select",
        "category": "model",
        "id": "deployment",
        "currentValue": "b",
        "options": [{"group": "group", "options": [{"value": "a", "name": "A"}, {"value": "b"}]}],
    }
    effort = {"type": "select", "category": "thought_level", "id": "compute", "options": [{"value": "hi"}]}
    assert parse_model_catalog({"configOptions": [option, effort]}) == [
        {"id": "a", "label": "A"},
        {"id": "b", "label": "b", "reasoning_efforts": ["hi"]},
    ]
    assert parse_model_catalog({}) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("caps", [{"sessionCapabilities": {"resume": {}}}, {"loadSession": True}])
async def test_native_continuation_never_delivers_replayed_history(tmp_path, caps):
    agent, ctl, argv = adapter(tmp_path, {"agentCapabilities": caps})
    first = make_request(message="initial marker", workdir=tmp_path, model="model-beta", effort="high")
    first.vibe_agent_system_prompt = "unique-first-instructions"
    try:
        await agent.handle_message(first)
        assert len(ctl.events("result")) == 1
        assert "unique-first-instructions" in sessions(tmp_path)["sess-1"]["history"][0]["prompt"]
        # The receipt belongs to this generation; an idle sweep must not erase the native binding.
        await agent.renew_runtime(argv)
        await agent.reap_runtime_generations()
        assert agent.runtime_turn_keys() == set()
        ctl.emitted.clear()
        await agent.handle_message(make_request(message="say:fresh reply", workdir=tmp_path))
        assert [(kind, text) for kind, text, _ in ctl.emitted] == [("result", "fresh reply")]
        assert list(sessions(tmp_path)) == ["sess-1"]
        assert sessions(tmp_path)["sess-1"]["history"][1]["prompt"] == "say:fresh reply"
    finally:
        await agent.shutdown_runtime()


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [True, False])
async def test_explicit_selection_or_no_menu_never_substitutes_a_model(tmp_path, legacy):
    agent, ctl, _ = adapter(tmp_path, {"configOptions": [], "legacyModels": legacy})
    try:
        await agent.handle_message(
            make_request(message="first", workdir=tmp_path, model="model-beta" if legacy else None)
        )
        native = sessions(tmp_path)["sess-1"]
        assert native["history"] and native["model"] == ("model-beta" if legacy else "model-alpha")
        await agent.handle_message(make_request(message="must not send", workdir=tmp_path, model="unknown"))
        assert len(sessions(tmp_path)["sess-1"]["history"]) == 1
        assert ctl.events("result")[-1][2]["is_error"]
    finally:
        await agent.shutdown_runtime()


@pytest.mark.asyncio
async def test_stop_and_next_turn_share_one_transport_and_settle_independently(tmp_path):
    agent, ctl, _ = adapter(tmp_path)
    request = make_request(message="wait_cancel", workdir=tmp_path)
    try:
        await agent.handle_message(make_request(message="first", workdir=tmp_path))
        ctl.emitted.clear()
        task = asyncio.create_task(agent.handle_message(request))
        await asyncio.wait_for(ctl.token_noted.wait(), 15)
        assert await agent.handle_stop(request)
        await asyncio.wait_for(task, 15)
        assert len(ctl.events("result")) == 1 and ctl.events("result")[0][2]["level"] == "silent"
        await agent.handle_message(make_request(message="tool_read_content", workdir=tmp_path))
        assert len(ctl.events("toolcall")) == 1 and ctl.events("result")[-1][1] == "Read completed."
        for prompt, expected in (
            ("request_permission", "permission:allow_once"),
            ("request_cron_permission", "permission:reject_once"),
        ):
            await agent.handle_message(make_request(message=prompt, workdir=tmp_path))
            assert ctl.events("result")[-1][1] == expected
    finally:
        await agent.shutdown_runtime()


@pytest.mark.asyncio
@pytest.mark.parametrize("said,shown", [
    ("Half.", ["Half."]), ("Half.\n<silent>secret", ["Half."]), ("<silent>secret", []), ('<envelope subject="a', []),
])
async def test_only_the_visible_half_of_a_broken_answer_is_sent(tmp_path, said, shown):
    agent, ctl, _ = adapter(tmp_path)
    try:
        await agent.handle_message(make_request(message="first", workdir=tmp_path))  # A fresh prompt has a prefix.
        ctl.emitted.clear()
        await agent.handle_message(make_request(message=f"say_then_break:{said}", workdir=tmp_path))
        sent = [(text, opts["level"]) for _, text, opts in ctl.events("assistant")]
        assert sent == [(text, "unfinished") for text in shown] and ctl.events("result")[-1][2]["is_error"]
    finally:
        await agent.shutdown_runtime()


@pytest.mark.asyncio
@pytest.mark.parametrize("said", ["Half.", "\n".join(f"Point {n}." for n in range(1, 8))], ids=["short", "long"])
async def test_a_stopped_answer_leaves_no_half(tmp_path, said):
    agent, ctl, _ = adapter(tmp_path)
    try:
        await agent.handle_message(make_request(message="first", workdir=tmp_path))
        ctl.emitted.clear()
        ctl.token_noted.clear()
        request = make_request(message=f"say_then_wait:{said}", workdir=tmp_path)
        running = asyncio.create_task(agent.handle_message(request))
        await asyncio.wait_for(ctl.token_noted.wait(), 15)
        assert "".join(agent._sessions[agent.runtime_turn_key(request)].active_turn.reply_chunks) == said
        assert await agent.handle_stop(request)
        await asyncio.wait_for(running, 15)
        assert not ctl.events("assistant") and [opts["level"] for _, _, opts in ctl.events("result")] == ["silent"]
    finally:
        await agent.shutdown_runtime()


@pytest.mark.asyncio
async def test_remote_caller_is_session_stable_and_new_authority_reopens(tmp_path, monkeypatch):
    monkeypatch.setenv("AVIBE_RUN_ID", "inherited-run")
    agent, ctl, _ = adapter(tmp_path)

    def request(message, subject):
        return make_request(
            message=message,
            workdir=tmp_path,
            platform="avibe",
            user_id=f"remote:{subject}",
            platform_specific={
                "task_execution_id": "one-turn-only",
                "message_metadata": {"resource_user_context": {"sub": subject}},
            },
        )

    try:
        await agent.handle_message(request("first", "a"))
        await agent.handle_message(request("caller", "a"))
        before = json.loads(ctl.events("result")[-1][1])
        await agent.handle_message(request("caller", "b"))
        after = json.loads(ctl.events("result")[-1][1])
        assert before["AVIBE_SESSION_ID"] == after["AVIBE_SESSION_ID"] == "ses_1"
        assert after["AVIBE_RUN_ID"] is None and after["AVIBE_CALLER_USER_ID"] is None
        assert after["AVIBE_CALLER_BACKEND"] == BACKEND and after["AVIBE_CALLER_REMOTE"] == "1"
        assert json.loads(before["AVIBE_CALLER_RESOURCE_CONTEXT"])["sub"] == "a"
        assert json.loads(after["AVIBE_CALLER_RESOURCE_CONTEXT"])["sub"] == "b"
    finally:
        await agent.shutdown_runtime()


@pytest.mark.asyncio
async def test_pending_receipt_refuses_turn_before_spawn_and_preserves_retry_reason(tmp_path, monkeypatch):
    from core.native_dispatch_phase import prewrite_failure_evidence, set_dispatch_phase
    from core.process_isolation import fingerprint_process_marker, new_process_identity_marker
    from modules.agents.acp.child_owner import ConfiguredChildOwner, for_controller

    agent, ctl, _ = adapter(tmp_path)
    owner = for_controller(ctl)
    previous = ConfiguredChildOwner(owner.root)
    receipt = previous.prepare(BACKEND, fingerprint_process_marker(new_process_identity_marker()))
    request = make_request(workdir=tmp_path, message="do not dispatch")
    set_dispatch_phase(request.context, "prewrite")
    spawns = []

    async def unexpected_spawn(*args, **kwargs):
        spawns.append(True)
        raise AssertionError("pending receipt must prevent exec")

    try:
        with monkeypatch.context() as patch:
            patch.setattr(asyncio, "create_subprocess_exec", unexpected_spawn)
            await agent.handle_message(request)
        result, = ctl.events("result")
        assert result[2]["terminal_error"] == "assistant_recovery_pending"
        assert prewrite_failure_evidence(request.context) == {
            "reason": "assistant_recovery_pending", "requires_explicit_retry": True,
        }
        assert not spawns and receipt.path.exists()
        owner.sweep()
        assert not receipt.path.exists()
        ctl.emitted.clear()
        await agent.handle_message(make_request(workdir=tmp_path, message="recovery-check"))
        # No peer started for the refused turn. The retry is the first native
        # prompt, so its echo includes Avibe's initial instructions.
        native, = sessions(tmp_path).values()
        first, = native["history"]
        assert first["prompt"].endswith("recovery-check")
        kind, reply, options = ctl.emitted[0]
        assert len(ctl.emitted) == 1 and kind == "result" and not options.get("is_error")
        assert reply == f"echo:{first['prompt']}|model={native['model']}|mode={native['mode']}"
    finally:
        await agent.shutdown_runtime()


@pytest.mark.asyncio
async def test_only_noncontinuable_native_receives_bounded_same_session_history(tmp_path, monkeypatch):
    from config.paths import get_vibe_remote_dir
    from tests.test_session_backend_handoff import _seed_session

    sid = _seed_session(get_vibe_remote_dir(), monkeypatch)
    agent, ctl, _ = adapter(tmp_path, {"agentCapabilities": {}})
    target = {
        "agent_session_target": {"id": sid, "native_session_id": "previous", "agent_backend": BACKEND},
        "delivery_id": "msg-2",
    }
    try:
        await agent.handle_message(make_request(message="new input", workdir=tmp_path, platform_specific=target))
        results = ctl.events("result")
        assert len(results) == 1 and not results[0][2].get("is_error"), results
        prompt = sessions(tmp_path)["sess-1"]["history"][0]["prompt"]
        assert "Done with the lexer" in prompt and "Keep the old CLI flags" not in prompt
        assert prompt.endswith("new input")
    finally:
        await agent.shutdown_runtime()


@pytest.mark.asyncio
async def test_acp_wechat_omits_quick_replies_prompt(tmp_path):
    agent, ctl, _ = adapter(tmp_path)
    try:
        await agent.handle_message(make_request(message="hi", workdir=tmp_path, platform="wechat"))
        prompt = sessions(tmp_path)["sess-1"]["history"][0]["prompt"]
        assert "## Quick-reply buttons" not in prompt
    finally:
        await agent.shutdown_runtime()
