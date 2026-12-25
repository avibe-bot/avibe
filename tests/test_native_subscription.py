"""Handwritten SDK and schema fixtures, not recorded CLI frames or live sign-ins."""

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import select

from modules.agents import native_quota
from modules.agents.codex.quota_windows import Windows
from modules.agents.codex.transport import CodexTransport
from modules.agents.model_hub import ModelHubLaunch, bind_launch
from storage import message_deliveries as store, quota_continuations as quota
from storage.models import agent_sessions, messages
from tests.test_codex_runtime_generations import fake_app_servers  # noqa: F401
from tests.test_quota_episode import _accept, _manager, episode  # noqa: F401
from tests.test_quota_room import SID, room  # noqa: F401

# claude_agent_sdk 0.2.162 _bundled/claude initialize.account schema and producer.
CLAUDE = dict(email="fixture@example.invalid", organization="Fixture", subscriptionType="Claude Max", apiProvider="firstParty")


def _client(account):
    return SimpleNamespace(get_server_info=AsyncMock(return_value={"account": account}))


def _bind(context, backend, channel):
    bind_launch(context, ModelHubLaunch(backend, channel, "fixture-model", "fixture-model", "fixture-model",
                                       source_id="fixture" if channel == "native_cli" else None))


@pytest.mark.parametrize("change", [{"apiProvider": "gateway"}, {"tokenSource": "CLAUDE_CODE_OAUTH_TOKEN"},
                                  {"apiKeySource": "ANTHROPIC_API_KEY"}, {"subscriptionType": "Claude API"},
                                  {"email": None}, {"organization": ""}, {"subscriptionType": ""}])
async def test_unknown_or_non_subscription_claude_is_not_an_account(change):
    assert await native_quota.claude_account(_client({**CLAUDE, **change})) is None


@pytest.mark.parametrize("name", ["ANTHROPIC_BASE_URL", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN",
                                  "CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR", "ANTHROPIC_CUSTOM_HEADERS", "CLAUDE_CODE_USE_BEDROCK"])
async def test_own_claude_account_does_not_override_a_custom_launch(name, tmp_path, monkeypatch):
    path = tmp_path / "settings.json"
    monkeypatch.setattr("vibe.claude_config.get_claude_settings_path", lambda: path)
    client = _client(CLAUDE)
    client.options = SimpleNamespace(env={name: "fixture"})
    with monkeypatch.context() as patch:
        reader = Mock(side_effect=AssertionError("launch already disqualified"))
        patch.setattr("core.handlers.direct_inventory_identity.claude_picker_environment", reader)
        assert await native_quota.claude_account(client) is None
        reader.assert_not_called()
    path.write_text(json.dumps({"env": {name: "fixture"}}))
    client.options.env = {}
    assert await native_quota.claude_account(client) is None
    client.options.env = {name: "", "CLAUDE_CODE_USE_VERTEX": "false"}
    assert await native_quota.claude_account(client) == (CLAUDE["email"], CLAUDE["organization"])


def test_codex_admission_uses_launch_account_not_token_or_inherited_key(tmp_path):
    from tests.test_codex_runtime_generations import _agent

    agent, cwd = _agent(tmp_path)
    env = {"CODEX_HOME": str(tmp_path)}
    agent._codex_runtime_environment = lambda: env

    def account(name, token, **overrides):
        data = dict(auth_mode="chatgpt", tokens=dict(account_id=name, access_token=token))
        (tmp_path / "auth.json").write_text(json.dumps({**data, **overrides}))
        inputs = agent._launch_inputs(cwd)
        assert "subscription" not in inputs.identity
        return inputs.identity["credential"], inputs.subscription

    # openai/codex rust-v0.169.0, codex-rs/config/src/types.rs:138: File is the default.
    original, eligible = account("first", "fixture-1")
    assert eligible and account("first", "fixture-2") == (original, True)
    assert account("other", "fixture-2")[0] != original
    env["OPENAI_API_KEY"] = "fixture"
    assert not agent._launch_inputs(cwd).subscription
    del env["OPENAI_API_KEY"]
    assert not account("first", "fixture-2", auth_mode="apikey")[1]
    assert not account("", "fixture-2")[1]
    for mode in ("file", "auto", "ephemeral", "keyring", "other"):
        (tmp_path / "config.toml").write_text(f'cli_auth_credentials_store = "{mode}"')
        assert account("first", "fixture-2")[1] is (mode == "file")
    (tmp_path / "config.toml").write_text('model_provider = "relay"')
    assert not account("first", "fixture-2")[1]
    (tmp_path / "config.toml").write_text('chatgpt_base_url = "https://example.invalid"')
    assert not account("first", "fixture-2")[1]


