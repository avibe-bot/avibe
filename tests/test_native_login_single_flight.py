from __future__ import annotations

import asyncio
import os
import threading
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from tests.opencode_generation_fakes import lease_returning
from core.agent_auth_service import (
    OPENCODE_DIRECT_SETUP_URLS,
    AgentAuthFlow,
    AgentAuthService,
    BackendLoginInProgressError,
    WebAuthFlow,
)
from core.handlers.model_hub.native_oauth import AgentAuthNativeOAuthAdapter
from config.v2_config import V2Config
from modules.im import MessageContext


class _SyntheticProcess:
    """A hermetic subprocess double with the lifecycle used by cleanup."""

    def __init__(self, *, returncode: int | None = 0) -> None:
        self.stdout = None
        self.returncode = returncode

    def terminate(self) -> None:
        self.returncode = 0

    def kill(self) -> None:
        self.returncode = -9

    async def wait(self) -> int | None:
        return self.returncode


def _synthetic_claude_client() -> SimpleNamespace:
    return SimpleNamespace(disconnect=AsyncMock())


@pytest.fixture(autouse=True)
def _direct_native_auth_config(monkeypatch, tmp_path) -> None:
    """Give native-login tests explicit Direct custody in isolated state."""
    home = tmp_path / "avibe-home"
    monkeypatch.setenv("AVIBE_HOME", str(home))
    config = V2Config.default()
    for backend in ("claude", "codex", "opencode"):
        config.model_hub.agents[backend].mode = "direct"
    config.save(config_path=home / "config" / "config.json")


class _IMClient:
    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send_message(self, _context, text: str) -> None:
        self.sent.append(text)


class _Controller:
    def __init__(self) -> None:
        self.im_client = _IMClient()
        self.config = SimpleNamespace(language="en")

    def resolve_agent_for_context(self, _context) -> str:
        return "codex"

    def _get_settings_key(self, context) -> str:
        return context.channel_id or "channel"

    def _get_lang(self) -> str:
        return "en"


