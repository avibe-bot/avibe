"""Tests for ``OpenCodeAgent.restore_active_polls`` durable identity recovery.

On controller restart, durable Turn ownership stays running while OpenCode
rebuilds its logical/runtime/native mapping. The restored poll must publish that
mapping before Delivery reconciliation and then wait for the recovery-complete
barrier. Legacy polls without durable Turn history still restore their status
projection. These tests lock that:

* an avibe poll → ``controller.set_agent_status(session_id, "running")``;
* an IM poll → NO status write (only avibe sessions get a dot).
"""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from config.v2_sessions import ActivePollInfo  # noqa: E402
from core.services.agent_steering import SteerOutcome, SteerRequest, active_steer_identity, steer_active_turn  # noqa: E402
from modules.agents.opencode.agent import OpenCodeAgent  # noqa: E402
from tests.opencode_generation_fakes import FakeBinding, serve_opencode_agent  # noqa: E402


ATTEMPT_ID = "atm_1234567890abcdef1234567890abcdef"
NATIVE_PART_ID = "prt_1234567890abcdef1234567890abcdef"

from tests.test_session_delivery_fsm import managers, _fsm_schema_template  # noqa: F401 -- fixture dependencies


def _make_poll(*, platform: str, base_session_id: str, opencode_session_id: str) -> ActivePollInfo:
    return ActivePollInfo(
        opencode_session_id=opencode_session_id,
        base_session_id=base_session_id,
        channel_id="chan",
        thread_id="thread",
        settings_key="key",
        working_path="/tmp/work",
        platform=platform,
    )


def _build_agent(active_polls: dict[str, ActivePollInfo], *, language: str = "en"):
    """Assemble an ``OpenCodeAgent`` with the minimal collaborators
    ``restore_active_polls`` touches, plus a controller that records
    ``set_agent_status`` writes."""
    status_writes: list[tuple[str, str]] = []
    removed: list[str] = []
    request_sessions: list[tuple[str, str, str, str]] = []
    prompt_calls: list[dict] = []
    inactive_runs: list[str] = []

    class _Server:
        def __init__(self):
            self.messages = [{"info": {"role": "assistant", "time": {}}}]
            self.messages_error = None
            self.status = {"type": "busy"}
            self.status_error = None
            self.mark_run_active_error = None
            self.mark_run_inactive_error = None

        async def list_messages(self, session_id, directory):
            # One in-progress assistant message → the session is "still active",
            # so the poll is restored (not pruned as stale).
            if self.messages_error is not None:
                raise self.messages_error
            return list(self.messages)

        async def mark_run_active(self, session_id):
            if self.mark_run_active_error is not None:
                raise self.mark_run_active_error
            return None

        async def mark_run_inactive(self, session_id):
            if self.mark_run_inactive_error is not None:
                raise self.mark_run_inactive_error
            inactive_runs.append(session_id)
            return None

        async def get_session_status(self, session_id, directory):
            if self.status_error is not None:
                raise self.status_error
            return self.status

        async def prompt_async(self, **kwargs):
            prompt_calls.append(kwargs)

    class _PollLoop:
        async def run_restored_poll_loop(self, poll_info, server):
            return True

        async def remove_restored_ack(self, poll_info):
            return None

    class _SessionManager:
        def __init__(self):
            self.request_sessions = {}
            self.locks = {}

        def get_session_lock(self, session_id):
            return self.locks.setdefault(session_id, asyncio.Lock())

        def set_request_session(self, *args):
            request_sessions.append(args)
            self.request_sessions[args[0]] = args[1:]
            return None

        def get_request_session(self, base_session_id):
            return self.request_sessions.get(base_session_id)

        def pop_request_session(self, *args):
            return self.request_sessions.pop(args[0], None)

    class _Sessions:
        def __init__(self):
            self.update_errors: list[Exception] = []

        def get_active_poll(self, session_id):
            return active_polls.get(session_id)

        def get_all_active_polls(self):
            return dict(active_polls)

        def update_active_poll_state(self, session_id, *, processing_indicator):
            if self.update_errors:
                raise self.update_errors.pop(0)
            if session_id in active_polls:
                active_polls[session_id].processing_indicator = processing_indicator

        def remove_active_poll(self, session_id):
            active_polls.pop(session_id, None)
            removed.append(session_id)

        def remove_active_poll_if_owner(self, session_id, expected_owner):
            from storage.sessions_service import normalize_poll_owner

            current = active_polls.get(session_id)
            if current is None:
                return True
            if normalize_poll_owner(current) != normalize_poll_owner(expected_owner):
                return False
            self.remove_active_poll(session_id)
            return True

    class _Controller:
        def __init__(self):
            from core.processing_indicator import ProcessingIndicatorService
            from core.session_turns import SessionTurnManager

            self.config = SimpleNamespace(language=language)
            self.processing_indicator = ProcessingIndicatorService(self)
            # The restore path re-marks running via the turn owner, which delegates
            # to set_agent_status — wire a real manager so the full path is exercised.
            self.session_turns = SessionTurnManager(self)

        def set_agent_status(self, session_id, status):
            status_writes.append((session_id, status))

    agent = OpenCodeAgent.__new__(OpenCodeAgent)
    agent.controller = _Controller()
    agent.sessions = _Sessions()
    agent._poll_loop = _PollLoop()
    agent._session_manager = _SessionManager()
    agent._active_requests = {}
    agent._user_stopped_sessions = set()
    agent._steering_states = {}
    agent._restored_poll_servers = {}
    agent._settling_request_tasks = set()
    agent._restore_lock = asyncio.Lock()
    agent._polls_awaiting_restore = set()

    server = _Server()
    serve_opencode_agent(agent, server)
    agent.controller.agent_service = SimpleNamespace(agents={"opencode": agent}, _turn_gates={})
    agent._test_prompt_calls = prompt_calls
    agent._test_inactive_runs = inactive_runs
    agent._test_server = server
    return agent, status_writes, removed, request_sessions


@pytest.mark.parametrize("speaks", [True, False])
def test_restore_rebinds_persisted_remote_caller_context(monkeypatch, speaks) -> None:
    monkeypatch.setattr("modules.agents.opencode.poll_loop._speaks", lambda turn_id: speaks and turn_id == "turn-restored")
    poll = _make_poll(platform="avibe", base_session_id="ses_wb", opencode_session_id="oc-1")
    turn_id = "turn-restored"
    poll.processing_indicator = {
        "opencode_native_steering": {"target_session_id": "ses_wb", "logical_turn_id": turn_id},
        "platform": "avibe",
        "user_id": "remote:user-1",
        "opencode_caller_context_env": {
            "AVIBE_SESSION_ID": "ses_wb",
            "AVIBE_CALLER_PLATFORM": "avibe",
            "AVIBE_CALLER_USER_ID": "remote:user-1",
            "AVIBE_CALLER_REMOTE": "1",
            "AVIBE_CALLER_RESOURCE_CONTEXT": '{"sub":"user-1"}',
            "IGNORED_ENV": "must-not-pass",
            "AVIBE_CALLER_SESSION_PROOF": "stale-process-proof",
        },
        "opencode_managed_skill_project_base": "/tmp",
        "opencode_managed_skill_builtin_catalog": {
            "root": "/old-avibe-home/builtin-skills",
        },
    }
    agent, _, _, _ = _build_agent({"oc-1": poll})
    binding_path = "/old-avibe-home/runtime/opencode_caller_context.json"
    agent._test_server.caller_context_binding_path = lambda: binding_path
    bound: list[dict] = []
    unbound: list[tuple[str, str, str]] = []

    def bind(session_id, payload, **kwargs):
        bound.append({"session_id": session_id, "payload": payload, **kwargs})
        return True

    def unbind(session_id, *, binding_token, path):
        unbound.append((session_id, binding_token, path))
        return True

    monkeypatch.setattr("modules.agents.opencode.agent.bind_caller_context_session", bind)
    monkeypatch.setattr("modules.agents.opencode.agent.unbind_caller_context_session", unbind)

    async def run() -> int:
        restored = await agent.restore_active_polls()
        await asyncio.gather(*agent._active_requests.values())
        return restored

    assert asyncio.run(run()) == 1
    assert len(bound) == 1
    assert bound[0]["session_id"] == "oc-1"
    assert bound[0]["payload"] is None
    assert bound[0]["path"] == binding_path
    assert bound[0]["extra_env"]["AVIBE_CALLER_RESOURCE_CONTEXT"] == '{"sub":"user-1"}'
    assert bound[0]["extra_env"]["AVIBE_SKILL_PROJECT_BASE"] == str(Path("/tmp").resolve())
    assert "AVIBE_BUILTIN_SKILLS_SNAPSHOT_ID" not in bound[0]["extra_env"]
    assert bound[0]["extra_env"]["AVIBE_BUILTIN_SKILLS_ROOT"] == (
        "/old-avibe-home/builtin-skills"
    )
    # A Turn that speaks by sending goes on speaking.
    assert bound[0]["extra_env"].get("AVIBE_SPEECH_CALL") == ("turn" if speaks else None)
    assert "IGNORED_ENV" not in bound[0]["extra_env"]
    assert "AVIBE_CALLER_SESSION_PROOF" not in bound[0]["extra_env"]
    assert unbound == [("oc-1", bound[0]["binding_token"], binding_path)]