@pytest.mark.parametrize("fault", ["admit", "claude", "codex"])
async def test_optional_sign_in_failure_only_blocks_attempts_requiring_that_sign_in(tmp_path, monkeypatch, caplog, fault):
    from core.native_dispatch_phase import set_dispatch_phase
    from tests.test_codex_runtime_generations import _agent

    agent, cwd = _agent(tmp_path)
    agent._codex_runtime_environment = lambda: {"CODEX_HOME": str(tmp_path)}
    broken = RuntimeError("fixture-private")
    backend = "claude" if fault == "claude" else "codex"
    for previous, channel, allowed in ((None, "direct", True), ("hub", "hub", True), ("hub", "native_cli", True),
                                       ("native_cli", "hub", True), ("direct", "direct", False),
                                       ("native_cli", "native_cli", False)):
        context = SimpleNamespace(platform_specific={"turn_token": "work"}, _native_quota_account=("work", "previous"))
        set_dispatch_phase(context, "prewrite")
        _bind(context, backend, channel)
        if previous:
            context.platform_specific["task_trigger_kind"] = "quota_continuation"
            context._native_quota_trial = {} if previous == "hub" else {
                "native_channel": previous, "native_sign_in": "salt:" + "a" * 64,
                "original_route": [backend, "fixture-model"],
            }
        caplog.clear()
        identity = inputs = None
        if fault == "claude":
            client = _client(CLAUDE)
            client.get_server_info.side_effect = broken
            identity = await native_quota.claude_account(client)
        elif fault == "codex":
            monkeypatch.setattr(native_quota, "codex_subscription", Mock(side_effect=broken))
            inputs = agent._launch_inputs(cwd)
        else:
            identity = object()  # cannot be serialized
        assert native_quota.admit(context, identity, codex_inputs=inputs) is allowed
        assert not context._native_quota_account[1]
        assert len(caplog.records) == 1 and "fixture-private" not in caplog.text and not caplog.records[0].exc_info


async def test_standing_eligibility_fault_does_not_replace_the_codex_process(tmp_path, monkeypatch, fake_app_servers):
    from tests.test_codex_runtime_generations import _agent, _request, _server_for

    agent, cwd = _agent(tmp_path)
    agent._codex_runtime_environment = lambda: {"CODEX_HOME": str(tmp_path)}
    (tmp_path / "auth.json").write_text(json.dumps({"auth_mode": "chatgpt", "tokens": {
        "access_token": "fixture", "account_id": "first",
    }}))
    broken = Mock(side_effect=ValueError("fixture-private"))
    with monkeypatch.context() as patch:
        patch.setattr(native_quota, "codex_subscription", broken)
        for i in range(3):
            request = _request(cwd, "s1")
            request.context.platform_specific.update(turn_token=f"ordinary-{i}")
            await agent.handle_message(request)
            server = _server_for(agent, "s1")
            assert server.alive and server.active and not getattr(request.context, "_native_quota_account", None)
            await server.complete(agent._session_mgr.get_thread_id("s1"))
        assert broken.call_count >= 3 and fake_app_servers.started == [server]
    request = _request(cwd, "s1")
    request.context.platform_specific.update(turn_token="recovered")
    await agent.handle_message(request)
    assert request.context._native_quota_account[1] and fake_app_servers.started == [server]
    assert len([1 for method, _ in server.requests if method == "turn/start"]) == 4


def _snapshot(seconds, key="codex", **changes):
    return {"limitId": key, "rateLimitReachedType": "rate_limit_reached",
            "primary": {"usedPercent": 100, "resetsAt": seconds}, **changes}


def _begin(windows):
    return SimpleNamespace(platform_specific={"turn_token": "one"}, _native_quota_account=("one", "sign-in"),
                           _codex_window_start=(windows.epoch, time.monotonic()), _codex_window_reset=None)