@pytest.mark.asyncio
@pytest.mark.parametrize("blocked", ["cwd", "settings", "cli", "backup"])
@pytest.mark.parametrize("cancel", [False, True], ids=["timeout", "cancel"])
async def test_silent_claude_login_does_not_hold_another_chat_or_resume_late(
    tmp_path, monkeypatch, guard_loop_folders, blocked, cancel,
):
    """AUTH-SETUP-216: exercise startup before the first irreversible operation."""
    from modules import claude_sdk_compat
    from vibe import claude_config

    project = tmp_path / 'offline'
    home = tmp_path / 'claude'
    home.mkdir()
    monkeypatch.setenv('CLAUDE_CONFIG_DIR', str(home))
    monkeypatch.setattr(claude_sdk_compat, 'CLAUDE_SDK_AVAILABLE', True)
    settings = home / 'settings.json'
    original = '{"env":{"ANTHROPIC_BASE_URL":"https://relay.invalid"}}'
    settings.write_text(original)
    controller = _Controller()
    controller.session_handler = SimpleNamespace(get_working_path=lambda _: str(project))
    service = AgentAuthService(controller)
    service._run_utility_command = AsyncMock(return_value=(True, None))
    client = AsyncMock()
    monkeypatch.setattr(claude_sdk_compat, 'ClaudeSDKClient', lambda **kwargs: client)
    service._send_claude_control_request = AsyncMock(return_value={})
    guard_loop_folders(project, home)
    entered, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    workers = []
    target, name = {
        'cwd': (os.path, 'exists'), 'cli': (service, '_get_cli_binary'),
        'backup': (claude_config, 'read_claude_oauth_settings_backup'),
        'settings': (claude_config, 'read_claude_settings_env'),
    }[blocked]
    original_read = getattr(target, name)

    def stall(*args, **kwargs):
        if blocked != 'cwd' or args[0] == str(project):
            workers.append(threading.current_thread())
            loop.call_soon_threadsafe(entered.set)
            release.wait(8)
        return original_read(*args, **kwargs)

    monkeypatch.setattr(target, name, stall)
    context = MessageContext(user_id='u', channel_id='stalled')

    async def start():
        await service.start_setup(context, backend='claude', force_reset=True, claude_login_method='console')

    task = asyncio.create_task(start())
    try:
        await asyncio.wait_for(entered.wait(), 2)
        assert workers[0] is not threading.current_thread() and workers[0].daemon
        # A different conversation can still request the ordinary login choices.
        other = MessageContext(user_id='someone', channel_id='healthy')
        await asyncio.wait_for(service.start_setup(other, backend='claude'), 2)
        assert not task.done() and len(controller.im_client.sent) == 2
        if cancel:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 1)
        else:
            await asyncio.wait_for(task, 5)
            await asyncio.wait_for(asyncio.gather(*(start() for _ in range(4))), 2)
            assert controller.im_client.sent.count(service._t('error.folder_silent')) == 5
        assert len(workers) == 1 and workers[0].is_alive()
        assert not service._flows_by_id
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        for worker in workers:
            if worker is not threading.current_thread() and worker.name == 'folder-read':
                await asyncio.to_thread(worker.join, 2)
    assert not workers[0].is_alive()
    service._run_utility_command.assert_not_called()
    client.connect.assert_not_called()
    assert not service._flows_by_id and not project.exists()
    assert settings.read_text() == original and not claude_config.get_claude_oauth_settings_backup_path().exists()
    lease = await service._acquire_native_lease('claude')
    lease.release()


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["web_config", "before_clear", "verify"])
@pytest.mark.parametrize("ending", ["timeout", "cancel"])
async def test_web_claude_login_drops_late_inputs(tmp_path, monkeypatch, guard_loop_folders, stage, ending):
    """Even the timeout response must not re-enter a disk-backed Web config."""
    from modules import claude_sdk_compat
    from vibe import claude_config

    home = tmp_path / "profile"
    home.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home))
    monkeypatch.setattr(claude_sdk_compat, "CLAUDE_SDK_AVAILABLE", True)
    settings = home / "settings.json"
    original = '{"env":{"ANTHROPIC_BASE_URL":"https://relay.invalid"}}'
    settings.write_text(original)
    loop = asyncio.get_running_loop()
    entered, release = asyncio.Event(), threading.Event()
    workers = []

    def block():
        workers.append(threading.current_thread())
        loop.call_soon_threadsafe(entered.set)
        release.wait(8)

    class WebController:
        @property
        def config(self):
            if stage == "web_config":
                block()
            return SimpleNamespace(claude=SimpleNamespace(cli_path="claude"), language="en")

    service = AgentAuthService(WebController())
    guard_loop_folders(home)
    original_read = claude_config.read_claude_settings_env

    def read_settings():
        block()
        return original_read()

    if stage != "web_config":
        monkeypatch.setattr(claude_config, "read_claude_settings_env", read_settings)
    prepare = AsyncMock()
    spawn = AsyncMock()
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    client = _synthetic_claude_client()
    client.connect = AsyncMock()
    monkeypatch.setattr(claude_sdk_compat, "ClaudeSDKClient", lambda **_: client)
    service._send_claude_control_request = AsyncMock(return_value={})
    flow = WebAuthFlow(flow_id="waiting", backend="claude", claude_client=client)
    if stage == "verify":
        action = service._wait_for_claude_completion_web(flow)
    else:
        action = service.start_web_setup(
            "claude", force_reset=stage == "web_config", on_irreversible_start=prepare,
        )
    task = asyncio.create_task(action)
    try:
        await asyncio.wait_for(entered.wait(), 2)
        assert workers[0].daemon and workers[0] is not threading.current_thread()
        assert service.get_web_flow_status("another")["error"] == "flow_not_found"
        if ending == "cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 1)
        else:
            result = await asyncio.wait_for(task, 5)
            if stage != "verify":
                flow = result
            assert flow.state == "failed" and flow.error == service._web_folder_error()
        assert len(workers) == 1 and workers[0].is_alive()
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        if workers and workers[0].name == "folder-read":
            await asyncio.to_thread(workers[0].join, 2)
    assert not workers[0].is_alive()
    assert not service._claude_oauth_batch and flow.state != "success"
    assert settings.read_text() == original and not claude_config.get_claude_oauth_settings_backup_path().exists()
    prepare.assert_not_called()
    spawn.assert_not_called()
    client.connect.assert_not_called()


