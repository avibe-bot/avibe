import asyncio
from dataclasses import replace
import hashlib
import shlex
import sys
from types import SimpleNamespace

from core.agent_core.tools.base import CallInstance
from core.agent_core.tools.jobs import LocalJobHost
from core.caller_context import environment_without_caller_context, validated_caller_env_snapshot
from core.device_run_capability import DEVICE_RUN_TOKEN_ENV, RunCapabilityRegistry, RunInvocation
from core.handlers.session_handler import SessionHandler
from modules.agents.base import AgentRequest
from modules.agents.codex.agent import CodexAgent
from modules.agents.opencode import caller_context as opencode_bridge
from modules.agents.service import AgentService
from modules.agents.vibey.agent import VibeyAgent
from modules.im import MessageContext
from vibe.authorization import AuthorizationContext


def test_same_session_does_not_confer_another_execution_or_chain():
    now = 10.0
    registry = RunCapabilityRegistry(clock=lambda: now, quiet_period=5)
    first_invocation = RunInvocation(
        "ses_current", "run_first", "turn_first",
        AuthorizationContext(instance_role="member", is_remote=True, subject="alice"),
        "device_alice",
    )
    first = registry.start(first_invocation)
    owner = registry.resolve(first.token)
    unrelated = registry.start(replace(first_invocation, run_id="run_task", here=None, unattended=True))
    assert registry.resolve(unrelated.token).chain_id != owner.chain_id
    assert registry.resolve(first_invocation.session_id) is None
    assert registry.resolve(first.token).invocation == first_invocation
    assert RunCapabilityRegistry().resolve(first.token) is None
    assert first.token not in repr(first)
    assert DEVICE_RUN_TOKEN_ENV not in environment_without_caller_context(first.environment())
    assert DEVICE_RUN_TOKEN_ENV not in validated_caller_env_snapshot(first.environment())

    assert registry.arm_continuation(owner.chain_id, "due", until=50)
    registry.finish(first)
    assert registry.resolve(first.token) is None
    now = 20
    assert registry.chain_is_live(owner.chain_id)
    successor = replace(first_invocation, run_id="callback", turn_id="turn_second", here=None)
    different_subject = replace(successor, authority=replace(successor.authority, subject="bob"))
    assert registry.resume(owner.chain_id, "due", different_subject) is None
    resumed = registry.resume(owner.chain_id, "due", successor)
    assert resumed.token not in (first.token, unrelated.token)
    assert registry.resolve(resumed.token).invocation == successor
    assert registry.resolve(resumed.token).chain_id == owner.chain_id
    registry.finish(resumed)
    assert registry.resume(owner.chain_id, "due", successor) is None
    now = 25
    assert not registry.chain_is_live(owner.chain_id)


def test_runtime_gate_delivers_only_fresh_credentials_to_vibey_worker(tmp_path):
    service = AgentService(SimpleNamespace())
    observed = []
    jobs = LocalJobHost(str(tmp_path / "vibey-jobs"))

    class Worker:
        name = "vibey"
        config = SimpleNamespace(platform="avibe")

        def runtime_turn_key(self, request):
            return request.composite_session_id

        async def handle_message(self, request):
            env = VibeyAgent._turn_environment(self, request, str(tmp_path))
            passcode = request.device_run_credential.token
            facts = service.device_runs.resolve(passcode)
            probe = (
                "import hashlib, os;"
                f"print(hashlib.sha256(os.environ[{DEVICE_RUN_TOKEN_ENV!r}].encode()).hexdigest())"
            )
            job_id = await jobs.start(
                shlex.join([sys.executable, "-c", probe]), cwd=str(tmp_path), env=env,
                timeout_s=10, call=CallInstance("ses_same", facts.invocation.run_id, len(observed) + 1, "test"),
            )
            assert (await jobs.wait(job_id, deadline_s=10)).exit_code == 0
            output, _ = jobs.output(job_id)
            assert output.decode().strip() == hashlib.sha256(passcode.encode()).hexdigest()
            assert passcode not in str(jobs.meta(job_id))
            observed.append((passcode, facts))

    worker = Worker()
    service.register(worker)

    async def run():
        for turn, run_id, device, source in (
            ("chat", None, "device_a", "user"),
            ("task", "task_run", "ignored_on_task", "harness"),
            ("child", "child_run", None, "harness"),
        ):
            context = MessageContext(
                user_id="local", channel_id="channel", platform="avibe", input_device_id=device,
                platform_specific={
                    "agent_session_id": "ses_same",
                    "turn_token": turn,
                    "task_execution_id": run_id,
                    "delivery_source": source,
                },
            )
            request = AgentRequest(
                context, "test", "test", str(tmp_path), "base", "runtime", "key",
                vibe_agent_model="fixture-model",
            )
            await service.handle_message(worker.name, request)
            service.release_runtime_turn_key("runtime")
            assert request.device_run_credential is None
            assert service.device_runs.resolve(observed[-1][0]) is None

    asyncio.run(run())
    assert [facts.invocation.here for _, facts in observed] == ["device_a", None, None]
    assert [facts.invocation.run_id for _, facts in observed] == ["chat", "task_run", "child_run"]
    assert len({facts.chain_id for _, facts in observed}) == 3


def test_cancel_revokes_credential_before_terminal_reporting(tmp_path):
    service = AgentService(SimpleNamespace())
    started = asyncio.Event()

    class Worker:
        name = "vibey"

        def runtime_turn_key(self, request):
            return request.composite_session_id

        async def handle_message(self, request):
            started.set()
            await asyncio.Event().wait()

    ctx = MessageContext(
        user_id="local", channel_id="channel", platform="avibe",
        platform_specific={"agent_session_id": "ses_cancel"},
    )
    request = AgentRequest(
        ctx, "test", "test", str(tmp_path), "base", "runtime", "key",
        vibe_agent_model="fixture-model",
    )
    service.register(Worker())

    async def cancel_turn():
        turn = asyncio.create_task(service.handle_message("vibey", request))
        await asyncio.wait_for(started.wait(), timeout=2)
        token = request.device_run_credential.token
        assert service.device_runs.resolve(token) is not None
        turn.cancel()
        await asyncio.gather(turn, return_exceptions=True)
        assert service.device_runs.resolve(token) is None
        assert request.device_run_credential is None

    asyncio.run(cancel_turn())


def test_legacy_native_launch_surfaces_do_not_persist_run_credentials(tmp_path):
    service = AgentService(SimpleNamespace())
    context = MessageContext(
        user_id="local", channel_id="channel", platform="avibe",
        platform_specific={"agent_session_id": "ses_shared"},
    )
    request = AgentRequest(context, "test", "test", str(tmp_path), "base", "runtime", "key")
    service._issue_device_run(request, "turn_one")
    credential = request.device_run_credential
    assert service.device_runs.resolve(credential.token) is not None

    # Claude's SDK process environment, Codex's mutable shell file and
    # OpenCode's native-Session binding are intentionally not token transports.
    claude = SimpleNamespace(_get_context_platform=lambda _context: "avibe")
    assert DEVICE_RUN_TOKEN_ENV not in SessionHandler._caller_env_for_context(claude, context)

    codex = object.__new__(CodexAgent)
    script = codex._write_caller_env_script(request)
    assert script is not None
    assert credential.token not in script.read_text()

    binding = tmp_path / "opencode-binding.json"
    assert opencode_bridge.bind_session(
        "native", context.platform_specific, path=binding, base_env={"PATH": "/usr/bin"},
        working_dir=tmp_path,
    )
    assert credential.token not in binding.read_text()