@pytest.mark.parametrize("case", ["both", "another", "sparse", "prior", "expired", "far", "missing", "wrong-type",
                                  "credit", "workspace", "spend", "no-window", "switched", "unreached"])
def test_codex_v2_windows_are_per_limit_current_and_exhausted(case):
    windows = Windows()
    seconds = int(time.time()) + 3600

    def observe(snapshot):
        windows.observe("account/rateLimits/updated", {"rateLimits": snapshot})

    observe(_snapshot(seconds + 500, "stale"))
    context = _begin(windows)
    if case != "prior":
        observe(_snapshot(seconds))
    if case in ("both", "another"):
        observe(_snapshot(seconds + 10, "codex" if case == "both" else "different",
                          secondary={"usedPercent": 102, "resetsAt": seconds + 100}))
    elif case == "sparse":
        observe({"limitId": "other", "primary": {"usedPercent": 1}})
    elif case == "switched":
        windows.observe("account/updated", {})
    elif case in ("expired", "far", "missing", "wrong-type"):
        observe(_snapshot({"expired": 1, "far": seconds + 99999999, "missing": None, "wrong-type": str(seconds)}[case]))
    elif case in ("credit", "workspace", "spend", "no-window", "unreached"):
        observe(_snapshot(seconds, **{
            "credit": {"rateLimitReachedType": "workspace_member_credits_depleted"},
            "workspace": {"rateLimitReachedType": "workspace_owner_usage_limit_reached"},
            "spend": {"spendControlReached": True},
            "no-window": {"primary": None, "individualLimit": {"resetsAt": seconds}},
            "unreached": {"primary": {"usedPercent": 99, "resetsAt": seconds}},
        }[case]))
    windows.attach(context)
    if case in ("both", "another", "sparse"):
        assert context._codex_window_reset.timestamp() == seconds + (0 if case == "sparse" else 100)
    else:
        assert context._codex_window_reset is None


@pytest.mark.parametrize("order", ["before", "after", "stale", "absent"])
async def test_codex_worker_uses_only_updates_received_this_turn_before_failure(tmp_path, order):
    transport = CodexTransport(binary="stand-in", cwd=str(tmp_path))
    transport.send_request = AsyncMock()
    seconds = int(time.time()) + 3600
    update = {"method": "account/rateLimits/updated", "params": {"rateLimits": _snapshot(seconds)}}
    failure = {"method": "error", "params": {"turnId": "one", "willRetry": False,
               "error": {"codexErrorInfo": "usageLimitExceeded", "message": "refused"}}}
    done = asyncio.Event()

    async def handle(method, params):
        if method == "error":
            transport.quota_windows.attach(context)
        if method == "turn/completed":
            done.set()

    transport.on_notification(handle)
    if order == "stale":
        await transport._dispatch(update)
    context = _begin(transport.quota_windows)
    if order == "before":
        await transport._dispatch(update)
    await transport._dispatch(failure)
    if order == "after":
        await transport._dispatch(update)
    await transport._dispatch({"method": "turn/completed", "params": {"turn": {"id": "one"}}})
    # Both frames are in the pipe before the worker starts. Receiving a
    # later frame is not permission to use it for the earlier failure.
    worker = asyncio.create_task(transport._notify_worker())
    try:
        await asyncio.wait_for(done.wait(), 1)
        expected = datetime.fromtimestamp(seconds, timezone.utc) if order == "before" else None
        assert context._codex_window_reset == expected
        transport.send_request.assert_not_awaited()
    finally:
        worker.cancel()
        await worker


async def _refuse_claude(controller, context, reset):
    from claude_agent_sdk.types import RateLimitEvent, RateLimitInfo
    from modules.agents.claude_agent import ClaudeAgent
    from tests.test_claude_agent_sessions import _StubController

    agent = ClaudeAgent(_StubController())
    agent.controller.emit_agent_message = controller.emit_agent_message
    agent.controller._get_session_key = controller._get_session_key
    agent.controller.session_turns = controller.session_turns
    agent.record_model_hub_native_failure = AsyncMock()
    agent._remove_ack_reaction = AsyncMock()
    key = "session:fixture"
    agent._pending_requests[key] = [SimpleNamespace(context=context)]

    async def frames():
        info = RateLimitInfo(status="rejected", rate_limit_type="five_hour", resets_at=int(reset.timestamp()) if reset else None)
        yield RateLimitEvent(rate_limit_info=info, uuid="event", session_id="session")
        yield type("ResultMessage", (), {"subtype": "error", "result": "ordinary failure", "is_error": True,
                                         "duration_ms": 1, "api_error_status": 429})()

    # A reused receiver is not the object carrying the request's launch/identity.
    receiver = replace(context, platform_specific={**context.platform_specific, "turn_token": "old"})
    await agent._receive_messages(SimpleNamespace(receive_messages=frames), "session", "fixture", receiver, composite_key=key)