@pytest.mark.asyncio
async def test_silent_verification_reports_before_owned_rollback_then_accepts_retry(tmp_path, monkeypatch):
    from core.folder_health import FolderTimeout
    from vibe import claude_config

    home = tmp_path / "profile"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home))
    backup = {"ANTHROPIC_BASE_URL": "https://relay.invalid"}
    claude_config.restore_claude_settings_env(backup)
    controller = _Controller()
    service = AgentAuthService(controller)
    lease = await service._acquire_native_lease("claude")
    attempt = await service._begin_claude_oauth_attempt()
    flow = WebAuthFlow(flow_id="verifying", backend="claude", native_lease=lease,
                       claude_client=_synthetic_claude_client(), claude_oauth_attempt=attempt)
    service._flow_registry.put(flow)
    service._send_claude_control_request = AsyncMock(return_value={})
    service._verify_web_login = AsyncMock(side_effect=FolderTimeout(str(home), started=True))
    started, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    restore = claude_config.restore_claude_settings_env

    def slow_restore(values):
        loop.call_soon_threadsafe(started.set)
        release.wait(8)
        restore(values)

    monkeypatch.setattr(claude_config, "restore_claude_settings_env", slow_restore)
    service._arm_flow_waiter(flow, service._wait_for_claude_completion_web(flow))
    try:
        await asyncio.wait_for(started.wait(), 2)
        assert flow.error == service._t("error.folder_silent") and flow.state == "failed"
        assert claude_config.read_claude_oauth_settings_backup() == backup
        assert not claude_config.read_claude_settings_env()
        context = MessageContext(user_id="user", channel_id="retry")
        await asyncio.wait_for(service.start_setup(context, backend="claude", claude_login_method="console"), 1)
        retry = await asyncio.wait_for(service.start_web_setup("claude"), 1)
        assert retry.error == controller.im_client.sent[-1] == service._t("command.setup.loginFinishing")
        assert "loginFinishing" not in retry.error
        assert not flow.waiter_task.done()
        lease.assert_owned("claude")
    finally:
        release.set()
        await asyncio.wait_for(flow.waiter_task, 2)
    assert claude_config.read_claude_settings_env() == backup
    assert claude_config.read_claude_oauth_settings_backup() is None
    (await service._acquire_native_lease("claude")).release()