def test_restore_rebinds_an_explicitly_disabled_builtin_catalog(monkeypatch) -> None:
    poll = _make_poll(platform="avibe", base_session_id="ses_wb", opencode_session_id="oc-1")
    poll.processing_indicator = {
        "platform": "avibe",
        "user_id": "remote:user-1",
        "opencode_caller_context_env": {
            "AVIBE_SESSION_ID": "ses_wb",
            "AVIBE_CALLER_PLATFORM": "avibe",
            "AVIBE_CALLER_USER_ID": "remote:user-1",
            "AVIBE_CALLER_REMOTE": "1",
        },
        "opencode_managed_skill_builtin_catalog": {"root": ""},
    }
    agent, _, _, _ = _build_agent({"oc-1": poll})
    bound: list[dict] = []

    def bind(session_id, payload, **kwargs):
        bound.append({"session_id": session_id, "payload": payload, **kwargs})
        return True

    monkeypatch.setattr("modules.agents.opencode.agent.bind_caller_context_session", bind)
    monkeypatch.setattr(
        "modules.agents.opencode.agent.unbind_caller_context_session",
        lambda *args, **kwargs: True,
    )

    async def run() -> int:
        restored = await agent.restore_active_polls()
        await asyncio.gather(*agent._active_requests.values())
        return restored

    assert asyncio.run(run()) == 1
    assert bound[0]["extra_env"]["AVIBE_BUILTIN_SKILLS_ROOT"] == ""


def test_restore_disables_an_invalid_persisted_builtin_catalog(monkeypatch) -> None:
    poll = _make_poll(platform="avibe", base_session_id="ses_wb", opencode_session_id="oc-1")
    poll.processing_indicator = {
        "platform": "avibe",
        "user_id": "remote:user-1",
        "opencode_caller_context_env": {
            "AVIBE_SESSION_ID": "ses_wb",
            "AVIBE_CALLER_PLATFORM": "avibe",
            "AVIBE_CALLER_USER_ID": "remote:user-1",
            "AVIBE_CALLER_REMOTE": "1",
        },
        "opencode_managed_skill_builtin_catalog": {"root": "relative-catalog"},
    }
    agent, _, _, _ = _build_agent({"oc-1": poll})
    bound: list[dict] = []

    def bind(session_id, payload, **kwargs):
        bound.append({"session_id": session_id, "payload": payload, **kwargs})
        return True

    monkeypatch.setattr("modules.agents.opencode.agent.bind_caller_context_session", bind)
    monkeypatch.setattr(
        "modules.agents.opencode.agent.unbind_caller_context_session",
        lambda *args, **kwargs: True,
    )

    async def run() -> int:
        restored = await agent.restore_active_polls()
        await asyncio.gather(*agent._active_requests.values())
        return restored

    assert asyncio.run(run()) == 1
    assert bound[0]["extra_env"]["AVIBE_BUILTIN_SKILLS_ROOT"] == ""


def test_restore_disables_a_malformed_persisted_builtin_catalog(monkeypatch) -> None:
    poll = _make_poll(platform="avibe", base_session_id="ses_wb", opencode_session_id="oc-1")
    poll.processing_indicator = {
        "platform": "avibe",
        "user_id": "remote:user-1",
        "opencode_caller_context_env": {
            "AVIBE_SESSION_ID": "ses_wb",
            "AVIBE_CALLER_PLATFORM": "avibe",
            "AVIBE_CALLER_USER_ID": "remote:user-1",
            "AVIBE_CALLER_REMOTE": "1",
        },
        "opencode_managed_skill_builtin_catalog": {"root": None},
    }
    agent, _, _, _ = _build_agent({"oc-1": poll})
    bound: list[dict] = []

    def bind(session_id, payload, **kwargs):
        bound.append({"session_id": session_id, "payload": payload, **kwargs})
        return True

    monkeypatch.setattr("modules.agents.opencode.agent.bind_caller_context_session", bind)
    monkeypatch.setattr(
        "modules.agents.opencode.agent.unbind_caller_context_session",
        lambda *args, **kwargs: True,
    )

    async def run() -> int:
        restored = await agent.restore_active_polls()
        await asyncio.gather(*agent._active_requests.values())
        return restored

    assert asyncio.run(run()) == 1
    assert bound[0]["extra_env"]["AVIBE_BUILTIN_SKILLS_ROOT"] == ""


def test_restore_binding_failure_does_not_strand_durable_poll(monkeypatch) -> None:
    poll = _make_poll(platform="avibe", base_session_id="ses_wb", opencode_session_id="oc-1")
    agent, _, removed, _ = _build_agent({"oc-1": poll})
    attempts = 0

    def fail_bind(*_args, **_kwargs):
        nonlocal attempts
        attempts += 1
        raise OSError("temporary binding failure")

    monkeypatch.setattr(
        "modules.agents.opencode.agent.bind_caller_context_session",
        fail_bind,
    )

    async def run() -> int:
        restored = await agent.restore_active_polls()
        await asyncio.gather(*agent._active_requests.values())
        return restored

    assert asyncio.run(run()) == 1
    assert attempts == 3
    assert removed == ["oc-1"]


async def _wait_for_binding_retry(attempt_count: Callable[[], int]) -> None:
    # Binding runs in an executor; yielding a fixed number of loop turns does
    # not give the worker a predictable amount of time to run.
    try:
        async with asyncio.timeout(10):
            while attempt_count() < 4:
                await asyncio.sleep(0.01)
    except TimeoutError as exc:
        raise AssertionError("restored binding was not retried") from exc


def test_restore_retries_binding_for_the_active_poll_lifetime(monkeypatch) -> None:
    poll = _make_poll(platform="avibe", base_session_id="ses_wb", opencode_session_id="oc-1")
    turn_id = "turn-restored"
    poll.processing_indicator = {
        "opencode_native_steering": {"target_session_id": "ses_wb", "logical_turn_id": turn_id},
        "opencode_caller_context_env": {"AVIBE_SESSION_ID": "ses_wb"},
    }
    agent, _, _, _ = _build_agent({"oc-1": poll})
    attempts = 0
    unbound: list[str] = []

    def bind(*_args, **_kwargs):
        nonlocal attempts
        assert _kwargs["extra_env"]["AVIBE_SESSION_ID"] == "ses_wb"
        assert "AVIBE_CALLER_SESSION_PROOF" not in poll.processing_indicator["opencode_caller_context_env"]

        attempts += 1
        if attempts < 4:
            raise OSError("temporary binding failure")
        return True

    class _WaitForBindingPollLoop:
        async def run_restored_poll_loop(self, _poll_info, _server):
            await _wait_for_binding_retry(lambda: attempts)
            return True

        async def remove_restored_ack(self, _poll_info):
            return None

    monkeypatch.setattr("modules.agents.opencode.agent.bind_caller_context_session", bind)
    monkeypatch.setattr(
        "modules.agents.opencode.agent.unbind_caller_context_session",
        lambda session_id, **_kwargs: unbound.append(session_id) or True,
    )
    monkeypatch.setattr(
        "modules.agents.opencode.agent._CALLER_CONTEXT_BINDING_RETRY_SECONDS",
        0,
    )
    agent._poll_loop = _WaitForBindingPollLoop()

    async def run() -> int:
        restored = await agent.restore_active_polls()
        await asyncio.gather(*agent._active_requests.values())
        return restored

    assert asyncio.run(run()) == 1
    assert attempts == 4
    assert unbound == ["oc-1"]


def test_restore_delayed_binding_does_not_replace_a_newer_turn(monkeypatch) -> None:
    poll = _make_poll(platform="avibe", base_session_id="ses_wb", opencode_session_id="oc-1")
    agent, _, _, _ = _build_agent({"oc-1": poll})
    attempts: list[dict] = []

    def bind(*_args, **kwargs):
        attempts.append(kwargs)
        if len(attempts) <= 3:
            raise OSError("temporary binding failure")
        return False

    class _WaitForConditionalAttemptPollLoop:
        async def run_restored_poll_loop(self, _poll_info, _server):
            await _wait_for_binding_retry(lambda: len(attempts))
            return True

        async def remove_restored_ack(self, _poll_info):
            return None

    monkeypatch.setattr("modules.agents.opencode.agent.bind_caller_context_session", bind)
    monkeypatch.setattr(
        "modules.agents.opencode.agent._CALLER_CONTEXT_BINDING_RETRY_SECONDS",
        0,
    )
    agent._poll_loop = _WaitForConditionalAttemptPollLoop()

    async def run() -> int:
        restored = await agent.restore_active_polls()
        await asyncio.gather(*agent._active_requests.values())
        return restored

    assert asyncio.run(run()) == 1
    assert len(attempts) == 4
    assert "replace_existing" not in attempts[2]
    assert attempts[3]["replace_existing"] is False