async def _refuse_codex(controller, context, reset):
    from modules.agents.codex.agent import CodexAgent
    from modules.agents.codex.event_handler import CodexEventHandler
    from modules.agents.codex.turn_state import CodexTurnRegistry
    from tests.test_codex_event_handler import _StubAgent

    agent = _StubAgent()
    agent.controller = controller
    agent._turn_registry = CodexTurnRegistry()
    agent._event_handler = CodexEventHandler(agent)
    agent._handle_connection_probe_notification = Mock(return_value=False)
    agent._notification_is_real_progress = Mock(return_value=False)
    agent._schedule_reap = Mock()
    request = SimpleNamespace(base_session_id="session", context=context, started_at=0)
    native_id = "native-" + context.platform_specific["turn_token"]
    agent._turn_registry.register_turn(native_id, request)
    agent._find_request_for_notification = lambda method, params: agent._turn_registry.get_request_for_turn(params["turn"]["id"])
    windows = Windows()
    context._codex_window_start = (windows.epoch, time.monotonic())
    windows.observe("account/rateLimits/updated", {"rateLimits": _snapshot(int(reset.timestamp()) if reset else None)})
    runtime = SimpleNamespace(transport=SimpleNamespace(quota_windows=windows), cwd="fixture")
    agent._extract_turn_id = lambda params: params["turn"]["id"]
    await CodexAgent._on_notification(agent, "turn/completed", {"turn": {"id": native_id, "status": "failed",
                                      "error": {"message": "ordinary failure", "codexErrorInfo": "usageLimitExceeded"}}},
                                      runtime=runtime)


@pytest.mark.parametrize("change", ["earlier", "later", "plan", "account", "mode", "model"])
async def test_later_refusal_can_only_extend_the_same_binding(episode, change):
    engine, _ = episode
    gate = _manager(engine)
    sid = "ses_project"
    gate.controller.resolve_agent_for_context = lambda context: "claude"
    with engine.begin() as conn:
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == sid).values(agent_backend="claude"))
    now = datetime.now(timezone.utc).replace(microsecond=0)
    times = [now + timedelta(hours=2), now + timedelta(hours=1 if change == "earlier" else 3)]
    cuts = []
    for i, reset in enumerate(times):
        context, tid = await _accept(gate, sid, "A" if not i else "B", backend="claude")
        model = "other" if i and change == "model" else "fixture-model"
        mode = "native_cli" if i and change == "mode" else "direct"
        bind_launch(context, ModelHubLaunch("claude", mode, model, model, model, source_id="fixture" if mode == "native_cli" else None))
        account = dict(CLAUDE)
        if i and change == "account":
            account["organization"] = "Another"
        if i and change == "plan":
            account["subscriptionType"] = "Claude Pro"
        assert native_quota.admit(context, await native_quota.claude_account(_client(account)))
        await _refuse_claude(gate.controller, context, reset)
        with engine.connect() as conn:
            owner = quota.pending(conn, sid)
            assert owner
            cuts.append((owner["id"], quota.native_wait(owner)))
    assert cuts[0][0] == cuts[1][0]
    if change in ("mode", "account", "model"):
        assert cuts[0] == cuts[1]
    else:
        assert cuts[1][1]["cut_turn_id"] == tid
        assert cuts[1][1]["not_before"] == max(times).isoformat()
        assert cuts[0][1]["native_sign_in"] == cuts[1][1]["native_sign_in"]