@pytest.mark.asyncio
async def test_killed_after_clear_restarts_with_a_still_silent_profile(tmp_path, monkeypatch, guard_loop_folders):
    """The only evidence left by the killed login lives on disk."""
    import sys
    from vibe import claude_config

    home = tmp_path / "profile"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home))
    backup = {"ANTHROPIC_BASE_URL": "https://relay.invalid"}
    claude_config.restore_claude_settings_env(backup)
    child = await asyncio.create_subprocess_exec(sys.executable, "-c", """
import asyncio, os
from core.agent_auth_service import AgentAuthService
service = AgentAuthService(None)
async def interrupt():
    lease = await service._acquire_native_lease('claude')
    await service._begin_claude_oauth_attempt()
    os._exit(42)
asyncio.run(interrupt())
""")
    try:
        assert await asyncio.wait_for(child.wait(), 20) == 42
    finally:
        if child.returncode is None:
            child.kill()
            await child.wait()
    assert not claude_config.read_claude_settings_env()
    read = claude_config.read_claude_oauth_settings_backup
    assert read() == backup
    started, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()

    def silent_backup():
        loop.call_soon_threadsafe(started.set)
        release.wait(8)
        return read()

    guard_loop_folders(home)
    monkeypatch.setattr(claude_config, "read_claude_oauth_settings_backup", silent_backup)
    controller = _Controller()
    restarted = AgentAuthService(controller)
    try:
        await asyncio.wait_for(started.wait(), 2)
        other = MessageContext(user_id="other", channel_id="healthy")
        await asyncio.wait_for(restarted.start_setup(other, backend="claude"), 2)
        assert controller.im_client.sent and restarted._claude_recovery.is_alive()
        assert await asyncio.to_thread(read) == backup
        with pytest.raises(BackendLoginInProgressError):
            await restarted._acquire_native_lease("claude")
    finally:
        release.set()
        await asyncio.to_thread(restarted._claude_recovery.join, 2)
    assert await asyncio.to_thread(claude_config.read_claude_settings_env) == backup
    assert await asyncio.to_thread(read) is None
    (await restarted._acquire_native_lease("claude")).release()


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", sorted(AgentAuthService.WEB_BACKENDS))
async def test_every_web_backend_publishes_deadline_after_startup_with_waiter(
    backend: str,
) -> None:
    """Drive the backend catalog so every usable Web flow shares the invariant."""
    service = AgentAuthService(_Controller())
    startup_finished: datetime | None = None

    async def start_codex(**_kwargs):
        nonlocal startup_finished
        startup_finished = datetime.now(timezone.utc)
        return _SyntheticProcess()

    async def start_claude(_context, **_kwargs):
        nonlocal startup_finished
        startup_finished = datetime.now(timezone.utc)
        return _synthetic_claude_client(), "https://claude.ai/oauth/authorize", None

    async def start_provider_oauth(*_args, **_kwargs):
        nonlocal startup_finished
        startup_finished = datetime.now(timezone.utc)
        return {"url": "https://provider.example/oauth"}

    async def start_antigravity(**_kwargs):
        nonlocal startup_finished
        startup_finished = datetime.now(timezone.utc)
        return _SyntheticProcess()

    server = SimpleNamespace(
        get_provider_auth=AsyncMock(return_value={}),
        start_provider_oauth=start_provider_oauth,
    )
    service._start_codex_process = start_codex
    service._start_claude_control_flow = start_claude
    service._start_antigravity_login_process = start_antigravity
    service._lease_opencode_server = lease_returning(server)
    service._wait_for_codex_completion_web = AsyncMock()
    service._wait_for_claude_completion_web = AsyncMock()
    service._wait_for_opencode_oauth_web = AsyncMock()
    service._read_antigravity_output_web = AsyncMock()
    service._wait_for_antigravity_completion_web = AsyncMock()

    flow = await service.start_web_setup(
        backend,
        force_reset=False,
        provider_id="opencode" if backend == "opencode" else None,
    )

    assert isinstance(flow, WebAuthFlow)
    assert startup_finished is not None
    assert flow.waiter_task is not None
    assert flow.expires_at_iso is not None
    assert datetime.fromisoformat(flow.expires_at_iso) >= startup_finished + timedelta(
        seconds=service.setup_timeout_seconds
    )
    await flow.waiter_task


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", sorted(AgentAuthService.WEB_BACKENDS))
async def test_every_im_native_backend_publishes_deadline_after_startup_with_waiter(
    backend: str,
) -> None:
    """Drive the backend catalog through the shared IM flow contract."""
    service = AgentAuthService(_Controller())
    startup_finished: datetime | None = None
    process = _SyntheticProcess()

    async def start_codex(**_kwargs):
        nonlocal startup_finished
        startup_finished = datetime.now(timezone.utc)
        return process

    async def start_claude(_context, **_kwargs):
        nonlocal startup_finished
        startup_finished = datetime.now(timezone.utc)
        return _synthetic_claude_client(), "https://claude.ai/oauth/authorize", None

    async def start_opencode(_context, **_kwargs):
        nonlocal startup_finished
        startup_finished = datetime.now(timezone.utc)
        return process, 1, "oauth-provider"

    async def start_antigravity(**_kwargs):
        nonlocal startup_finished
        startup_finished = datetime.now(timezone.utc)
        return process

    service._resolve_opencode_provider = AsyncMock(return_value="oauth-provider")
    service._start_codex_process = start_codex
    service._start_claude_control_flow = start_claude
    service._start_opencode_process = start_opencode
    service._start_antigravity_login_process = start_antigravity
    service._read_codex_output = AsyncMock()
    service._read_pty_output = AsyncMock()
    service._wait_for_completion = AsyncMock()
    service._wait_for_claude_completion = AsyncMock()

    flow = await service._start_auth_flow(
        backend,
        context=MessageContext(user_id="user", channel_id=backend),
        force_reset=False,
        claude_login_method="claudeai",
    )

    assert isinstance(flow, AgentAuthFlow)
    assert startup_finished is not None
    assert flow.waiter_task is not None
    assert flow.expires_at_iso is not None
    assert datetime.fromisoformat(flow.expires_at_iso) >= startup_finished + timedelta(
        seconds=service.setup_timeout_seconds
    )
    await flow.waiter_task


@pytest.mark.asyncio
async def test_failed_and_waiterless_flows_do_not_advertise_deadlines() -> None:
    service = AgentAuthService(_Controller())
    service._start_codex_process = AsyncMock(side_effect=RuntimeError("spawn failed"))

    failed = await service.start_web_setup("codex", force_reset=False)

    assert failed.state == "failed"
    assert failed.waiter_task is None
    assert failed.expires_at_iso is None

    provider = next(iter(OPENCODE_DIRECT_SETUP_URLS))
    service._resolve_opencode_provider = AsyncMock(return_value=provider)
    direct = await service._start_auth_flow(
        "opencode",
        context=MessageContext(user_id="user", channel_id="direct"),
        force_reset=False,
    )

    assert isinstance(direct, AgentAuthFlow)
    assert direct.waiter_task is None
    assert direct.expires_at_iso is None