def test_restore_registration_failure_terminalizes_exact_owner_before_release() -> None:
    poll = _make_poll(platform="avibe", base_session_id="ses_wb", opencode_session_id="oc-1")
    poll.processing_indicator = {
        "platform": "avibe",
        "opencode_native_steering": {
            "target_session_id": "ses_wb",
            "logical_turn_id": "turn-restore-failed",
        },
    }
    agent, _, removed, _ = _build_agent({"oc-1": poll})
    agent._test_server.mark_run_active_error = RuntimeError("registration failed")
    failed: list[tuple[str, str, str]] = []

    def _fail(turn_id: str, *, backend: str, reason: str) -> bool:
        failed.append((turn_id, backend, reason))
        return True

    agent.controller.session_turns.fail_restored_backend_turn = _fail

    assert asyncio.run(agent.restore_active_polls()) == 0
    assert failed == [("turn-restore-failed", "opencode", "poll_registration_failed")]
    assert removed == ["oc-1"]
    assert agent._active_requests == {}


def test_restore_registration_failure_keeps_poll_if_terminal_write_fails() -> None:
    poll = _make_poll(platform="avibe", base_session_id="ses_wb", opencode_session_id="oc-1")
    poll.processing_indicator = {
        "platform": "avibe",
        "opencode_native_steering": {
            "target_session_id": "ses_wb",
            "logical_turn_id": "turn-restore-failed",
        },
    }
    agent, _, removed, _ = _build_agent({"oc-1": poll})
    agent._test_server.mark_run_active_error = RuntimeError("registration failed")

    def _fail(*_args, **_kwargs):
        raise RuntimeError("terminal write failed")

    agent.controller.session_turns.fail_restored_backend_turn = _fail

    assert asyncio.run(agent.restore_active_polls()) == 0
    assert removed == []
    assert agent._active_requests == {}


def test_restore_im_registration_failure_retries_before_releasing_poll() -> None:
    poll = _make_poll(platform="slack", base_session_id="C123:thread", opencode_session_id="oc-im")
    agent, _, removed, _ = _build_agent({"oc-im": poll})
    attempts = 0
    poll_started = asyncio.Event()
    release_poll = asyncio.Event()

    async def _flaky_mark_run_active(_session_id: str) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("temporary registration failure")

    class _HeldPollLoop:
        async def run_restored_poll_loop(self, _poll_info, _server):
            poll_started.set()
            await release_poll.wait()

        async def remove_restored_ack(self, _poll_info):
            return None

    agent._test_server.mark_run_active = _flaky_mark_run_active
    agent._poll_loop = _HeldPollLoop()

    async def _run() -> int:
        restored = await agent.restore_active_polls()
        if restored != 1:
            return restored
        await asyncio.wait_for(poll_started.wait(), timeout=1)
        task = agent._active_requests[poll.base_session_id]
        assert not task.done()
        release_poll.set()
        await task
        return restored

    assert asyncio.run(_run()) == 1
    assert attempts == 2
    assert removed == []


def test_restored_poll_exposes_the_persisted_guarded_steering_owner() -> None:
    poll = _make_poll(platform="avibe", base_session_id="ses_wb", opencode_session_id="oc-1")
    poll.model_dict = {
        "providerID": "avibe-model-hub-runtime",
        "modelID": "openai/gpt-5",
    }
    poll.reasoning_effort = "high"
    poll.processing_indicator = {
        "platform": "avibe",
        "model_hub_display_model": {
            "providerID": "openai",
            "modelID": "gpt-5",
        },
        "opencode_native_steering": {
            "target_session_id": "ses_wb",
            "logical_turn_id": "logical-restored",
            "agent": "build",
            "system": "restored system prompt",
        },
    }
    agent, _, _, _ = _build_agent({"oc-1": poll})
    poll_started = asyncio.Event()
    release_poll = asyncio.Event()
    recovery_complete = asyncio.Event()
    agent.controller._delivery_recovery_complete = recovery_complete

    class _HeldPollLoop:
        async def run_restored_poll_loop(self, poll_info, server):
            poll_started.set()
            await release_poll.wait()

        async def remove_restored_ack(self, poll_info):
            return None

    agent._poll_loop = _HeldPollLoop()

    async def _run():
        restored = await agent.restore_active_polls()
        assert not poll_started.is_set()
        identity = active_steer_identity(
            agent.controller,
            "opencode",
            "ses_wb",
            expected_logical_turn_id="logical-restored",
        )
        assert identity is not None
        reconciliation_message = agent._steering_states[
            "ses_wb"
        ].idle_reconciliation_message
        assert "openai" in reconciliation_message
        assert "gpt-5" in reconciliation_message
        assert "avibe-model-hub-runtime" not in reconciliation_message
        recovery_complete.set()
        await poll_started.wait()
        receipt = await steer_active_turn(
            agent.controller,
            "opencode",
            SteerRequest(
                target_session_id="ses_wb",
                expected_logical_turn_id=identity[0],
                expected_native_turn_id=identity[1],
                text="补充：`keep exact`",
            ),
        )
        release_poll.set()
        await asyncio.gather(*agent._active_requests.values())
        return restored, receipt

    restored, receipt = asyncio.run(_run())

    assert restored == 1
    assert receipt.outcome is SteerOutcome.ACCEPTED
    assert agent._test_prompt_calls == [
        {
            "session_id": "oc-1",
            "directory": "/tmp/work",
            "text": "补充：`keep exact`",
            "agent": "build",
            "model": {
                "providerID": "avibe-model-hub-runtime",
                "modelID": "openai/gpt-5",
            },
            "reasoning_effort": "high",
            "system": "restored system prompt",
            "tools": {"question": False, "skill": False},
        }
    ]


@pytest.mark.parametrize("anchor", ["ses_wb", "avibe_old:session_ses_wb"])
def test_restore_publishes_workbench_status_after_native_identity_registration(anchor) -> None:
    poll = _make_poll(platform="avibe", base_session_id=anchor, opencode_session_id="oc-1")
    if anchor != "ses_wb":
        poll.processing_indicator = {"opencode_native_steering": {"target_session_id": "ses_wb"}}
    agent, _, _, _ = _build_agent({"oc-1": poll})
    observed = []

    def restore_running(session_id: str) -> None:
        observed.append((session_id, anchor in agent._active_requests,
                         agent._session_manager.get_request_session(anchor) is not None))

    agent.controller.session_turns.restore_running = restore_running

    async def _run() -> int:
        restored = await agent.restore_active_polls()
        await asyncio.gather(*agent._active_requests.values())
        return restored

    assert asyncio.run(_run()) == 1
    assert observed == [("ses_wb", True, True)]


def test_restore_preserves_durable_poll_when_verification_is_temporarily_unavailable() -> None:
    poll = _make_poll(
        platform="avibe",
        base_session_id="ses_wb",
        opencode_session_id="oc-unknown",
    )
    poll.processing_indicator = {
        "platform": "avibe",
        "delivery_start_attempt_id": ATTEMPT_ID,
        "opencode_native_steering": {
            "target_session_id": "ses_wb",
            "logical_turn_id": "turn-unknown",
        },
    }
    agent, _, removed, _ = _build_agent({"oc-unknown": poll})
    agent._test_server.messages_error = TimeoutError("temporary verification failure")

    class _RecoveredPollLoop:
        async def run_restored_poll_loop(self, poll_info, server):
            agent._test_server.messages_error = None

        async def remove_restored_ack(self, poll_info):
            raise AssertionError("unknown verification must not retire the durable poll")

    agent._poll_loop = _RecoveredPollLoop()

    async def _run() -> int:
        restored = await agent.restore_active_polls()
        await asyncio.gather(*agent._active_requests.values())
        return restored

    assert asyncio.run(_run()) == 1
    assert removed == []


def test_restore_rebuilds_completed_exact_start_attempt() -> None:
    poll = _make_poll(
        platform="avibe",
        base_session_id="ses_wb",
        opencode_session_id="oc-1",
    )
    poll.processing_indicator = {
        "platform": "avibe",
        "delivery_start_attempt_id": ATTEMPT_ID,
        "opencode_native_steering": {
            "target_session_id": "ses_wb",
            "logical_turn_id": "logical-start",
        },
    }
    agent, _, removed, _ = _build_agent({"oc-1": poll})
    agent._test_server.messages = [
        {
            "info": {"id": "native-start-user", "role": "user", "time": {}},
            "parts": [{"id": NATIVE_PART_ID, "type": "text", "text": "hello"}],
        },
        {
            "info": {
                "id": "assistant-done",
                "role": "assistant",
                "time": {"completed": 1},
                "finish": "stop",
            }
        },
    ]
    agent._test_server.status = {"type": "idle"}
    poll_started = asyncio.Event()
    release_poll = asyncio.Event()
    recovery_complete = asyncio.Event()
    agent.controller._delivery_recovery_complete = recovery_complete

    class _HeldPollLoop:
        async def run_restored_poll_loop(self, _poll_info, _server):
            poll_started.set()
            await release_poll.wait()

        async def remove_restored_ack(self, _poll_info):
            return None

    agent._poll_loop = _HeldPollLoop()

    async def _run() -> int:
        restored = await agent.restore_active_polls()
        identity = active_steer_identity(
            agent.controller,
            "opencode",
            "ses_wb",
            expected_logical_turn_id="logical-start",
        )
        assert identity is not None
        recovery_complete.set()
        await poll_started.wait()
        release_poll.set()
        await asyncio.gather(*agent._active_requests.values())
        return restored

    assert asyncio.run(_run()) == 1
    assert removed == []