@pytest.mark.parametrize("backend", ["claude", "codex"])
@pytest.mark.parametrize("channel", ["direct", "native_cli"])
async def test_native_failure_through_real_terminal_and_wake(episode, monkeypatch, backend, channel):
    engine, asks = episode
    gate = _manager(engine)
    sid = "ses_project"
    gate.controller.resolve_agent_for_context = lambda context: backend
    with engine.begin() as conn:
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == sid).values(agent_backend=backend))
    now = datetime.now(timezone.utc).replace(microsecond=0)
    for n in range(3):
        if n == 1 and channel == "direct":
            _, other = await _accept(gate, sid, "status?", backend=backend)
            assert gate._terminalize_durable_turn(other, "completed", settled_by="result", evidence_kind="terminal_result")["changed"]
        reset = now + timedelta(hours=n + 1) if n < 2 else None
        monkeypatch.setattr(store, "turn_now_iso", (now + timedelta(hours=n, minutes=1)).isoformat)
        context, tid = await _accept(gate, sid, "go" if not n else None, backend=backend)
        if not n:
            work = tid
        else:
            with engine.connect() as conn:
                note = store.get_turn(conn, tid)["dispatch_text"]
                position = "earlier" if channel == "direct" else "last"
                assert f"Your {position} Turn was cut at" in note and "may have begun to write" in note
                if n == 1:
                    original = note.split("\n")[0]
                else:
                    assert note.split("\n")[0] == original
        _bind(context, backend, channel)
        account = await native_quota.claude_account(_client(CLAUDE)) if backend == "claude" else "synthetic-account"
        if n:
            guard = context._native_quota_trial
            for changed in (None, "another"):
                assert not native_quota.admit(context, changed)
            for damaged in ([], {k: [] for k in guard}, {**guard, "native_sign_in": 42},
                            {**guard, "original_route": [[], {}]}, {k: v for k, v in guard.items() if k != "original_route"}):
                context._native_quota_trial = damaged
                assert not native_quota.admit(context, account)
            person = SimpleNamespace(platform_specific={"turn_token": "person"})
            _bind(person, backend, channel)
            assert native_quota.admit(person, None)
            context._native_quota_trial = guard
            _bind(context, backend, "hub")
            assert native_quota.admit(context, None) is (channel == "native_cli")
            _bind(context, backend, "native_cli" if channel == "direct" else "direct")
            assert not native_quota.admit(context, account)
            _bind(context, backend, channel)
        assert native_quota.admit(context, account)
        refuse = _refuse_claude if backend == "claude" else _refuse_codex
        await refuse(gate.controller, context, reset)
        for _ in range(120):
            with engine.connect() as conn:
                turn = store.get_turn(conn, tid)
                if turn["state"] == "terminal":
                    break
            await asyncio.sleep(0.01)
        assert turn["terminal_outcome"] == "failed"
        with engine.connect() as conn:
            wait = quota.pending(conn, sid)
            notices = conn.execute(select(messages.c.id).where(messages.c.session_id == sid, messages.c.type == "notify")).all()
            if reset:
                assert wait and quota.current_cut(conn, wait)["reset_at"] == reset.isoformat()
                assert len(notices) == 1
                if n:
                    assert quota.native_wait(wait).get("work_turn_id") == work
                assert "fixture@example.invalid" not in str(wait) + str(turn)
            else:
                assert wait is None and len(notices) == 2


async def test_native_room_recut_uses_the_original_ack_after_an_intervening_answer(room, monkeypatch):
    with room.engine.begin() as conn:
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == SID).values(agent_backend="claude"))
    room.controller.resolve_agent_for_context = lambda context: "claude"
    room.controller.scheduled_task_service._failure_notice_route = lambda sid: ("claude", "fixture-model")
    room.controller.model_hub_runtime = SimpleNamespace(turn_mode=lambda backend: "direct")

    async def run(sid, context, text, **kwargs):
        room.current = context
        runtime = "rt-" + kwargs["logical_turn_id"]
        context.platform_specific.update(agent_backend="claude", agent_runtime_turn_token=runtime)
        _bind(context, "claude", "direct")
        assert native_quota.admit(context, "same")
        await room.gate.schedule_native_start(context, backend="claude", runtime_key="base", runtime_turn_id=runtime)

    room.gate._run = run
    now = datetime.now(timezone.utc).replace(microsecond=0)
    monkeypatch.setattr(store, "turn_now_iso", now.isoformat)
    await room.person("finish the report")
    await _refuse_claude(room.controller, room.current, now + timedelta(hours=1))
    await room.flush()
    assert len(room.sends) == 1 and "continues by itself" in room.sends[0][2]
    await room.person("status?")
    other = room.current.platform_specific["turn_token"]
    assert room.gate._terminalize_durable_turn(other, "completed", settled_by="result", evidence_kind="terminal_result")["changed"]
    for n in (1, 2):
        monkeypatch.setattr(store, "turn_now_iso", (now + timedelta(hours=n, minutes=1)).isoformat)
        await room.trial()
        reset = now + timedelta(hours=n + 1)
        await _refuse_claude(room.controller, room.current, reset)
        await room.flush()
        with room.engine.connect() as conn:
            assert quota.current_cut(conn, quota.pending(conn, SID))["reset_at"] == reset.isoformat()
        assert len(room.sends) == 1
    assert quota.cancel_queued(room.engine, SID)
    assert not quota.cancel_queued(room.engine, SID)