@pytest.mark.asyncio
async def test_single_service_fixture_routes_all_callers_to_the_same_registry() -> None:
    """Prove in-instance reuse, not cross-process production exclusion.

    Production intentionally constructs separate AgentAuthService instances in
    the controller and UI-server processes.
    """
    controller = _Controller()
    service = AgentAuthService(controller)
    process = _SyntheticProcess(returncode=0)
    process.stdout = object()
    service._start_codex_process = AsyncMock(return_value=process)
    service._read_codex_output = AsyncMock()
    service._wait_for_completion = AsyncMock()

    context = MessageContext(user_id="user", channel_id="channel")
    await service.start_setup(context, backend="codex", force_reset=False)
    im_flow = service._flows["channel:codex"]

    assert service._web_flows is service._flows_by_id
    assert service._web_flows[im_flow.flow_id] is im_flow

    adapter = AgentAuthNativeOAuthAdapter(
        service,
        auth_status_reader=lambda _backend: {"active_auth_mode": "oauth"},
    )
    with pytest.raises(BackendLoginInProgressError) as adapter_conflict:
        await adapter.start_oauth("source", "openai")
    assert adapter_conflict.value.code == "native_login_in_progress"

    with pytest.raises(BackendLoginInProgressError):
        await service.start_web_setup("codex", force_reset=False, owner_ref="source")

    service._drop_flow(im_flow)
    web_flow = await service.start_web_setup("codex", force_reset=False, owner_ref="source")
    assert service._flows_by_id[web_flow.flow_id] is web_flow

    assert (await adapter.oauth_status(web_flow.flow_id)).flow_id == web_flow.flow_id
    await adapter.cancel_oauth(web_flow.flow_id)


@pytest.mark.asyncio
async def test_model_hub_drives_the_shared_web_flow_through_submit_and_cancel() -> None:
    """Model Hub delegates one Web flow lifecycle within a service instance."""
    service = AgentAuthService(_Controller())
    client = _synthetic_claude_client()
    service._start_claude_control_flow = AsyncMock(
        return_value=(client, "https://claude.ai/oauth/authorize", None)
    )

    async def wait_for_cancel(_flow) -> None:
        await asyncio.Future()

    service._wait_for_claude_completion_web = wait_for_cancel
    service._send_claude_callback = AsyncMock()
    service._terminate_web_flow = AsyncMock()
    adapter = AgentAuthNativeOAuthAdapter(
        service,
        auth_status_reader=lambda _backend: {"active_auth_mode": "oauth"},
    )

    state = await adapter.start_oauth("source", "anthropic")
    flow = service._flows_by_id[state.flow_id]
    assert (await adapter.oauth_status(state.flow_id)).flow_id == flow.flow_id

    submitted = await adapter.submit_oauth(state.flow_id, "authorization#state")
    assert submitted.state == "verifying"
    service._send_claude_callback.assert_awaited_once_with(
        client, "authorization", "state"
    )
    assert service._flows_by_id[state.flow_id] is flow

    await adapter.cancel_oauth(state.flow_id)
    await asyncio.sleep(0)
    service._terminate_web_flow.assert_awaited_once_with(
        flow, final_state="cancelled"
    )
    assert state.flow_id not in service._flows_by_id


@pytest.mark.asyncio
async def test_cancel_keeps_native_claim_until_termination_settles() -> None:
    service = AgentAuthService(_Controller())
    process = _SyntheticProcess(returncode=None)
    service._start_codex_process = AsyncMock(return_value=process)
    service._read_codex_output_web = AsyncMock()
    service._wait_for_codex_completion_web = AsyncMock()
    flow = await service.start_web_setup("codex", force_reset=False)
    termination_started = asyncio.Event()
    finish_termination = asyncio.Event()
    real_terminate = service._terminate_web_flow

    async def terminate(flow, **kwargs) -> None:
        termination_started.set()
        await finish_termination.wait()
        await real_terminate(flow, **kwargs)

    service._terminate_web_flow = terminate
    cancel_task = asyncio.create_task(service.cancel_web_flow(flow.flow_id))
    await termination_started.wait()

    try:
        with pytest.raises(BackendLoginInProgressError):
            await service.start_web_setup("codex", force_reset=False)
    finally:
        finish_termination.set()
        assert await cancel_task == {"ok": True}

    replacement = await service.start_web_setup("codex", force_reset=False)
    assert replacement.flow_id in service._flows_by_id