def test_restore_reconciles_definitive_missing_start_attempt() -> None:
    poll = _make_poll(
        platform="avibe",
        base_session_id="ses_wb",
        opencode_session_id="oc-1",
    )
    poll.processing_indicator = {
        "platform": "avibe",
        "delivery_start_attempt_id": ATTEMPT_ID,
        "opencode_native_steering": {
            "target_session_id": "ses_wb",
            "logical_turn_id": "logical-missing",
        },
    }
    polls = {"oc-1": poll}
    agent, _, removed, _ = _build_agent(polls)
    successor = _make_poll(platform="avibe", base_session_id="ses_wb", opencode_session_id="oc-1")
    starts = []

    async def admit_successor():
        async with agent._session_manager.get_session_lock("ses_wb"):
            polls["oc-1"] = successor

    agent._test_server.messages = []
    agent._test_server.status = {"type": "idle"}
    reconciled: list[tuple[str, str, str]] = []

    async def _reconcile(turn_id: str, attempt_id: str, *, backend: str) -> bool:
        reconciled.append((turn_id, attempt_id, backend))
        # The same native session is reused. Deferred deletion after an async
        # settlement must not erase the poll persisted by the next request.
        starts.append(asyncio.create_task(admit_successor()))
        await asyncio.sleep(0)
        return True

    agent.controller.session_turns.reconcile_start_attempt_not_written = _reconcile

    async def restore():
        assert await agent.restore_active_polls() == 0
        await asyncio.gather(*starts)

    asyncio.run(restore())
    assert polls.get("oc-1") is successor
    assert reconciled == [("logical-missing", ATTEMPT_ID, "opencode")]
    assert removed == ["oc-1"]
    assert agent._test_inactive_runs == ["oc-1"]


@pytest.mark.asyncio
async def test_restore_cannot_delete_a_poll_registered_after_the_first_owner_check() -> None:
    old = _make_poll(platform="avibe", base_session_id="ses_wb", opencode_session_id="oc-1")
    old.processing_indicator = {"opencode_native_steering": {"logical_turn_id": "old"}}
    successor = _make_poll(platform="avibe", base_session_id="ses_wb", opencode_session_id="oc-1")
    polls = {"oc-1": old}
    agent, _, removed, _ = _build_agent(polls)
    agent._pending_poll_deletes = {}
    admitted, publish, published = asyncio.Event(), asyncio.Event(), asyncio.Event()
    starts = []

    async def process(_request):
        admitted.set()
        await publish.wait()
        polls["oc-1"] = successor
        published.set()

    async def read_status(_turn_id):
        starts.append(asyncio.create_task(agent.handle_message(SimpleNamespace(base_session_id="ses_wb"))))
        await admitted.wait()
        return "terminal", "accepted"

    remove = agent._remove_active_poll_off_loop

    async def delete_after_publish(sid):
        # A newly admitted request can write outside the Session lock, even
        # between the retry's comparison with the old poll and its deletion.
        publish.set()
        await published.wait()
        await remove(sid)

    agent._process_message = process
    agent.controller.session_turns.read_turn_status_async = read_status
    agent._remove_active_poll_off_loop = delete_after_publish
    try:
        assert await asyncio.wait_for(agent.restore_active_polls(), 2) == 0
    finally:
        publish.set()
        await asyncio.gather(*starts)
    assert polls.get("oc-1") is successor and not removed


def test_restore_keeps_accepted_steer_with_post_assistant_user_evidence() -> None:
    poll = _make_poll(platform="avibe", base_session_id="ses_wb", opencode_session_id="oc-1")
    poll.baseline_message_ids = ["old-message"]
    agent, _, removed, _ = _build_agent({"oc-1": poll})
    agent._test_server.messages = [
        {
            "info": {
                "id": "primary-assistant",
                "role": "assistant",
                "time": {"completed": 1},
                "finish": "stop",
            }
        },
        {"info": {"id": "steer-user", "role": "user", "time": {}}, "parts": []},
    ]
    agent._test_server.status = {"type": "idle"}
    reconciled_messages: list[dict] = []

    class _ReconcilePollLoop:
        async def run_restored_poll_loop(self, poll_info, server):
            reconciled_messages.extend(
                await server.list_messages(
                    poll_info.opencode_session_id,
                    poll_info.working_path,
                )
            )

        async def remove_restored_ack(self, poll_info):
            return None

    agent._poll_loop = _ReconcilePollLoop()

    async def _run():
        restored = await agent.restore_active_polls()
        await asyncio.gather(*agent._active_requests.values())
        return restored

    assert asyncio.run(_run()) == 1
    assert removed == []
    assert reconciled_messages[-1]["info"]["error"]["name"] == (
        "NativeSessionEndedBeforeResult"
    )


def test_restore_does_not_treat_initial_user_prompt_as_steer_evidence() -> None:
    poll = _make_poll(platform="avibe", base_session_id="ses_wb", opencode_session_id="oc-1")
    agent, _, removed, _ = _build_agent({"oc-1": poll})
    agent._test_server.messages = [
        {"info": {"id": "primary-user", "role": "user", "time": {}}, "parts": []}
    ]
    agent._test_server.status = {"type": "idle"}

    assert asyncio.run(agent.restore_active_polls()) == 0
    assert removed == ["oc-1"]
    assert agent._test_inactive_runs == ["oc-1"]


def test_restore_continues_after_inactive_marker_cannot_be_persisted() -> None:
    stale_poll = _make_poll(
        platform="avibe",
        base_session_id="ses_stale",
        opencode_session_id="oc-stale",
    )
    active_poll = _make_poll(
        platform="avibe",
        base_session_id="ses_active",
        opencode_session_id="oc-active",
    )
    active_polls = {"oc-stale": stale_poll, "oc-active": active_poll}
    agent, _, removed, _ = _build_agent(active_polls)

    async def _list_messages(session_id, directory):
        del directory
        if session_id == "oc-stale":
            return []
        return [{"info": {"role": "assistant", "time": {}}}]

    async def _get_session_status(session_id, directory):
        del directory
        return {"type": "idle" if session_id == "oc-stale" else "busy"}

    async def _mark_run_inactive(session_id):
        if session_id == "oc-stale":
            raise OSError("read-only pid file")

    agent._test_server.list_messages = _list_messages
    agent._test_server.get_session_status = _get_session_status
    agent._test_server.mark_run_inactive = _mark_run_inactive

    assert asyncio.run(agent.restore_active_polls()) == 1

    assert removed == ["oc-active"]
    assert active_polls == {"oc-stale": stale_poll}


def test_terminal_poll_is_preserved_when_inactive_marker_cannot_be_persisted() -> None:
    poll = _make_poll(platform="avibe", base_session_id="ses_wb", opencode_session_id="oc-1")
    active_polls = {"oc-1": poll}
    agent, _, removed, _ = _build_agent(active_polls)
    agent._test_server.mark_run_inactive_error = OSError("read-only pid file")

    retired = asyncio.run(agent._retire_active_poll(agent._test_server, "oc-1"))

    assert retired is False
    assert removed == []
    assert active_polls == {"oc-1": poll}


def test_restore_excludes_baseline_assistant_from_steer_evidence() -> None:
    poll = _make_poll(platform="avibe", base_session_id="ses_wb", opencode_session_id="oc-1")
    poll.baseline_message_ids = ["baseline-assistant"]
    agent, _, removed, _ = _build_agent({"oc-1": poll})
    agent._test_server.messages = [
        {
            "info": {
                "id": "baseline-assistant",
                "role": "assistant",
                "time": {"completed": 1},
                "finish": "stop",
            },
            "parts": [],
        },
        {"info": {"id": "primary-user", "role": "user", "time": {}}, "parts": []},
    ]
    agent._test_server.status = {"type": "idle"}

    assert asyncio.run(agent.restore_active_polls()) == 0
    assert removed == ["oc-1"]


def test_restore_preserves_user_only_poll_when_native_status_is_unknown() -> None:
    poll = _make_poll(platform="avibe", base_session_id="ses_wb", opencode_session_id="oc-1")
    agent, _, removed, _ = _build_agent({"oc-1": poll}, language="zh")
    agent._test_server.messages = [
        {"info": {"id": "primary-user", "role": "user", "time": {}}, "parts": []}
    ]
    agent._test_server.status = {"type": "idle"}
    agent._test_server.status_error = TimeoutError("status unavailable")
    reconciled_messages: list[dict] = []

    class _ReconcilePollLoop:
        async def run_restored_poll_loop(self, poll_info, server):
            agent._test_server.status_error = None
            reconciled_messages.extend(
                await server.list_messages(
                    poll_info.opencode_session_id,
                    poll_info.working_path,
                )
            )

        async def remove_restored_ack(self, poll_info):
            return None

    agent._poll_loop = _ReconcilePollLoop()

    async def _run():
        restored = await agent.restore_active_polls()
        await asyncio.gather(*agent._active_requests.values())
        return restored

    assert asyncio.run(_run()) == 1
    assert removed == []
    assert reconciled_messages[-1]["info"]["error"] == {
        "name": "NativeSessionEndedBeforeResult",
        "data": {
            "message": (
                "OpenCode 已结束，但没有产出模型回复。Provider：(默认)；模型：(默认)；"
                "推理强度：(默认)。这次运行里 OpenCode 没有暴露服务商错误。"
            )
        },
    }