@pytest.mark.parametrize("backend", ["claude", "codex"])
@pytest.mark.parametrize("channel", ["direct", "native_cli", "unavailable"])
async def test_rejected_launch_releases_without_writing_and_only_retires_a_changed_binding(episode, monkeypatch, backend, channel):
    from core.native_dispatch_phase import backend_dispatch_attempted, prewrite_failure_evidence, set_dispatch_phase
    from modules.agents.claude_agent import ClaudeAgent
    from modules.agents.codex.agent import CodexAgent
    from modules.agents.codex.event_handler import CodexEventHandler
    from tests.test_claude_agent_sessions import _StubController
    from tests.test_quota_continuation import _claim
    from tests.test_session_delivery_fsm import _context

    engine, _ = episode
    sid = "ses_project"
    gate = _manager(engine)
    gate.controller.resolve_agent_for_context = lambda context: backend
    with engine.begin() as conn:
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == sid).values(agent_backend=backend))
    first, original = await _accept(gate, sid, "go", backend=backend)
    reset = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(hours=1)
    if channel == "unavailable":
        from tests.test_quota_continuation import _cut

        _cut(gate, original, backend=backend)
    else:
        _bind(first, backend, channel)
        assert native_quota.admit(first, "previous")
        await (_refuse_claude if backend == "claude" else _refuse_codex)(gate.controller, first, reset)
    monkeypatch.setattr(store, "turn_now_iso", (reset + timedelta(minutes=1)).isoformat)
    observations, _ = gate.scan_runtime_delivery_recovery(limit=50, occupied=frozenset())
    obs = next(row for row in observations if row.session_id == sid)
    tid = _claim(gate, obs)
    context = _context(sid)
    with engine.connect() as conn:
        turn = store.get_turn(conn, tid)
        gate._prepare_turn_dispatch(context, turn, [store.get_delivery(conn, obs.delivery_id)])
    assert gate._fence_outage_trial_native_start(tid, turn["start_attempt_id"])
    set_dispatch_phase(context, "prewrite")
    if channel != "unavailable":
        _bind(context, backend, channel)
    request = SimpleNamespace(context=context, base_session_id=sid, composite_session_id=sid, session_key=sid,
                              subagent_name=None, subagent_model=None, subagent_reasoning_effort=None,
                              ack_message_id=None, ack_reaction_message_id=None, working_path=".")
    controller = _StubController()
    controller.mark_turn_complete = Mock()
    controller.agent_service = Mock()
    failure = AsyncMock()
    if backend == "claude":
        agent = ClaudeAgent(controller)
        client = _client(CLAUDE)
        client.query = AsyncMock()
        agent.session_handler.get_or_create_claude_session = AsyncMock(return_value=client)
        monkeypatch.setattr("modules.agents.claude_agent.emit_backend_failure", failure)
        active = set()
        agent.session_handler.mark_session_active = active.add
        await agent.handle_message(request)
        client.query.assert_not_awaited()
        assert not active
    else:
        agent = SimpleNamespace(controller=controller, name="codex", _shutting_down=False, _session_mgr=Mock(),
                                ensure_agent_session_id=Mock(), _bind_runtime_agent_session_id=Mock(),
                                _launch_inputs=Mock(return_value=SimpleNamespace(identity={"credential": "other"}, subscription=True)),
                                _acquire_generation=AsyncMock(), _remove_ack_reaction=AsyncMock())
        agent._event_handler = CodexEventHandler(agent)
        monkeypatch.setattr("modules.agents.codex.agent.emit_backend_failure", failure)
        await CodexAgent._handle_message_locked(agent, request, [])
        agent._acquire_generation.assert_not_awaited()
    failure.assert_not_awaited()  # Retire the existing line, not a backend-disabled refusal.
    controller.mark_turn_complete.assert_called_once_with(context)
    controller.agent_service.release_runtime_turn.assert_called_once_with(context)
    assert backend_dispatch_attempted(context) is False
    assert native_quota.sign_in_for_cut(engine, tid, SimpleNamespace()) is None
    await gate._reconcile_durable_runner_release_async(
        tid, cancelled=False, failed=False, prewrite_refused=False, definitive_prewrite_exit=True,
        settled_by=None, terminal_is_error=False, failure_evidence=prewrite_failure_evidence(context),
    )
    with engine.connect() as conn:
        assert store.get_turn(conn, tid)["terminal_outcome"] == "not_written"
        owner = store.get_delivery(conn, obs.delivery_id)
        if channel != "unavailable":
            assert owner["state"] == "retired" and not quota.pending(conn, sid)
            return
        assert owner["state"] == "queued" and quota.current_cut(conn, owner)
        assert store.consecutive_prewrite_start_failures(owner) == 0
        assert not store.requires_explicit_start_retry(owner)
    observations, _ = gate.scan_runtime_delivery_recovery(limit=50, occupied=frozenset())
    assert _claim(gate, next(row for row in observations if row.session_id == sid))