@pytest.mark.asyncio
async def test_cancel_retains_native_claim_when_termination_raises() -> None:
    service = AgentAuthService(_Controller())
    process = _SyntheticProcess(returncode=None)
    service._start_codex_process = AsyncMock(return_value=process)
    service._read_codex_output_web = AsyncMock()
    service._wait_for_codex_completion_web = AsyncMock()
    flow = await service.start_web_setup("codex", force_reset=False)
    # Keep the lease owned by this flow while the injected termination error
    # is reported. A real waiter would otherwise race the failure with its
    # independent cleanup path.
    flow.waiter_task = None
    service._terminate_web_flow = AsyncMock(side_effect=RuntimeError("terminate failed"))

    with pytest.raises(RuntimeError, match="terminate failed"):
        await service.cancel_web_flow(flow.flow_id)

    assert flow.flow_id in service._flows_by_id
    with pytest.raises(BackendLoginInProgressError):
        await service.start_web_setup("codex", force_reset=False)
    if flow.native_lease is not None:
        flow.native_lease.release()
        flow.native_lease = None
    service._flow_registry.drop(flow)


@pytest.mark.asyncio
@pytest.mark.parametrize("surface,owner", [("web", None), ("web", "source"), ("im", None)])
async def test_explicit_sign_in_supersedes_abandoned_web_flow(surface, owner) -> None:
    """A fresh request retires an abandoned writer before spawning its replacement.

    Existing coverage only rejected concurrent starts; it missed returning users.
    """
    service = AgentAuthService(_Controller())
    process = _SyntheticProcess(returncode=None)
    old = WebAuthFlow(
        flow_id="abandoned", backend="claude", state="awaiting_code",
        source_id=owner if surface == "web" else None, process=process, native_cli=True,
    )
    old.native_lease = await service._acquire_native_lease("claude")
    service._flow_registry.put(old)

    async def start(_context, **_kwargs):
        assert old.state == "cancelled"
        assert old.native_lease is None
        assert process.returncode == 0
        assert old.flow_id not in service._flows_by_id
        return _synthetic_claude_client(), "https://claude.ai/oauth/authorize", None

    async def pending(_flow):
        await asyncio.Future()

    service._start_claude_control_flow = start
    service._wait_for_claude_completion_web = pending
    service._wait_for_claude_completion = pending
    if surface == "web":
        new = await service.start_web_setup("claude", force_reset=False, owner_ref=owner)
    else:
        await service.start_setup(
            MessageContext(user_id="user", channel_id="channel"),
            backend="claude", force_reset=False, claude_login_method="claudeai",
        )
        assert old.state == "cancelled"
        new = service._flows["channel:claude"]
    assert new.flow_id != old.flow_id
    assert new.url == "https://claude.ai/oauth/authorize"
    if surface == "web":
        await service.cancel_web_flow(new.flow_id)
    else:
        await service._terminate_flow(new)


@pytest.mark.asyncio
@pytest.mark.parametrize("existing_kind", ["im", "other_source"])
async def test_new_web_sign_in_preserves_other_owners(existing_kind) -> None:
    """Takeover cannot retire an IM login or another Source's writer."""
    service = AgentAuthService(_Controller())
    if existing_kind == "im":
        old = AgentAuthFlow(
            flow_id="active", backend="claude", settings_key="channel",
            initiator_user_id="user", context=MessageContext(user_id="user", channel_id="channel"),
            process=None, reader_task=None, waiter_task=None, native_cli=True,
        )
    else:
        old = WebAuthFlow(flow_id="active", backend="claude", source_id="other", native_cli=True)
    service._flow_registry.put(old)
    service._start_claude_control_flow = AsyncMock()
    try:
        with pytest.raises(BackendLoginInProgressError):
            await service.start_web_setup("claude", force_reset=False, owner_ref="source")
        assert service._flows_by_id[old.flow_id] is old
        service._start_claude_control_flow.assert_not_awaited()
    finally:
        service._flow_registry.drop(old)