def test_busy_restore_reconciles_inserted_user_that_later_becomes_idle() -> None:
    poll = _make_poll(platform="avibe", base_session_id="ses_wb", opencode_session_id="oc-1")
    agent, _, removed, _ = _build_agent({"oc-1": poll})
    agent._test_server.messages = [
        {
            "info": {
                "id": "primary-assistant",
                "role": "assistant",
                "time": {"completed": 1},
                "finish": "stop",
            },
            "parts": [{"type": "text", "text": "primary"}],
        }
    ]
    status_calls = 0
    reconciled_messages: list[dict] = []

    async def _transitioning_status(session_id, directory):
        nonlocal status_calls
        status_calls += 1
        if status_calls == 2:
            agent._test_server.messages.append(
                {
                    "info": {"id": "steer-user", "role": "user", "time": {}},
                    "parts": [{"type": "text", "text": "extra input"}],
                }
            )
        return {"type": "busy" if status_calls < 3 else "idle"}

    agent._test_server.get_session_status = _transitioning_status

    class _ReconcilePollLoop:
        async def run_restored_poll_loop(self, poll_info, server):
            while True:
                batch = await server.list_messages(
                    poll_info.opencode_session_id,
                    poll_info.working_path,
                )
                reconciled_messages.extend(batch)
                if batch and batch[-1].get("info", {}).get("error"):
                    return

        async def remove_restored_ack(self, poll_info):
            return None

    agent._poll_loop = _ReconcilePollLoop()

    async def _run():
        restored = await agent.restore_active_polls()
        await asyncio.gather(*agent._active_requests.values())
        return restored

    assert asyncio.run(_run()) == 1
    assert status_calls >= 3
    assert removed == []
    assert reconciled_messages[-1]["info"]["error"]["name"] == (
        "NativeSessionEndedBeforeResult"
    )


def test_busy_restore_preserves_completed_answer_without_later_user() -> None:
    poll = _make_poll(platform="avibe", base_session_id="ses_wb", opencode_session_id="oc-1")
    agent, _, removed, _ = _build_agent({"oc-1": poll})
    agent._test_server.messages = [
        {
            "info": {
                "id": "primary-assistant",
                "role": "assistant",
                "time": {"completed": 1},
                "finish": "stop",
            },
            "parts": [{"type": "text", "text": "primary"}],
        }
    ]
    status_calls = 0
    reconciled_messages: list[dict] = []

    async def _busy_then_idle(session_id, directory):
        nonlocal status_calls
        status_calls += 1
        return {"type": "busy" if status_calls == 1 else "idle"}

    agent._test_server.get_session_status = _busy_then_idle

    class _ReconcilePollLoop:
        async def run_restored_poll_loop(self, poll_info, server):
            reconciled_messages.extend(
                await server.list_messages(
                    poll_info.opencode_session_id,
                    poll_info.working_path,
                )
            )

        async def remove_restored_ack(self, poll_info):
            return None

    agent._poll_loop = _ReconcilePollLoop()

    async def _run():
        restored = await agent.restore_active_polls()
        await asyncio.gather(*agent._active_requests.values())
        return restored

    assert asyncio.run(_run()) == 1
    assert status_calls == 2
    assert removed == []
    assert reconciled_messages[-1]["info"]["id"] == "primary-assistant"
    assert "error" not in reconciled_messages[-1]["info"]


def test_busy_restore_preserves_completed_answer_when_status_becomes_unavailable() -> None:
    poll = _make_poll(platform="avibe", base_session_id="ses_wb", opencode_session_id="oc-1")
    agent, _, removed, _ = _build_agent({"oc-1": poll})
    agent._test_server.messages = [
        {
            "info": {
                "id": "primary-assistant",
                "role": "assistant",
                "time": {"completed": 1},
                "finish": "stop",
            },
            "parts": [{"type": "text", "text": "primary"}],
        }
    ]
    status_calls = 0
    reconciled_messages: list[dict] = []

    async def _busy_then_unavailable(session_id, directory):
        nonlocal status_calls
        status_calls += 1
        if status_calls == 1:
            return {"type": "busy"}
        raise TimeoutError("status unavailable")

    agent._test_server.get_session_status = _busy_then_unavailable

    class _ReconcilePollLoop:
        async def run_restored_poll_loop(self, poll_info, server):
            reconciled_messages.extend(
                await server.list_messages(
                    poll_info.opencode_session_id,
                    poll_info.working_path,
                )
            )

        async def remove_restored_ack(self, poll_info):
            return None

    agent._poll_loop = _ReconcilePollLoop()

    async def _run():
        restored = await agent.restore_active_polls()
        await asyncio.gather(*agent._active_requests.values())
        return restored

    assert asyncio.run(_run()) == 1
    assert status_calls == 4
    assert removed == []
    assert reconciled_messages[-1]["info"]["id"] == "primary-assistant"
    assert "error" not in reconciled_messages[-1]["info"]


def test_unknown_restore_seeds_boundary_when_status_recovers_busy() -> None:
    poll = _make_poll(platform="avibe", base_session_id="ses_wb", opencode_session_id="oc-1")
    agent, _, removed, _ = _build_agent({"oc-1": poll})
    agent._test_server.messages = [
        {
            "info": {
                "id": "primary-assistant",
                "role": "assistant",
                "time": {"completed": 1},
                "finish": "stop",
            },
            "parts": [{"type": "text", "text": "primary"}],
        }
    ]
    agent._test_server.status_error = TimeoutError("status unavailable")
    status_calls = 0
    reconciled_messages: list[dict] = []

    async def _busy_then_idle(session_id, directory):
        nonlocal status_calls
        status_calls += 1
        if status_calls == 1:
            agent._test_server.messages.append(
                {
                    "info": {"id": "steer-user", "role": "user", "time": {}},
                    "parts": [{"type": "text", "text": "extra input"}],
                }
            )
        return {"type": "busy" if status_calls == 1 else "idle"}

    class _ReconcilePollLoop:
        async def run_restored_poll_loop(self, poll_info, server):
            agent._test_server.status_error = None
            agent._test_server.get_session_status = _busy_then_idle
            reconciled_messages.extend(
                await server.list_messages(
                    poll_info.opencode_session_id,
                    poll_info.working_path,
                )
            )

        async def remove_restored_ack(self, poll_info):
            return None

    agent._poll_loop = _ReconcilePollLoop()

    async def _run():
        restored = await agent.restore_active_polls()
        await asyncio.gather(*agent._active_requests.values())
        return restored

    assert asyncio.run(_run()) == 1
    assert status_calls == 2
    assert removed == []
    assert reconciled_messages[-1]["info"]["error"]["name"] == (
        "NativeSessionEndedBeforeResult"
    )


def test_restore_settles_incomplete_assistant_when_unknown_status_recovers_idle() -> None:
    poll = _make_poll(platform="avibe", base_session_id="ses_wb", opencode_session_id="oc-1")
    agent, _, removed, _ = _build_agent({"oc-1": poll})
    agent._test_server.messages = [
        {"info": {"id": "primary-user", "role": "user", "time": {}}, "parts": []},
        {"info": {"id": "partial-assistant", "role": "assistant", "time": {}}, "parts": []},
    ]
    agent._test_server.status = {"type": "idle"}
    agent._test_server.status_error = TimeoutError("status unavailable")
    reconciled_messages: list[dict] = []

    class _ReconcilePollLoop:
        async def run_restored_poll_loop(self, poll_info, server):
            agent._test_server.status_error = None
            reconciled_messages.extend(
                await server.list_messages(
                    poll_info.opencode_session_id,
                    poll_info.working_path,
                )
            )

        async def remove_restored_ack(self, poll_info):
            return None

    agent._poll_loop = _ReconcilePollLoop()

    async def _run():
        restored = await agent.restore_active_polls()
        await asyncio.gather(*agent._active_requests.values())
        return restored

    assert asyncio.run(_run()) == 1
    assert removed == []
    assert reconciled_messages[-1]["info"]["error"]["name"] == (
        "NativeSessionEndedBeforeResult"
    )