@pytest.mark.parametrize("channel", ["direct", "native_cli"])
async def test_changed_file_account_never_dispatches_even_with_the_old_generation_alive(
    tmp_path, episode, monkeypatch, channel, fake_app_servers,
):
    from core.native_dispatch_phase import prewrite_failure_evidence, set_dispatch_phase
    from tests.test_codex_runtime_generations import _agent, _launch, _request, _Router, _server_for

    engine, _ = episode
    sid = "ses_project"
    gate = _manager(engine)
    gate.controller.resolve_agent_for_context = lambda context: "codex"
    with engine.begin() as conn:
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == sid).values(agent_backend="codex"))
    router = _Router()
    router.launches["fixture-model"] = _launch("fixture-model", channel)
    agent, cwd = _agent(tmp_path, router=router)
    agent._codex_runtime_environment = lambda: {"CODEX_HOME": str(tmp_path)}

    def login(name):
        (tmp_path / "auth.json").write_text(json.dumps({"auth_mode": "chatgpt", "tokens": {
            "access_token": "fixture", "account_id": name,
        }}))

    login("first")
    request = _request(cwd, sid, "fixture-model")
    request.context, tid = await _accept(gate, sid, "go", backend="codex")
    await agent.handle_message(request)
    old = _server_for(agent, sid)
    assert old and old.alive and old.active
    reset = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(hours=1)
    await _refuse_codex(gate.controller, request.context, reset)
    await old.complete(agent._session_mgr.get_thread_id(sid))
    sent = list(old.requests)
    with engine.connect() as conn:
        wait = quota.native_wait(quota.pending(conn, sid))
        assert wait["cut_turn_id"] == tid
    login("other")
    retry = _request(cwd, sid, "fixture-model")
    retry.context._native_quota_trial = wait
    retry.context.platform_specific.update(task_trigger_kind="quota_continuation", turn_token="retry")
    set_dispatch_phase(retry.context, "prewrite")
    await agent.handle_message(retry)
    assert old.alive and fake_app_servers.started == [old] and old.requests == sent
    assert prewrite_failure_evidence(retry.context).get("reason") == "native_binding_changed"
    # Even completely damaged evidence stops only that attempt, not the next person's input.
    damaged = _request(cwd, sid, "fixture-model")
    damaged.context._native_quota_trial = dict.fromkeys(wait, [])
    damaged.context.platform_specific.update(task_trigger_kind="quota_continuation", turn_token="damaged")
    set_dispatch_phase(damaged.context, "prewrite")
    await agent.handle_message(damaged)
    assert prewrite_failure_evidence(damaged.context).get("retire_input") is True
    assert old.requests == sent and fake_app_servers.started == [old]
    await agent.handle_message(_request(cwd, sid, "fixture-model"))
    successor = _server_for(agent, sid)
    assert successor is not old and successor.active