@pytest.mark.parametrize("stall", ["cleanup", "steering_lock", "retiring"])
def test_forced_refresh_neither_waits_on_nor_strands_a_stuck_restored_poll(stall) -> None:
    """MH-MIG-009: switching to the gateway interrupts a restored poll. The
    teardown must not wait on the poll, whether its cancellation cleanup hangs
    or it holds its steering lock across a native call; and once the poll does
    settle it must retire its durable record, or the next restart restores a
    run the user chose to interrupt. A poll that finished on its own and is
    already retiring must be left to finish that retirement."""
    poll = _make_poll(platform="avibe", base_session_id="ses_wb", opencode_session_id="oc-1")
    if stall == "steering_lock":
        poll.processing_indicator = {
            "platform": "avibe",
            "opencode_native_steering": {"target_session_id": "ses_wb", "logical_turn_id": "logical-restored"},
        }
    active_polls = {"oc-1": poll}
    agent, _, removed, _ = _build_agent(active_polls)
    polling, release = asyncio.Event(), asyncio.Event()
    recancelled = []

    if stall == "retiring":
        async def slow_mark_run_inactive(session_id):
            polling.set()
            await release.wait()
            agent._test_inactive_runs.append(session_id)

        agent._test_server.mark_run_inactive = slow_mark_run_inactive

    async def run_restored_poll_loop(poll_info, _server):
        if stall == "retiring":
            return True
        if stall == "steering_lock":
            # A native call made through the steering-aware server holds the lock.
            async with agent._steering_states["ses_wb"].lock:
                polling.set()
                await asyncio.Event().wait()
        polling.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            try:
                await release.wait()
            except asyncio.CancelledError:
                recancelled.append(True)
            raise

    agent._poll_loop.run_restored_poll_loop = run_restored_poll_loop

    async def run() -> None:
        assert await agent.restore_active_polls() == 1
        await polling.wait()
        tasks = list(agent._active_requests.values())
        await asyncio.wait_for(agent._cancel_active_requests(), timeout=5)
        if stall == "cleanup":
            assert active_polls == {"oc-1": poll}
            # A second forced refresh, such as a retried switch, must leave the
            # task's cleanup alone rather than cancel it mid-retirement.
            await asyncio.wait_for(agent._cancel_active_requests(), timeout=5)
        release.set()
        await asyncio.gather(*tasks, return_exceptions=True)

    asyncio.run(run())
    assert recancelled == []
    assert agent._active_requests == {}
    assert agent._settling_request_tasks == set()
    assert agent._test_inactive_runs == ["oc-1"]
    assert removed == ["oc-1"]
    assert active_polls == {}


def test_restored_avibe_poll_marks_session_running():
    poll = _make_poll(platform="avibe", base_session_id="ses_wb", opencode_session_id="oc-1")
    agent, status_writes, _, _ = _build_agent({"oc-1": poll})

    async def _run():
        restored = await agent.restore_active_polls()
        # Let the spawned restore task settle so it doesn't leak a warning.
        await asyncio.sleep(0)
        for task in list(agent._active_requests.values()):
            if not task.done():
                await task
        return restored

    restored = asyncio.run(_run())
    assert restored == 1
    # The restore path re-marks the avibe workbench session running via the
    # controller's status writer — keyed by the OpenCode base_session_id, which
    # for avibe IS the workbench session id (= agent_session_id / anchor).
    assert ("ses_wb", "running") in status_writes


def test_restored_im_poll_does_not_touch_agent_status():
    poll = _make_poll(platform="slack", base_session_id="slack:thread", opencode_session_id="oc-2")
    agent, status_writes, _, _ = _build_agent({"oc-2": poll})

    async def _run():
        restored = await agent.restore_active_polls()
        await asyncio.sleep(0)
        for task in list(agent._active_requests.values()):
            if not task.done():
                await task
        return restored

    restored = asyncio.run(_run())
    assert restored == 1
    # IM polls carry no workbench session id → no dot, so no status write at all.
    assert status_writes == []


def test_restore_active_polls_filters_for_ready_platform() -> None:
    avibe_poll = _make_poll(platform="avibe", base_session_id="ses_wb", opencode_session_id="oc-avibe")
    discord_poll = _make_poll(
        platform="slack",
        base_session_id="discord:thread",
        opencode_session_id="oc-discord",
    )
    discord_poll.processing_indicator = {"platform": "discord"}
    agent, status_writes, _, request_sessions = _build_agent(
        {"oc-avibe": avibe_poll, "oc-discord": discord_poll}
    )

    async def _run():
        restored = await agent.restore_active_polls({"discord"})
        await asyncio.sleep(0)
        for task in list(agent._active_requests.values()):
            if not task.done():
                await task
        return restored

    restored = asyncio.run(_run())

    assert restored == 1
    assert status_writes == []
    assert [entry[1] for entry in request_sessions] == ["oc-discord"]


def test_restore_active_polls_derives_legacy_platform_from_session_key() -> None:
    poll = _make_poll(platform="", base_session_id="telegram:thread", opencode_session_id="oc-telegram")
    poll.session_key = "telegram::channel::chat-1"
    agent, status_writes, _, request_sessions = _build_agent({"oc-telegram": poll})

    async def _run():
        restored = await agent.restore_active_polls({"telegram"})
        await asyncio.sleep(0)
        for task in list(agent._active_requests.values()):
            if not task.done():
                await task
        return restored

    restored = asyncio.run(_run())

    assert restored == 1
    assert status_writes == []
    assert [entry[1] for entry in request_sessions] == ["oc-telegram"]


def test_restored_telegram_dm_poll_keeps_typed_user_session_key():
    poll = ActivePollInfo(
        opencode_session_id="oc-telegram",
        base_session_id="telegram_58181121",
        channel_id="58181121",
        thread_id="",
        settings_key="58181121",
        working_path="/tmp/work",
        platform="telegram",
        user_id="58181121",
        processing_indicator={
            "platform": "telegram",
            "user_id": "58181121",
            "channel_id": "58181121",
            "thread_id": "",
            "is_dm": True,
        },
    )
    agent, _, _, request_sessions = _build_agent({"oc-telegram": poll})

    async def _run():
        restored = await agent.restore_active_polls()
        await asyncio.sleep(0)
        for task in list(agent._active_requests.values()):
            if not task.done():
                await task
        return restored

    restored = asyncio.run(_run())

    assert restored == 1
    assert request_sessions == [
        ("telegram_58181121", "oc-telegram", "/tmp/work", "telegram::user::58181121")
    ]


def test_restored_legacy_telegram_dm_poll_infers_typed_user_session_key():
    poll = ActivePollInfo(
        opencode_session_id="oc-telegram",
        base_session_id="telegram_58181121",
        channel_id="58181121",
        thread_id="",
        settings_key="58181121",
        working_path="/tmp/work",
        platform="telegram",
        user_id="58181121",
        processing_indicator={
            "platform": "telegram",
            "user_id": "58181121",
            "channel_id": "58181121",
            "thread_id": "",
        },
    )
    agent, _, _, request_sessions = _build_agent({"oc-telegram": poll})

    async def _run():
        restored = await agent.restore_active_polls()
        await asyncio.sleep(0)
        for task in list(agent._active_requests.values()):
            if not task.done():
                await task
        return restored

    restored = asyncio.run(_run())

    assert restored == 1
    assert request_sessions == [
        ("telegram_58181121", "oc-telegram", "/tmp/work", "telegram::user::58181121")
    ]


def test_restored_poll_prefers_persisted_typed_channel_session_key():
    poll = ActivePollInfo(
        opencode_session_id="oc-slack",
        base_session_id="slack_171717.123",
        channel_id="C1",
        thread_id="171717.123",
        settings_key="C1",
        working_path="/tmp/work",
        platform="slack",
        session_key="slack::channel::C1",
    )
    agent, _, _, request_sessions = _build_agent({"oc-slack": poll})

    async def _run():
        restored = await agent.restore_active_polls()
        await asyncio.sleep(0)
        for task in list(agent._active_requests.values()):
            if not task.done():
                await task
        return restored

    restored = asyncio.run(_run())

    assert restored == 1
    assert request_sessions == [
        ("slack_171717.123", "oc-slack", "/tmp/work", "slack::channel::C1")
    ]


def test_workbench_session_id_for_poll_resolution():
    avibe = _make_poll(platform="avibe", base_session_id="ses_wb", opencode_session_id="oc-1")
    slack = _make_poll(platform="slack", base_session_id="slack:thread", opencode_session_id="oc-2")
    assert OpenCodeAgent._workbench_session_id_for_poll(avibe) == "ses_wb"
    assert OpenCodeAgent._workbench_session_id_for_poll(slack) is None


def test_a_cancel_during_restored_cleanup_still_releases_its_generation(monkeypatch) -> None:
    import threading

    poll = _make_poll(platform="avibe", base_session_id="ses_wb", opencode_session_id="oc-1")
    agent, _, _, _ = _build_agent({"oc-1": poll})
    unbinding, finish_unbind = threading.Event(), threading.Event()

    def unbind(*_args, **_kwargs):
        unbinding.set()
        finish_unbind.wait(5)
        return True

    monkeypatch.setattr("modules.agents.opencode.agent.bind_caller_context_session", lambda *a, **k: True)
    monkeypatch.setattr("modules.agents.opencode.agent.unbind_caller_context_session", unbind)

    async def run() -> None:
        assert await agent.restore_active_polls() == 1
        task = agent._active_requests["ses_wb"]
        await asyncio.to_thread(unbinding.wait, 5)
        # A supersede or /stop cancels the poll while its cleanup awaits.
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        finish_unbind.set()

    asyncio.run(run())

    assert [binding.released for binding in agent._runtime.bindings] == [True]
    assert agent._session_generations == {}
    assert agent._active_requests == {}


def test_restore_releases_a_poll_binding_its_task_never_took(monkeypatch) -> None:
    poll = _make_poll(platform="avibe", base_session_id="ses_wb", opencode_session_id="oc-1")
    agent, _, _, _ = _build_agent({"oc-1": poll})

    def unreadable_skills(*_args, **_kwargs):
        raise RuntimeError("skills root unreadable")

    monkeypatch.setattr("modules.agents.opencode.agent.managed_skill_environment", unreadable_skills)

    with pytest.raises(RuntimeError):
        asyncio.run(agent.restore_active_polls())

    # A held binding would keep the generation from ever stopping.
    assert agent._runtime.bindings and all(binding.released for binding in agent._runtime.bindings)


def test_a_restored_poll_whose_generation_was_force_stopped_rebinds_before_registering() -> None:
    poll = _make_poll(platform="avibe", base_session_id="ses_wb", opencode_session_id="oc-1")
    agent, _, _, _ = _build_agent({"oc-1": poll})
    # The cap force-stopped the generation restore bound, before the poll task registered.
    stopped = FakeBinding(agent._test_server)
    stopped.generation.stopped = True

    asyncio.run(agent._run_restored_poll_loop_with_tracking(poll, generation_binding=stopped))

    assert stopped.released
    assert len(agent._runtime.bindings) == 1 and agent._runtime.bindings[0].released


@pytest.mark.parametrize("stage", ["listing messages", "reading status"])
def test_a_cancelled_restore_releases_the_binding_its_poll_task_never_took(stage) -> None:
    """An IM-ready restoration is cancelled while it still verifies a poll.
    The generation binding it took must be released, or every retry keeps
    that generation from ever draining."""

    poll = _make_poll(platform="avibe", base_session_id="ses_wb", opencode_session_id="oc-1")
    agent, _, _, _ = _build_agent({"oc-1": poll})
    waiting = asyncio.Event()

    async def hang(*_args, **_kwargs):
        waiting.set()
        await asyncio.Event().wait()

    if stage == "listing messages":
        agent._test_server.list_messages = hang
    else:
        agent._test_server.get_session_status = hang

    async def run() -> None:
        restore = asyncio.get_running_loop().create_task(agent.restore_active_polls())
        await waiting.wait()
        restore.cancel()
        with pytest.raises(asyncio.CancelledError):
            await restore

    asyncio.run(run())

    assert agent._runtime.bindings and all(binding.released for binding in agent._runtime.bindings)


def test_two_overlapping_restores_of_one_durable_poll_start_exactly_one_loop() -> None:
    """OpenCode is enabled in a running controller while an IM transport
    reconnects: two restores overlap. The durable poll gets exactly one loop,
    so its result is delivered once."""

    poll = _make_poll(platform="avibe", base_session_id="ses_wb", opencode_session_id="oc-1")
    agent, _, _, _ = _build_agent({"oc-1": poll})
    listing = asyncio.Event()
    proceed = asyncio.Event()
    finish_loop = asyncio.Event()
    loops: list[str] = []
    list_messages = agent._test_server.list_messages

    async def slow_list_messages(*args, **kwargs):
        listing.set()
        await proceed.wait()
        return await list_messages(*args, **kwargs)

    class _HeldPollLoop:
        async def run_restored_poll_loop(self, poll_info, _server):
            loops.append(poll_info.opencode_session_id)
            await finish_loop.wait()
            return True

        async def remove_restored_ack(self, _poll_info):
            return None

    agent._test_server.list_messages = slow_list_messages
    agent._poll_loop = _HeldPollLoop()

    async def run() -> list[str]:
        first = asyncio.get_running_loop().create_task(agent.restore_active_polls())
        await listing.wait()
        second = asyncio.get_running_loop().create_task(agent.restore_active_polls())
        await asyncio.sleep(0)
        proceed.set()
        await asyncio.gather(first, second)
        started = list(loops)
        finish_loop.set()
        await asyncio.gather(*agent._active_requests.values())
        return started

    assert asyncio.run(run()) == ["oc-1"]


def test_restore_leaves_every_poll_whose_run_another_desktop_runtimes_live_server_executes(
    tmp_path, monkeypatch
) -> None:
    """Two desktop Runtimes share this state directory, and the other one's
    OpenCode server still runs two native turns: one its poll names by
    generation, one from before generations that its record marks as running.
    Restore here binds, rewrites, and settles neither, so that Runtime's
    controller resumes both. A poll naming that Runtime's server after it
    exited is resumed here, as after any restart."""

    import json

    from modules.agents.opencode import server as opencode_server

    other_runtime, this_runtime = "a" * 64, "b" * 64
    live_pid, gone_pid = 4_100_001, 4_100_002
    records = tmp_path / "generations"
    records.mkdir()
    for generation_id, pid, port, runs in (
        ("ocg_live", live_pid, 50201, ["oc-legacy"]),
        ("ocg_exited", gone_pid, 50202, []),
    ):
        (records / f"{generation_id}.json").write_text(
            json.dumps(
                {
                    "generation_id": generation_id,
                    "pid": pid,
                    "port": port,
                    "process_created_at": 100.0 + pid,
                    "desktop_runtime_id": other_runtime,
                    "active_run_sessions": runs,
                }
            ),
            encoding="utf-8",
        )
    monkeypatch.setattr(opencode_server, "generation_records_dir", lambda: records)
    monkeypatch.setattr(opencode_server, "legacy_pid_file", lambda: tmp_path / "absent.json")
    monkeypatch.setattr(opencode_server, "desktop_caller_provenance", lambda: frozenset({this_runtime}))
    monkeypatch.setattr(opencode_server.runtime, "pid_alive", lambda pid: pid == live_pid)
    monkeypatch.setattr(opencode_server.runtime, "process_create_time", lambda pid: 100.0 + pid)
    monkeypatch.setattr(
        opencode_server.runtime, "get_process_command", lambda pid: "/bin/opencode serve --port=50201"
    )

    def poll(native_session_id: str, generation_id: str | None = None) -> ActivePollInfo:
        info = _make_poll(platform="slack", base_session_id=f"base-{native_session_id}", opencode_session_id=native_session_id)
        info.processing_indicator = {"opencode_generation_id": generation_id} if generation_id else {}
        return info

    polls = {
        "oc-live": poll("oc-live", "ocg_live"),
        "oc-legacy": poll("oc-legacy"),
        "oc-exited": poll("oc-exited", "ocg_exited"),
    }
    agent, _status_writes, removed, request_sessions = _build_agent(polls)

    async def _emit_msg(*_a, **_k):
        return "msg_interrupted"

    agent.controller.emit_agent_message = _emit_msg
    rewritten: list[str] = []
    agent.sessions.update_active_poll_state = lambda session_id, *, processing_indicator: rewritten.append(session_id)

    async def run() -> int:
        restored = await agent.restore_active_polls()
        await asyncio.gather(*agent._active_requests.values())
        return restored

    restored = asyncio.run(run())

    assert restored == 0
    assert request_sessions == []
    assert rewritten == []
    assert removed == ["oc-exited"] and set(polls) == {"oc-live", "oc-legacy"}


def _legacy_poll_without_generation(native_session_id: str = "oc-1", **indicator) -> ActivePollInfo:
    poll = _make_poll(platform="avibe", base_session_id="ses_wb", opencode_session_id=native_session_id)
    poll.processing_indicator = dict(indicator)
    return poll


def _poll_of_a_gone_generation(native_session_id: str = "oc-1", **indicator) -> ActivePollInfo:
    poll = _make_poll(platform="avibe", base_session_id="ses_wb", opencode_session_id=native_session_id)
    poll.processing_indicator = {"opencode_generation_id": "ocg_gone", **indicator}
    return poll


def _retry_restores_at_the_sweep(agent) -> None:
    async def restore_polls_on_ready_transports() -> None:
        await agent.restore_active_polls()

    agent.controller.restore_polls_on_ready_transports = restore_polls_on_ready_transports


def test_a_restore_whose_generation_rewrite_fails_runs_nothing_and_the_sweep_restores_it() -> None:
    polls = {"oc-1": _legacy_poll_without_generation()}
    agent, _status_writes, removed, request_sessions = _build_agent(polls)
    agent.sessions.update_errors.append(RuntimeError("database is locked"))
    _retry_restores_at_the_sweep(agent)

    async def run():
        first = await agent.restore_active_polls()
        left = (
            first,
            dict(agent._active_requests),
            [binding.released for binding in agent._runtime.bindings],
            polls["oc-1"].processing_indicator.get("opencode_generation_id"),
        )
        await agent.reap_runtime_generations()
        await asyncio.gather(*agent._active_requests.values())
        return left

    first, running, released, named = asyncio.run(run())

    assert (first, running, released, named) == (0, {}, [True], None)
    # The sweep's restore recorded the generation it bound, then ran the poll.
    assert [entry[1] for entry in request_sessions] == ["oc-1"]
    assert removed == ["oc-1"] and agent._polls_awaiting_restore == set()


def test_a_poll_task_whose_rebind_cannot_be_recorded_leaves_its_turn_live_for_the_sweep() -> None:
    """The generation restore bound was force-stopped before the poll task
    registered, so the task binds again, and that rebind cannot be recorded.
    The task runs nothing and fails no Turn: the poll stays durable with its
    Turn live, and the next sweep restores it."""

    poll = _legacy_poll_without_generation(
        opencode_native_steering={"target_session_id": "ses_wb", "logical_turn_id": "turn-1"},
    )
    agent, _status_writes, removed, request_sessions = _build_agent({"oc-1": poll})
    agent.sessions.update_errors.append(RuntimeError("database is locked"))
    failed: list[str] = []
    agent.controller.session_turns.fail_restored_backend_turn = lambda turn_id, **_: failed.append(turn_id) or True
    _retry_restores_at_the_sweep(agent)
    stopped = FakeBinding(agent._test_server)
    stopped.generation.stopped = True

    async def run():
        await agent._run_restored_poll_loop_with_tracking(poll, generation_binding=stopped)
        left = (failed[:], list(removed), [binding.released for binding in agent._runtime.bindings])
        await agent.reap_runtime_generations()
        await asyncio.gather(*agent._active_requests.values())
        return left

    assert asyncio.run(run()) == ([], [], [True])
    assert failed == [] and removed == ["oc-1"]
    assert [entry[1] for entry in request_sessions] == ["oc-1"]


def test_a_restore_whose_publication_fails_leaves_no_poll_task_waiting_on_it() -> None:
    """Two polls are handed off, and marking the first one's session running
    fails. The restore publishes the first and fails, and must not leave the
    second waiting for a publication that never comes: that task is cancelled
    before its loop, releasing its binding and request, and the poll stays
    durable until the next sweep restores it."""

    polls = {
        "oc-1": _make_poll(platform="avibe", base_session_id="ses_1", opencode_session_id="oc-1"),
        "oc-2": _make_poll(platform="avibe", base_session_id="ses_2", opencode_session_id="oc-2"),
    }
    agent, _status_writes, removed, _request_sessions = _build_agent(polls)
    marked: list[str] = []

    def restore_running(session_id: str) -> None:
        marked.append(session_id)
        if len(marked) == 1:
            raise RuntimeError("database is locked")

    agent.controller.session_turns.restore_running = restore_running
    _retry_restores_at_the_sweep(agent)

    async def run():
        with pytest.raises(RuntimeError, match="database is locked"):
            await agent.restore_active_polls()
        handed_off = dict(agent._active_requests)
        # Both tasks may already have released their requests during restore cleanup.
        if handed_off:
            await asyncio.wait(handed_off.values(), timeout=1.0)
        left = (
            sorted(key for key, task in handed_off.items() if not task.done()),
            sorted(agent._active_requests),
            [binding.released for binding in agent._runtime.bindings],
            sorted(polls),
        )
        # Only a task that would wait forever is still running here.
        for task in handed_off.values():
            task.cancel()
        if handed_off:
            await asyncio.wait(handed_off.values())
        await agent.reap_runtime_generations()
        await asyncio.gather(*agent._active_requests.values())
        return left

    waiting, requests, released, durable = asyncio.run(run())

    assert (waiting, requests, released, durable) == ([], [], [True, True], ["oc-2"])
    # The first poll ran once published; the sweep restored and ran the second.
    assert marked == ["ses_1", "ses_2"]
    assert removed == ["oc-1", "oc-2"] and polls == {}


def test_restore_refusing_stale_history_preserves_original_owner_and_never_marks_running() -> None:
    """When a poll's original generation is gone and the replacement server's
    history fails continuity verification, restore must preserve the original
    durable generation owner, release the binding, leave the poll awaiting
    restore, and never report the session running."""

    poll = _poll_of_a_gone_generation(
        opencode_native_steering={"target_session_id": "ses_wb", "logical_turn_id": "turn-1"},
    )
    polls = {"oc-1": poll}
    agent, status_writes, removed, request_sessions = _build_agent(polls)
    agent.sessions.get_agent_session_runtime_marker = lambda sid, *, backend, native_session_id, key: {
        "native_session_id": "oc-1",
        "protocol": "v2",
        "last_completed_message_id": "missing-v2-reply",
    }

    restored = asyncio.run(agent.restore_active_polls())

    assert restored == 0
    assert polls["oc-1"].processing_indicator["opencode_generation_id"] == "ocg_gone"
    assert status_writes == []
    assert removed == []
    assert request_sessions == []
    assert agent._active_requests == {}
    assert agent._polls_awaiting_restore == {"oc-1"}
    assert [binding.released for binding in agent._runtime.bindings] == [True]


def test_force_stop_rebind_refusing_stale_history_preserves_original_owner() -> None:
    """If a restored poll's generation is force-stopped before registration and
    the replacement server fails continuity verification, rebind must preserve
    the original durable owner, fail no Turn, report nothing running, and leave
    the poll awaiting restore."""

    poll = _poll_of_a_gone_generation(
        opencode_native_steering={"target_session_id": "ses_wb", "logical_turn_id": "turn-1"},
    )
    polls = {"oc-1": poll}
    agent, status_writes, removed, request_sessions = _build_agent(polls)
    agent.sessions.get_agent_session_runtime_marker = lambda sid, *, backend, native_session_id, key: {
        "native_session_id": "oc-1",
        "protocol": "v2",
        "last_completed_message_id": "missing-v2-reply",
    }
    failed: list[str] = []
    agent.controller.session_turns.fail_restored_backend_turn = (
        lambda turn_id, **_: failed.append(turn_id) or True
    )
    stopped = FakeBinding(agent._test_server)
    stopped.generation.stopped = True
    ready = asyncio.new_event_loop()
    try:
        async def run() -> bool:
            restoration_ready = asyncio.get_running_loop().create_future()
            await agent._run_restored_poll_loop_with_tracking(
                poll,
                generation_binding=stopped,
                restoration_ready=restoration_ready,
            )
            return await restoration_ready

        registered = ready.run_until_complete(run())
    finally:
        ready.close()

    assert registered is False
    assert polls["oc-1"].processing_indicator["opencode_generation_id"] == "ocg_gone"
    assert failed == []
    assert status_writes == []
    assert removed == []
    assert request_sessions == []
    assert agent._polls_awaiting_restore == {"oc-1"}
    assert stopped.released is True
    assert [binding.released for binding in agent._runtime.bindings] == [True]


def test_restored_avibe_poll_context_preserves_agent_session_id_and_turn_token() -> None:
    """Rebuilding a restored Web poll's request/context must preserve
    agent_session_id and turn_token so workbench terminal output persists."""
    from modules.agents.opencode.poll_loop import (
        restored_context_from_poll_info,
        restored_request_from_poll_info,
    )

    poll = _make_poll(platform="avibe", base_session_id="ses_wb", opencode_session_id="oc-1")
    poll.processing_indicator = {
        "platform": "avibe",
        "channel_id": "proj_1",
        "opencode_native_steering": {
            "target_session_id": "ses_wb",
            "logical_turn_id": "turn-restore-42",
        },
    }
    agent, *_ = _build_agent({"oc-1": poll})

    ctx = restored_context_from_poll_info(poll)
    req = restored_request_from_poll_info(agent, poll)

    assert (ctx.platform_specific or {}).get("agent_session_id") == "ses_wb"
    assert (ctx.platform_specific or {}).get("turn_token") == "turn-restore-42"
    assert (req.context.platform_specific or {}).get("agent_session_id") == "ses_wb"
    assert (req.context.platform_specific or {}).get("turn_token") == "turn-restore-42"


def test_restore_continues_and_hands_off_when_initial_binding_acquisition_fails() -> None:
    p1 = _make_poll(platform="avibe", opencode_session_id="oc-1", base_session_id="thread-1")
    p2 = _make_poll(platform="avibe", opencode_session_id="oc-2", base_session_id="thread-2")
    polls = {"oc-1": p1, "oc-2": p2}
    agent, *_ = _build_agent(polls)
    orig_acquire = agent._acquire_restored_poll_binding
    first_fail = {"oc-2": True}

    async def _flaky_acquire(poll_info):
        if first_fail.get(poll_info.opencode_session_id):
            first_fail[poll_info.opencode_session_id] = False
            raise RuntimeError("transient startup hiccup")
        return await orig_acquire(poll_info)

    agent._acquire_restored_poll_binding = _flaky_acquire  # type: ignore[method-assign]

    async def _run() -> tuple[int, set[str], set[str]]:
        restored = await agent.restore_active_polls()
        active = set(agent._active_requests)
        deferred = set(agent._polls_awaiting_restore)
        for task in list(agent._active_requests.values()):
            task.cancel()
        await asyncio.gather(*agent._active_requests.values(), return_exceptions=True)
        return restored, active, deferred

    restored_count, active_before_cancel, deferred = asyncio.run(_run())
    assert restored_count == 1
    assert active_before_cancel == {"thread-1"}
    assert deferred == {"oc-2"}
