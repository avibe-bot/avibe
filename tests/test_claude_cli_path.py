from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass, field
from pathlib import Path
import sys
import threading
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import core.agent_auth_service as agent_auth_service_module
import core.handlers.session_handler as session_handler_module
from config.v2_compat import to_app_config
from config.v2_config import (
    AgentsConfig,
    ClaudeConfig,
    CodexConfig,
    OpenCodeConfig,
    RuntimeConfig,
    SlackConfig,
    V2Config,
)
from config.v2_settings import RoutingSettings
from core import git_runtime as git_runtime_module
from core.agent_auth_service import AgentAuthService
from core.handlers.session_handler import SessionHandler
from core.runtime_activation import RuntimeActivationRegistry
from core.runtime_ownership import RuntimeTargetOwnershipSnapshot, SessionRuntimeDisposition
from core.native_dispatch_phase import (
    DISPATCH_PHASE_PREWRITE,
    prewrite_failure_evidence,
    set_dispatch_phase,
)
from core.handlers.model_hub.service import ModelHubError
from core.prompt_registry import prompt_text
from modules.claude_sdk_compat import CLAUDE_SDK_MAX_BUFFER_SIZE
from modules.im import MessageContext
from tests import hang_guard
from tests.fake_pid_helpers import fake_pid
from tests.scenario_harness.model_hub import (
    UNLISTED_MODEL,
    unlisted_model_copy,
    unlisted_model_runtime,
)


@dataclass
class _ClaudeRuntimeConfig:
    permission_mode: str = "bypassPermissions"
    cwd: str = "/tmp/workdir"
    system_prompt: str | None = None
    cli_path: str | None = "/usr/local/bin/claude-proxy"


@dataclass
class _Config:
    platform: str = "slack"
    reply_enhancements: bool = False
    claude: _ClaudeRuntimeConfig = field(default_factory=_ClaudeRuntimeConfig)


class _Sessions:
    @staticmethod
    def get_claude_session_id(settings_key, base_session_id):
        assert settings_key == "test::C123"
        assert base_session_id == "slack_C123"
        return None

    @staticmethod
    def get_agent_session_id(settings_key, base_session_id, agent_name):
        return None

    @staticmethod
    def ensure_agent_session_id(settings_key, agent_name, base_session_id, **_kwargs):
        return "sesk8m4q2p7x"


class _SettingsManager:
    def __init__(self) -> None:
        self.sessions = _Sessions()

    @staticmethod
    def get_channel_settings(settings_key):
        assert settings_key == "test::C123"
        return None

    @staticmethod
    def get_channel_routing(settings_key):
        return None


class _Controller:
    def __init__(self, working_path: Path) -> None:
        self.config = _Config()
        self.im_client = type("IM", (), {"formatter": None})()
        self.settings_manager = _SettingsManager()
        self.platform_settings_managers = {"slack": self.settings_manager}
        self.session_manager = object()
        self.claude_sessions = {}
        self.receiver_tasks = {}
        self.stored_session_mappings = {}
        self._working_path = working_path
        def ownership(target):
            return SimpleNamespace(
                resource_key=target.resource_key,
                disposition=SessionRuntimeDisposition.RECLAIMABLE,
                blocks_reclamation=False,
                needs_session_delivery_wake=False,
                needs_request_wake=False,
            )

        self.runtime_ownership = SimpleNamespace(
            snapshot=ownership,
            snapshot_many=lambda targets: tuple(
                ownership(target) for target in targets
            ),
        )

    def get_cwd(self, context) -> str:
        return str(self._working_path)

    @staticmethod
    def _get_settings_key(context) -> str:
        return context.channel_id

    @staticmethod
    def _get_session_key(context) -> str:
        return f"{getattr(context, 'platform', None) or 'test'}::{context.channel_id}"

    def get_settings_manager_for_context(self, context=None):
        return self.settings_manager


def _run_session(handler: SessionHandler, context: MessageContext):
    return asyncio.run(handler.get_or_create_claude_session(context))


@pytest.mark.asyncio
async def test_native_prompt_stalled_skill_leaves_the_only_shared_worker_free(tmp_path, monkeypatch):
    """A native prompt used to read the Skill itself on the executor needed for admission."""
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from core import managed_skills
    from core.folder_health import FolderTimeout

    root = tmp_path / "project"
    skill = root / ".agents" / "skills" / "example" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("---\nname: example\ndescription: Local example\n---\nBody\n")
    handler = SessionHandler(_Controller(root))
    context = MessageContext(user_id="U123", channel_id="C123")

    async def prompt():
        return await handler._build_claude_system_prompt(
            context, session_key="test::C123", agent_name="claude", session_anchor="slack_C123",
            agent_system_prompt=None, working_path=str(root), model=None,
        )

    healthy = await prompt()
    assert "- example: Local example" in healthy["append"]
    entered, release = threading.Event(), threading.Event()
    original = managed_skills._open_regular_file

    def blocked(*args, **kwargs):
        entered.set()
        release.wait(10)
        return original(*args, **kwargs)

    monkeypatch.setattr(managed_skills, "_open_regular_file", blocked)
    loop = asyncio.get_running_loop()
    with ThreadPoolExecutor(max_workers=1) as worker:
        run = loop.run_in_executor
        monkeypatch.setattr(loop, "run_in_executor", lambda pool, fn, *args: run(pool or worker, fn, *args))
        task = asyncio.create_task(prompt())
        try:
            async with asyncio.timeout(2):
                while not entered.is_set():
                    await asyncio.sleep(0.01)
            assert await asyncio.wait_for(asyncio.to_thread(lambda: "admitted"), 1) == "admitted"
            with pytest.raises(FolderTimeout):
                await asyncio.wait_for(task, 5)
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_claude_prompt_guidance_respects_the_effective_tool_allowlist(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """An admitted server does not imply guidance for tools the agent cannot call."""

    captured: list[dict[str, Any]] = []

    def build_prompt(**kwargs: Any) -> str:
        captured.append(kwargs)
        return "prompt"

    monkeypatch.setattr(
        session_handler_module,
        "build_system_prompt_injection",
        build_prompt,
    )
    handler = SessionHandler(_Controller(tmp_path))
    context = MessageContext(user_id="U123", channel_id="C123")
    common = {
        "context": context,
        "session_key": "test::C123",
        "agent_name": "claude",
        "session_anchor": "slack_C123",
        "agent_system_prompt": None,
        "model": None,
    }

    await handler._build_claude_system_prompt(
        **common,
        agent_allowed_tools=["Read", "Bash"],
    )
    await handler._build_claude_system_prompt(
        **common,
        agent_allowed_tools=["Read", "mcp__avibe_computer__click"],
    )

    assert len(captured) == 2
    assert all("include_computer_use" not in kwargs for kwargs in captured)


@pytest.mark.asyncio
async def test_claude_custom_agent_prompt_preserves_claude_code_preset(
    tmp_path: Path,
) -> None:
    """Custom Vibe Agent instructions append to the claude_code preset instead of replacing it."""
    handler = SessionHandler(_Controller(tmp_path))
    context = MessageContext(user_id="U123", channel_id="C123")
    result = await handler._build_claude_system_prompt(
        context=context,
        session_key="test::C123",
        agent_name="claude-reviewer",
        session_anchor="slack_C123",
        agent_system_prompt="Focus on security boundaries.",
        model="claude-opus-5-6",
    )

    assert isinstance(result, dict)
    assert result["type"] == "preset"
    assert result["preset"] == "claude_code"
    assert result["snapshot"] is False  # Changed instructions reach a chat that exists.
    assert "Focus on security boundaries." in result["append"]


@pytest.mark.asyncio
@pytest.mark.parametrize("speaks", [True, False])
async def test_claude_is_told_that_what_it_writes_is_not_displayed(tmp_path: Path, speaks: bool) -> None:
    """Its own prompt says the opposite. Asked of the call that builds what the real program is given."""
    handler = SessionHandler(_Controller(tmp_path))
    context = MessageContext(user_id="U123", channel_id="C123", platform_specific={"speaks_by_send": True} if speaks else {})
    result = await handler._build_claude_system_prompt(
        context=context, session_key="test::C123", agent_name="claude", session_anchor="slack_C123", agent_system_prompt=None, model="claude-opus-5-6")
    assert isinstance(result, dict)
    assert ("text you output is displayed to the user. In Avibe it is not" in result["append"]) is speaks
    assert ("## Silent replies" in result["append"]) is not speaks


@pytest.mark.parametrize("allowed_tools", [["Read", "Bash"], None])
def test_selected_agent_launch_uses_cli_skill_path_without_computer_use_mcp(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    allowed_tools: list[str] | None,
) -> None:
    """Cold and cached Claude launches carry no backend-specific Computer Use MCP."""

    clients: list[Any] = []
    rendered_prompts: list[str] = []
    loads = 0

    class Client:
        def __init__(self, options: Any) -> None:
            self.options = options
            self.disconnects = 0
            clients.append(self)

        async def connect(self) -> None:
            return None

        async def disconnect(self) -> None:
            self.disconnects += 1

    original_prompt_builder = session_handler_module.build_system_prompt_injection

    def build_prompt(**kwargs: Any) -> str:
        prompt = original_prompt_builder(**kwargs)
        rendered_prompts.append(prompt)
        return prompt

    def load_agent(*_args: Any) -> dict[str, Any]:
        nonlocal loads
        loads += 1
        agent = {
            "prompt": "Agent file prompt must not replace the injected prompt.",
            "model": "inherit",
        }
        if allowed_tools is not None:
            agent["tools"] = allowed_tools
        return agent

    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeSDKClient", Client)
    monkeypatch.setattr(
        session_handler_module,
        "build_system_prompt_injection",
        build_prompt,
    )
    handler = SessionHandler(_Controller(tmp_path))
    monkeypatch.setattr(handler, "_load_agent_file", load_agent)

    async def run() -> tuple[Any, Any]:
        context = MessageContext(user_id="U123", channel_id="C123")
        first = await handler.get_or_create_claude_session(
            context,
            subagent_name="restricted",
            agent_system_prompt="Injected owner policy.",
        )
        second = await handler.get_or_create_claude_session(
            context,
            subagent_name="restricted",
            agent_system_prompt="Injected owner policy.",
        )
        return first, second

    first, second = asyncio.run(run())

    assert second is first
    assert len(clients) == 1
    assert clients[0].disconnects == 0
    assert loads == 2
    assert len(rendered_prompts) == 2
    assert all("Injected owner policy." in prompt for prompt in rendered_prompts)
    assert all("Computer use" not in prompt for prompt in rendered_prompts)
    assert getattr(first.options, "allowed_tools", None) == allowed_tools
    assert first.options.mcp_servers == {}  # no server at all, native ones included


@pytest.mark.parametrize("subagent", [None, "restricted"])
@pytest.mark.parametrize("model,gpt", [("gpt-5.5", True), ("claude-sonnet-4-6", False)])
def test_cold_and_cached_launches_build_the_prompt_for_the_launch_model(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    subagent: str | None,
    model: str,
    gpt: bool,
) -> None:
    """Both launch paths render the same prompt for the model, so a cached client is reused, not replaced."""

    clients: list[Any] = []
    rendered_prompts: list[str] = []
    original_prompt_builder = session_handler_module.build_system_prompt_injection

    class Client:
        def __init__(self, options: Any) -> None:
            self.options = options
            clients.append(self)

        async def connect(self) -> None:
            return None

        async def disconnect(self) -> None:
            return None

    def build_prompt(**kwargs: Any) -> str:
        prompt = original_prompt_builder(**kwargs)
        rendered_prompts.append(prompt)
        return prompt

    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeSDKClient", Client)
    monkeypatch.setattr(session_handler_module, "build_system_prompt_injection", build_prompt)
    handler = SessionHandler(_Controller(tmp_path))
    monkeypatch.setattr(handler, "_load_agent_file", lambda *_args: {"prompt": "Agent file prompt.", "model": "inherit"})

    async def run() -> tuple[Any, Any]:
        context = MessageContext(user_id="U123", channel_id="C123")
        first = await handler.get_or_create_claude_session(context, subagent_name=subagent, subagent_model=model)
        second = await handler.get_or_create_claude_session(context, subagent_name=subagent, subagent_model=model)
        return first, second

    first, second = asyncio.run(run())

    assert second is first and len(clients) == 1
    assert len(rendered_prompts) == 2
    guidance = prompt_text("gpt-reporting-prompt")
    assert [prompt.count(guidance) for prompt in rendered_prompts] == [int(gpt)] * 2


class _StubClaudeAgentOptions:
    def __init__(self, **kwargs: Any) -> None:
        for key, value in kwargs.items():
            setattr(self, key, value)
        if not hasattr(self, "cli_path"):
            self.cli_path = None
        self.continue_conversation = False


def _disconnect_counting_client(captured: dict[str, Any]):
    """Stub ClaudeSDKClient that records how many times it was disconnected."""

    class _StubClaudeSDKClient:
        def __init__(self, options):
            captured["disconnects"] = 0

        async def connect(self) -> None:
            return None

        async def disconnect(self) -> None:
            captured["disconnects"] += 1

    return _StubClaudeSDKClient


def test_to_app_config_preserves_claude_cli_path() -> None:
    v2 = V2Config(
        mode="self_host",
        version="2",
        slack=SlackConfig(),
        runtime=RuntimeConfig(default_cwd="/tmp/workdir"),
        agents=AgentsConfig(claude=ClaudeConfig(cli_path="/usr/local/bin/claude-proxy")),
    )

    compat = to_app_config(v2)

    assert compat.claude.cli_path == "/usr/local/bin/claude-proxy"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("configured_cli", "expected_cli"),
    [
        ("/usr/local/bin/claude-new", "/usr/local/bin/claude-new"),
        ("  /usr/local/bin/claude-new  ", "/usr/local/bin/claude-new"),
        ("  claude  ", None),
    ],
)
async def test_web_auth_uses_configured_claude_cli_path_without_session_handler(
    monkeypatch,
    configured_cli: str,
    expected_cli: str | None,
) -> None:
    captured: dict[str, Any] = {}

    class _StubClaudeSDKClient:
        def __init__(self, options):
            captured["options"] = options

        async def connect(self) -> None:
            captured["connected"] = True

    class _Governor:
        @staticmethod
        def apply_to_pid(_pid, label="agent"):
            captured["governor_label"] = label

    monkeypatch.setattr(agent_auth_service_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
    monkeypatch.setattr(agent_auth_service_module.claude_sdk, "ClaudeSDKClient", _StubClaudeSDKClient)
    monkeypatch.setattr(agent_auth_service_module, "get_claude_client_pid", lambda _client: None)
    monkeypatch.setattr(agent_auth_service_module, "governor_from_controller", lambda _controller: _Governor())

    controller = SimpleNamespace(
        config=SimpleNamespace(
            agents=SimpleNamespace(
                claude=SimpleNamespace(
                    cli_path=configured_cli,
                    auth_mode="oauth",
                    api_key=None,
                    base_url=None,
                )
            )
        )
    )
    service = object.__new__(AgentAuthService)
    service.controller = controller

    await service._create_claude_control_client()

    assert captured["connected"] is True
    assert captured["options"].cli_path == expected_cli


def test_to_app_config_resolves_all_desktop_backend_executables(monkeypatch, tmp_path: Path) -> None:
    binaries = {
        "claude": tmp_path / ".local" / "bin" / "claude",
        "codex": tmp_path / ".local" / "bin" / "codex",
        "opencode": tmp_path / ".opencode" / "bin" / "opencode",
    }
    for binary in binaries.values():
        binary.parent.mkdir(parents=True, exist_ok=True)
        binary.write_text("#!/bin/sh\n", encoding="utf-8")
        binary.chmod(0o755)

    monkeypatch.setenv("AVIBE_DESKTOP_MANAGED_RUNTIME", "1")
    monkeypatch.setenv("PATH", "")
    monkeypatch.setattr("vibe.cli_paths.Path.home", lambda: tmp_path)
    v2 = V2Config(
        mode="self_host",
        version="2",
        slack=SlackConfig(),
        runtime=RuntimeConfig(default_cwd="/tmp/workdir"),
        agents=AgentsConfig(
            claude=ClaudeConfig(cli_path="  claude  "),
            codex=CodexConfig(cli_path="codex"),
            opencode=OpenCodeConfig(cli_path="opencode"),
        ),
    )

    compat = to_app_config(v2)

    assert compat.claude.cli_path == str(binaries["claude"])
    assert compat.codex is not None
    assert compat.codex.binary == str(binaries["codex"])
    assert compat.opencode is not None
    assert compat.opencode.binary == str(binaries["opencode"])


def test_auth_service_projects_only_raw_backend_selectors(monkeypatch, tmp_path: Path) -> None:
    installed = tmp_path / ".local" / "bin" / "claude"
    installed.parent.mkdir(parents=True)
    installed.write_text("#!/bin/sh\n", encoding="utf-8")
    installed.chmod(0o755)
    monkeypatch.setenv("AVIBE_DESKTOP_MANAGED_RUNTIME", "1")
    monkeypatch.setenv("PATH", "")
    monkeypatch.setattr("vibe.cli_paths.Path.home", lambda: tmp_path)

    web_service = object.__new__(AgentAuthService)
    web_service.controller = SimpleNamespace(
        config=SimpleNamespace(agents=SimpleNamespace(claude=SimpleNamespace(cli_path="claude")))
    )
    live_service = object.__new__(AgentAuthService)
    live_service.controller = SimpleNamespace(config=SimpleNamespace(claude=SimpleNamespace(cli_path="claude")))

    # The Web stub reads raw V2 selectors and projects them like to_app_config.
    assert web_service._get_cli_binary("claude") == str(installed)
    # A live controller's AppCompatConfig is already projected; keep it as-is.
    assert live_service._get_cli_binary("claude") == "claude"

    web_service.controller.config.agents.claude.cli_path = "  claude  "
    assert web_service._get_cli_binary("claude") == str(installed)


def test_to_app_config_keeps_missing_private_backend_selectors_off_path(monkeypatch, tmp_path: Path) -> None:
    from vibe.cli_paths import resolve_cli_path

    private_root = tmp_path / "private-backends"
    external_root = tmp_path / "external-bin"
    external_root.mkdir()
    suffix = ".exe" if os.name == "nt" else ""
    selected = {}
    for backend in ("claude", "codex", "opencode"):
        name = backend + suffix
        selected[backend] = private_root / backend / "releases" / "missing" / name
        external = external_root / name
        external.write_bytes(b"MZ\0\0" if os.name == "nt" else b"#!/bin/sh\n")
        external.chmod(0o755)

    monkeypatch.setenv("AVIBE_DESKTOP_MANAGED_RUNTIME", "1")
    monkeypatch.setenv("AVIBE_DESKTOP_RUNTIME_ROOT", str(tmp_path / "runtime"))
    monkeypatch.setenv("AVIBE_DESKTOP_BACKENDS_ROOT", str(private_root))
    monkeypatch.setenv("PATH", str(external_root))
    monkeypatch.setattr(
        "vibe.cli_paths._candidate_cli_paths",
        lambda binary, **_kwargs: [Path(binary)] if Path(binary).is_absolute() else [],
    )
    v2 = V2Config(
        mode="self_host",
        version="2",
        slack=SlackConfig(),
        runtime=RuntimeConfig(default_cwd=str(tmp_path)),
        agents=AgentsConfig(
            claude=ClaudeConfig(cli_path=str(selected["claude"])),
            codex=CodexConfig(cli_path=str(selected["codex"])),
            opencode=OpenCodeConfig(cli_path=str(selected["opencode"])),
        ),
    )

    compat = to_app_config(v2)

    assert compat.claude.cli_path == str(selected["claude"])
    assert compat.codex is not None and compat.codex.binary == str(selected["codex"])
    assert compat.opencode is not None and compat.opencode.binary == str(selected["opencode"])
    assert resolve_cli_path(str(tmp_path / "other" / ("claude" + suffix)), include_npm_global=False) == str(
        external_root / ("claude" + suffix)
    )

    published = tmp_path / "published" / ("codex" + suffix)
    monkeypatch.setattr("vibe.cli_paths.resolve_published_desktop_backend", lambda _backend: str(published))
    assert resolve_cli_path(str(selected["codex"]), include_npm_global=False) == str(published)


def test_session_handler_passes_configured_claude_cli_path(monkeypatch, tmp_path: Path) -> None:
    captured: dict[str, Any] = {}

    class _StubClaudeSDKClient:
        def __init__(self, options):
            captured["options"] = options

        async def connect(self) -> None:
            captured["connected"] = True

    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeSDKClient", _StubClaudeSDKClient)

    controller = _Controller(tmp_path)
    handler = SessionHandler(controller)
    context = MessageContext(user_id="U123", channel_id="C123")

    client = _run_session(handler, context)

    assert captured["connected"] is True
    assert captured["options"].cli_path == "/usr/local/bin/claude-proxy"
    assert captured["options"].max_buffer_size == CLAUDE_SDK_MAX_BUFFER_SIZE
    assert captured["options"].skills == []
    assert captured["options"].env["AVIBE_SKILL_WORKING_DIR"] == str(tmp_path.resolve())
    assert controller.claude_sessions[f"slack_C123:{tmp_path}"] is client
    assert getattr(client, "_vibe_runtime_base_session_id") == "slack_C123"
    assert getattr(client, "_vibe_runtime_session_key") == f"slack_C123:{tmp_path}"


@pytest.mark.parametrize("channel", ["hub", "native_cli"])
@pytest.mark.parametrize("requested", [None, "none", "medium", "max", "custom-effort"])
def test_session_handler_uses_exact_launch_reasoning_catalog(
    monkeypatch,
    tmp_path: Path,
    channel: str,
    requested: str | None,
) -> None:
    from modules.agents.model_hub import ModelHubLaunch

    captured: dict[str, Any] = {}

    class _StubClaudeSDKClient:
        def __init__(self, options):
            captured["options"] = options

        async def connect(self) -> None:
            return None

    class _Runtime:
        async def resolve(self, backend, requested_model, **_kwargs):
            return ModelHubLaunch(
                backend=backend,
                channel=channel,
                requested_model=requested_model,
                target_model=requested_model,
                runtime_model=requested_model,
                source_id="src_native01",
                gateway_base_url="http://127.0.0.1:9/fixture",
                gateway_token="fixture-gateway-token",
                context_window=128_000,
                max_output_tokens=32_000,
                reasoning_efforts=("none", "medium", "max", "custom-effort"),
            )

    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeSDKClient", _StubClaudeSDKClient)
    monkeypatch.setattr(
        "vibe.api.direct_reasoning_efforts",
        lambda *_args: ["low"],
    )

    controller = _Controller(tmp_path)
    controller.model_hub_runtime = _Runtime()
    controller.settings_manager.get_channel_routing = lambda _key: RoutingSettings(
        model="claude-opus-4-6",
        reasoning_effort=requested,
    )
    handler = SessionHandler(controller)
    context = MessageContext(user_id="U123", channel_id="C123")

    _run_session(handler, context)

    if requested == "none":
        assert captured["options"].thinking == {"type": "disabled"}
        assert getattr(captured["options"], "effort", None) is None
    else:
        assert getattr(captured["options"], "thinking", None) is None
        assert getattr(captured["options"], "effort", None) == requested
    assert captured["options"].env["CLAUDE_CODE_MAX_CONTEXT_TOKENS"] == "128000"
    assert captured["options"].env["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] == "32000"

    # Exercise the installed SDK's real argument serializer without starting a
    # CLI or contacting a model. Capturing our own kwargs alone is insufficient.
    from claude_agent_sdk import ClaudeAgentOptions
    from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport

    command = SubprocessCLITransport(
        prompt="isolated parameter probe",
        options=ClaudeAgentOptions(**vars(captured["options"])),
    )._build_command()
    if requested == "none":
        assert command[command.index("--thinking") + 1] == "disabled"
        assert "--effort" not in command
    else:
        assert "--thinking" not in command
        if requested is None:
            assert "--effort" not in command
        else:
            assert command[command.index("--effort") + 1] == requested


@pytest.mark.parametrize("declared", [False, True])
def test_session_handler_turns_thinking_off_only_when_the_model_declares_none(
    monkeypatch,
    tmp_path: Path,
    declared: bool,
) -> None:
    """The legacy launch path follows the exact model catalog too."""

    captured: dict[str, Any] = {}

    class _StubClaudeSDKClient:
        def __init__(self, options):
            captured["options"] = options

        async def connect(self) -> None:
            return None

    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeSDKClient", _StubClaudeSDKClient)
    monkeypatch.setattr(
        "vibe.api.direct_reasoning_efforts",
        lambda *_args: ["low", "none"] if declared else ["low"],
    )

    controller = _Controller(tmp_path)
    controller.settings_manager.get_channel_routing = lambda _key: RoutingSettings(
        model="claude-opus-4-6",
        reasoning_effort="none",
    )
    handler = SessionHandler(controller)
    context = MessageContext(user_id="U123", channel_id="C123")

    _run_session(handler, context)

    assert getattr(captured["options"], "thinking", None) == (
        {"type": "disabled"} if declared else None
    )
    assert getattr(captured["options"], "effort", None) is None


@pytest.mark.parametrize("channel", ["direct", "hub", "native_cli"])
@pytest.mark.parametrize("subagent", [False, True])
@pytest.mark.parametrize("waiting", [False, True])
@pytest.mark.parametrize(
    ("before", "after", "next_model", "expected"),
    [
        ("none", "medium", "思考模型", "medium"),
        ("medium", "none", "思考模型", "none"),
        ("none", None, "思考模型", None),
        (None, "none", "思考模型", "none"),
        ("none", "none", "ordinary-model", None),
        ("medium", "custom-effort", "思考模型", "custom-effort"),
        ("none", "none", "思考模型", "none"),
        ("medium", "medium", "思考模型", "medium"),
        (None, "unsupported", "思考模型", None),
    ],
)
def test_cached_claude_rechecks_effective_reasoning_and_preserves_resume(
    monkeypatch, tmp_path, channel, subagent, waiting, before, after, next_model, expected,
) -> None:
    from hashlib import sha256

    from core import system_prompt_injection
    from modules.agents.model_hub import ModelHubLaunch

    # This tests reasoning changes, not late publication of the built-in Skills.
    catalog = tmp_path / "fixture-catalog"
    skill = catalog / "fixture"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: fixture\ndescription: Fixture skill.\n---\nFixture.\n")
    monkeypatch.setenv("AVIBE_BUILTIN_SKILLS_ROOT", str(catalog))
    builds = []
    render = system_prompt_injection.build_system_prompt_blocks

    def observe_blocks(**kwargs):
        blocks = render(**kwargs)
        builds.append({b.module_id: sha256(b.text.encode()).hexdigest()[:12] for b in blocks})
        return blocks

    monkeypatch.setattr(system_prompt_injection, "build_system_prompt_blocks", observe_blocks)

    def prompt_delta():
        before_blocks, after_blocks = builds[:2]
        return "prompt builds 1 -> 2: " + ", ".join(
            f"{name}={before_blocks.get(name, 'absent')}->{after_blocks.get(name, 'absent')}"
            for name in sorted(before_blocks.keys() | after_blocks.keys())
            if before_blocks.get(name) != after_blocks.get(name)
        )

    clients = []
    catalogs = {
        "思考模型": ["low", "medium", "none", "custom-effort"],
        "ordinary-model": ["low", "medium"],
    }

    class Client:
        def __init__(self, options):
            self.options = options
            self.disconnects = 0
            self.model_calls = []
            clients.append(self)

        async def connect(self):
            pass

        async def disconnect(self):
            self.disconnects += 1

        async def set_model(self, model):
            self.model_calls.append(model)

    class Runtime:
        async def resolve(self, backend, requested_model, **_kwargs):
            return ModelHubLaunch(
                backend=backend, channel=channel, requested_model=requested_model,
                target_model=requested_model, runtime_model=requested_model,
                source_id="src_test01", gateway_base_url="http://127.0.0.1:9/fixture",
                gateway_token="fixture-token",
                reasoning_efforts=tuple(catalogs[requested_model]),
            )

    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeSDKClient", Client)
    monkeypatch.setattr(
        "vibe.api.direct_reasoning_efforts",
        lambda _backend, model: catalogs.get(model),
    )
    controller = _Controller(tmp_path)
    controller.model_hub_runtime = Runtime()
    routing = RoutingSettings(model="思考模型", reasoning_effort=before)
    controller.settings_manager.get_channel_routing = lambda _key: routing
    native_id = "native-resume-unchanged"
    controller.settings_manager.sessions.get_claude_session_id = lambda *_args: native_id
    controller.settings_manager.sessions.get_agent_session_id = lambda *_args, **_kw: native_id
    handler = SessionHandler(controller)
    monkeypatch.setattr(handler, "_load_agent_file", lambda *_args: {"prompt": "Review 中文", "model": "思考模型"})
    context = MessageContext(user_id="U123", channel_id="C123")

    async def run():
        kwargs = {"subagent_name": "reviewer"} if subagent else {}
        first = await handler.get_or_create_claude_session(context, **kwargs)
        assert await handler.get_or_create_claude_session(context, **kwargs) is first, prompt_delta()
        routing.model = next_model
        routing.reasoning_effort = after
        if waiting:
            # An in-flight creator can publish an older configuration after the
            # initial cache check. Its result must pass the same reuse policy.
            key = first._vibe_runtime_session_key
            controller.claude_sessions.pop(key)

            async def publish_waiting_client(composite_key):
                assert composite_key == key
                controller.claude_sessions[key] = first
                return first

            monkeypatch.setattr(handler, "_wait_for_claude_session_create", publish_waiting_client)
        second = await handler.get_or_create_claude_session(context, **kwargs)
        changed = before != expected
        assert (second is not first) is changed
        assert first.disconnects == int(changed)
        assert len(clients) == 1 + int(changed)
        assert second.options.resume == native_id
        assert second.options.fork_session is False
        assert getattr(second.options, "thinking", None) == (
            {"type": "disabled"} if expected == "none" else None
        )
        assert getattr(second.options, "effort", None) == (None if expected == "none" else expected)
        assert await handler.get_or_create_claude_session(context, **kwargs) is second
        assert len(clients) == 1 + int(changed)

    asyncio.run(run())


@pytest.mark.parametrize("change", ["reasoning_effort", "runtime_renewal", "model_hub_launch", "caller"])
def test_claude_launch_change_keeps_a_busy_client_until_its_session_is_idle(monkeypatch, tmp_path, change) -> None:
    """RUNTIME-GEN-001: a launch change never makes a session's turn wait.

    While background work the session started still runs, its next turn stays
    on the current client, and the first turn after the session is idle gets a
    new client built from the changed inputs. A turn whose Model Hub launch the
    current client cannot carry, or that comes from a different caller, replaces
    it at once and interrupts that work.
    """
    from modules.agents.model_hub import ModelHubLaunch

    clients = []
    tokens = ["first-launch-token"]

    class Client:
        def __init__(self, options):
            self.options = options
            self.disconnected = False
            clients.append(self)

        async def connect(self):
            pass

        async def disconnect(self):
            assert self._vibe_runtime_session_key not in handler.active_sessions
            self.disconnected = True

    class Runtime:
        async def resolve(self, backend, requested_model, **_kwargs):
            return ModelHubLaunch(
                backend=backend, channel="hub", requested_model=requested_model,
                target_model=requested_model, runtime_model=requested_model,
                source_id="src_launchfixture", gateway_base_url="http://127.0.0.1:18443/claude",
                gateway_token=tokens[0], reasoning_efforts=("none", "medium"),
            )

    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeSDKClient", Client)
    monkeypatch.setattr(
        "vibe.api.direct_reasoning_efforts",
        lambda *_args: ["none", "medium"],
    )
    controller = _Controller(tmp_path)
    controller.model_hub_runtime = Runtime()
    controller.agent_service = SimpleNamespace(force_end_runtime_activities=Mock())
    routing = RoutingSettings(model="claude-opus-4-6", reasoning_effort="none")
    controller.settings_manager.get_channel_routing = lambda _key: routing
    handler = SessionHandler(controller)
    context = MessageContext(user_id="U123", channel_id="C123")
    callers = [{"AVIBE_CALLER_FIXTURE": "first"}]
    monkeypatch.setattr(handler, "_caller_env_for_context", lambda _context: dict(callers[0]))

    async def run():
        first = await handler.get_or_create_claude_session(context)
        key = first._vibe_runtime_session_key
        handler.active_sessions.add(key)
        if change == "reasoning_effort":
            routing.reasoning_effort = "medium"
        elif change == "runtime_renewal":
            handler.renew_runtime()
        elif change == "caller":
            callers[0] = {"AVIBE_CALLER_FIXTURE": "second"}
        else:
            tokens[0] = "second-launch-token"

        during = await hang_guard.within(
            handler.get_or_create_claude_session(context), "the busy session to keep its client"
        )
        if change in {"model_hub_launch", "caller"}:
            assert during is not first and first.disconnected
            controller.agent_service.force_end_runtime_activities.assert_called_once_with("claude", key)
            return
        assert during is first and not first.disconnected
        controller.agent_service.force_end_runtime_activities.assert_not_called()

        handler.active_sessions.remove(key)
        after = await hang_guard.within(
            handler.get_or_create_claude_session(context), "the idle session to take the new launch"
        )
        assert first.disconnected and after is not first
        if change == "reasoning_effort":
            assert after.options.effort == "medium"
        assert len(clients) == 2
        assert await handler.get_or_create_claude_session(context) is after

    asyncio.run(run())


def test_a_renewal_during_client_creation_leaves_one_coherent_launch_config(monkeypatch, tmp_path) -> None:
    """RUNTIME-GEN-001: a client is launched from the config it started with.

    A save that lands while the client is being created changes neither its
    CLI path nor its epoch midway; the session's next turn moves it.
    """
    captured = {}

    class Client:
        def __init__(self, options):
            captured["options"] = options

        async def connect(self):
            pass

    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeSDKClient", Client)
    controller = _Controller(tmp_path)
    handler = SessionHandler(controller)
    build_prompt = handler._build_claude_system_prompt

    async def renew_while_building(*args, **kwargs):
        controller.config.claude = _ClaudeRuntimeConfig(cli_path="/opt/renewed/claude")
        handler.renew_runtime()
        return await build_prompt(*args, **kwargs)

    monkeypatch.setattr(handler, "_build_claude_system_prompt", renew_while_building)

    client = _run_session(handler, MessageContext(user_id="U123", channel_id="C123"))

    assert captured["options"].cli_path == "/usr/local/bin/claude-proxy"
    assert client._vibe_runtime_epoch == 0


def test_a_renewal_during_hub_launch_resolution_leaves_one_coherent_launch_config(monkeypatch, tmp_path) -> None:
    """RUNTIME-GEN-001: a turn's whole configuration is one load at admission.

    A save and renewal that land while the turn is still resolving its Model Hub
    launch, before any client exists, change neither the CLI path nor the
    epoch it launches with; the session's next turn moves it.
    """
    from modules.agents import model_hub as model_hub_module

    captured = {}

    class Client:
        def __init__(self, options):
            captured["options"] = options

        async def connect(self):
            pass

    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeSDKClient", Client)
    controller = _Controller(tmp_path)
    handler = SessionHandler(controller)
    resolve = model_hub_module.resolve_model_hub_launch

    async def renew_while_resolving(*args, **kwargs):
        controller.config.claude = _ClaudeRuntimeConfig(cli_path="/opt/renewed/claude")
        handler.renew_runtime()
        return await resolve(*args, **kwargs)

    monkeypatch.setattr(model_hub_module, "resolve_model_hub_launch", renew_while_resolving)

    client = _run_session(handler, MessageContext(user_id="U123", channel_id="C123"))

    assert captured["options"].cli_path == "/usr/local/bin/claude-proxy"
    assert client._vibe_runtime_epoch == 0


def test_a_config_save_that_only_changes_live_fields_renews_no_client() -> None:
    """RUNTIME-GEN-005: an idle-timeout save keeps every cached client; other changes renew."""
    from modules.agents.claude_agent import ClaudeAgent

    def agent_with(config):
        agent = ClaudeAgent.__new__(ClaudeAgent)
        agent.config = SimpleNamespace(claude=config)
        agent.controller = SimpleNamespace(config=SimpleNamespace(claude=config), claude_runtime_epoch=0)
        agent.session_handler = SimpleNamespace(config=None, renew_runtime=Mock())
        return agent

    base = _ClaudeRuntimeConfig()
    cases = [
        (_ClaudeRuntimeConfig(), True, False),
        (_ClaudeRuntimeConfig(cli_path="/opt/other/claude"), True, True),
        (_ClaudeRuntimeConfig(), False, True),
    ]
    for saved, config_save, renews in cases:
        saved.idle_timeout_seconds = 60
        agent = agent_with(base)
        base.idle_timeout_seconds = 3600

        asyncio.run(agent.renew_runtime(saved, config_save=config_save))

        assert agent.controller.config.claude is saved
        assert agent.session_handler.renew_runtime.called is renews


@pytest.mark.parametrize("channel", ["hub", "native_cli"])
@pytest.mark.parametrize("explicit", [None, "", "333333"])
@pytest.mark.parametrize("has_metadata", [False, True])
def test_session_handler_preserves_explicit_limits_and_passes_alias_planning_metadata(
    monkeypatch, tmp_path: Path, channel, explicit, has_metadata,
) -> None:
    import json
    from modules.agents.model_hub import ModelHubLaunch

    captured = {}
    keys = ("CLAUDE_CODE_MAX_CONTEXT_TOKENS", "CLAUDE_CODE_MAX_OUTPUT_TOKENS")
    for key in keys:
        if explicit is None:
            monkeypatch.delenv(key, raising=False)
        else:
            monkeypatch.setenv(key, explicit)

    class Client:
        def __init__(self, options):
            captured["options"] = options

        async def connect(self):
            pass

    class Runtime:
        async def resolve(self, backend, requested_model, **_kwargs):
            return ModelHubLaunch(
                backend=backend, channel=channel,
                requested_model=requested_model, target_model="custom-upstream",
                runtime_model="custom-upstream", source_id="src_limitfixture",
                gateway_base_url="http://127.0.0.1:18443/claude",
                gateway_token="limit-fixture-token",
                context_window=128_000 if has_metadata else None,
                max_output_tokens=32_000 if has_metadata else None,
            )

    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeSDKClient", Client)
    controller = _Controller(tmp_path)
    controller.model_hub_runtime = Runtime()
    controller.settings_manager.get_channel_routing = lambda _: RoutingSettings(model="planning-alias")
    context = MessageContext(user_id="U123", channel_id="C123")
    client = _run_session(SessionHandler(controller), context)

    options = captured["options"]
    assert options.extra_args["model"] == "custom-upstream"
    # The caller may know only the channel alias. Reopening needs that
    # selection and the resolved runtime model, even on the first cold write.
    from modules.agents.claude_agent import ClaudeAgent

    route = ClaudeAgent._primary_route(SimpleNamespace(context=context, working_path=str(tmp_path)), client)
    assert (route["selection"], route["model"]) == ("planning-alias", "custom-upstream")
    for key, fallback in zip(keys, ("128000", "32000")):
        expected = explicit if explicit is not None else fallback if has_metadata else None
        assert options.env.get(key) == expected
        assert key not in json.loads(options.settings).get("env", {})
    assert options.setting_sources == ["user", "project", "local"]
    # Native MCP is off: agents call MCP through `vibe mcp`.
    assert (options.strict_mcp_config, options.mcp_servers) == (True, {})


def test_session_handler_pins_hub_connection_in_launch_settings(monkeypatch, tmp_path: Path) -> None:
    import json
    from modules.agents.model_hub import ModelHubLaunch

    captured = {}

    class Client:
        def __init__(self, options):
            captured["options"] = options

        async def connect(self):
            pass

    class Runtime:
        async def resolve(self, backend, requested_model, **kwargs):
            return ModelHubLaunch(
                backend=backend, channel="hub", requested_model=requested_model,
                target_model="gpt-6-astra", runtime_model=requested_model,
                source_id="src_hubsettings", gateway_base_url="http://127.0.0.1:18443/claude",
                gateway_token="hub-settings-fixture-token",
            )

    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeSDKClient", Client)
    controller = _Controller(tmp_path)
    controller.model_hub_runtime = Runtime()
    controller.settings_manager.get_channel_routing = lambda _: RoutingSettings(model="claude-opus-5")
    _run_session(SessionHandler(controller), MessageContext(user_id="U123", channel_id="C123"))

    options = captured["options"]
    settings = json.loads(options.settings)
    assert settings["env"]["ANTHROPIC_BASE_URL"] == options.env["ANTHROPIC_BASE_URL"]
    assert settings["env"]["ANTHROPIC_AUTH_TOKEN"] == "hub-settings-fixture-token"
    assert settings["env"]["ANTHROPIC_API_KEY"] == ""
    assert settings["autoMemoryEnabled"] is False
    assert options.setting_sources == ["user", "project", "local"]
    # Native MCP is off: agents call MCP through `vibe mcp`.
    assert (options.strict_mcp_config, options.mcp_servers) == (True, {})
    assert options.extra_args["model"] == "claude-opus-5"


def test_session_handler_recreates_cached_claude_client_when_catalog_limits_change(
    monkeypatch,
    tmp_path: Path,
) -> None:
    from modules.agents.model_hub import ModelHubLaunch

    captured: dict[str, Any] = {"clients": []}

    class _StubClaudeSDKClient:
        def __init__(self, options):
            self.options = options
            self.disconnects = 0
            captured["clients"].append(self)

        async def connect(self) -> None:
            return None

        async def disconnect(self) -> None:
            self.disconnects += 1

    class _Runtime:
        def __init__(self) -> None:
            self.context_windows = iter((128_000, 256_000))

        async def resolve(self, backend, requested_model, **_kwargs):
            context_window = next(self.context_windows)
            return ModelHubLaunch(
                backend=backend,
                channel="native_cli",
                requested_model=requested_model,
                target_model=requested_model,
                runtime_model=requested_model,
                source_id="src_native01",
                context_window=context_window,
                max_output_tokens=32_000,
                reasoning_efforts=("high",),
            )

    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeSDKClient", _StubClaudeSDKClient)

    controller = _Controller(tmp_path)
    controller.model_hub_runtime = _Runtime()
    controller.settings_manager.get_channel_routing = lambda _key: RoutingSettings(
        model="claude-opus-4-6",
        reasoning_effort="high",
    )
    handler = SessionHandler(controller)
    context = MessageContext(user_id="U123", channel_id="C123")

    first_client = _run_session(handler, context)
    second_client = _run_session(handler, context)

    assert first_client is not second_client
    assert first_client.disconnects == 1
    assert len(captured["clients"]) == 2
    assert first_client.options.env["CLAUDE_CODE_MAX_CONTEXT_TOKENS"] == "128000"
    assert second_client.options.env["CLAUDE_CODE_MAX_CONTEXT_TOKENS"] == "256000"


def test_session_handler_injects_vendored_git_into_gitless_child_env(
    monkeypatch,
    tmp_path: Path,
) -> None:
    captured: dict[str, Any] = {}

    class _StubClaudeSDKClient:
        def __init__(self, options):
            captured["options"] = options

        async def connect(self) -> None:
            return None

    def inject_git(env, *, base_env, working_dir):
        assert "PATH" not in env
        assert base_env is session_handler_module.os.environ
        assert working_dir == str(tmp_path)
        env["PATH"] = "/managed/git/bin"
        return True

    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeSDKClient", _StubClaudeSDKClient)
    monkeypatch.setattr(git_runtime_module, "prepend_vendored_git_to_path", inject_git)

    _run_session(
        SessionHandler(_Controller(tmp_path)),
        MessageContext(user_id="U123", channel_id="C123"),
    )

    assert captured["options"].env["PATH"] == "/managed/git/bin"


def test_session_handler_moves_claude_process_into_agent_cgroup(monkeypatch, tmp_path: Path) -> None:
    calls: list[tuple[int, str]] = []

    class _StubClaudeSDKClient:
        def __init__(self, options):
            self._transport = type("Transport", (), {"_process": type("Process", (), {"pid": fake_pid(2)})()})()

        async def connect(self) -> None:
            return None

    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeSDKClient", _StubClaudeSDKClient)

    controller = _Controller(tmp_path)
    handler = SessionHandler(controller)

    monkeypatch.setattr(
        session_handler_module,
        "governor_from_controller",
        lambda _controller: type(
            "Governor",
            (),
            {"apply_to_pid": lambda self, pid, label="agent": calls.append((pid, label)) or True},
        )(),
    )

    _run_session(handler, MessageContext(user_id="U123", channel_id="C123"))

    assert calls == [(fake_pid(2), "claude")]


def test_session_handler_keeps_sdk_default_for_default_claude_binary(monkeypatch, tmp_path: Path) -> None:
    captured: dict[str, Any] = {}

    class _StubClaudeSDKClient:
        def __init__(self, options):
            captured["options"] = options

        async def connect(self) -> None:
            captured["connected"] = True

    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeSDKClient", _StubClaudeSDKClient)

    controller = _Controller(tmp_path)
    controller.config.claude.cli_path = "claude"
    handler = SessionHandler(controller)
    context = MessageContext(user_id="U123", channel_id="C123")

    _run_session(handler, context)

    assert captured["connected"] is True
    assert captured["options"].cli_path is None


def test_session_handler_sets_claude_fork_session_for_pending_native_fork(monkeypatch, tmp_path: Path) -> None:
    captured: dict[str, Any] = {}

    class _StubClaudeSDKClient:
        def __init__(self, options):
            captured["options"] = options

        async def connect(self) -> None:
            captured["connected"] = True

    class _ForkSessions(_Sessions):
        @staticmethod
        def get_claude_session_id(settings_key, base_session_id):
            return None

    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeSDKClient", _StubClaudeSDKClient)

    controller = _Controller(tmp_path)
    controller.settings_manager.sessions = _ForkSessions()
    handler = SessionHandler(controller)
    context = MessageContext(
        user_id="scheduled",
        channel_id="ses-target",
        platform="avibe",
        platform_specific={
            "agent_session_target": {
                "id": "ses-target",
                "agent_backend": "claude",
                "native_session_id": "",
                "model": "claude-sonnet-4-5",
                "reasoning_effort": "high",
                "native_session_fork": {
                    "source_session_id": "ses-source",
                    "source_native_session_id": "claude-source",
                    "source_backend": "claude",
                },
            }
        },
    )

    client = _run_session(handler, context)

    assert captured["connected"] is True
    assert captured["options"].resume == "claude-source"
    assert captured["options"].fork_session is True
    assert captured["options"].extra_args == {
        "replay-user-messages": None,
        "model": "claude-sonnet-4-5",
    }
    assert captured["options"].settings == '{"autoMemoryEnabled":false}'
    assert captured["options"].effort == "high"
    assert not hasattr(client, "_vibe_native_session_id")
    prompt_value = captured["options"].system_prompt
    prompt = prompt_value["append"] if isinstance(prompt_value, dict) else prompt_value
    assert "Current session id: `ses-target`" in prompt
    assert "This Agent Session was forked from `ses-source`." in prompt
    assert "The authoritative Avibe session id for this fork is `ses-target`." in prompt
    assert "treat it as historical source-context only" in prompt
    assert "use `ses-target` for Show Pages" not in prompt


def test_session_handler_disallows_remote_unsafe_claude_tools(monkeypatch, tmp_path: Path) -> None:
    captured: dict[str, Any] = {}

    class _StubClaudeSDKClient:
        def __init__(self, options):
            captured["options"] = options

        async def connect(self) -> None:
            captured["connected"] = True

    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeSDKClient", _StubClaudeSDKClient)

    controller = _Controller(tmp_path)
    handler = SessionHandler(controller)
    context = MessageContext(user_id="U123", channel_id="C123")

    _run_session(handler, context)

    assert captured["connected"] is True
    expected = ["AskUserQuestion", "EnterPlanMode", "ExitPlanMode", "Skill"]
    if not session_handler_module.claude_sdk.CLAUDE_SDK_HOOKS_AVAILABLE or session_handler_module.claude_sdk.HookMatcher is None:
        expected.append("Workflow")
    assert captured["options"].disallowed_tools == expected


def test_claude_bash_hook_does_not_inject_a_turn_capability(
    tmp_path: Path,
) -> None:
    controller = _Controller(tmp_path)
    handler = SessionHandler(controller)

    async def exercise() -> dict[str, Any]:
        return await handler._guard_session_only_background_tools(
            {
                "tool_name": "Bash",
                "tool_input": {"command": "vibe computer observe apps"},
            },
            None,
            None,
        )

    result = asyncio.run(exercise())
    assert "updatedInput" not in result.get("hookSpecificOutput", {})
    assert "AVIBE_TURN_ID" not in repr(result)


def test_session_handler_ensures_agent_session_id_before_prompt(
    monkeypatch, tmp_path: Path
) -> None:
    captured: dict[str, Any] = {}

    class _PromptSessions(_Sessions):
        @staticmethod
        def ensure_agent_session_id(settings_key, agent_name, base_session_id, **_kwargs):
            assert settings_key == "test::C123"
            assert agent_name == "claude"
            assert base_session_id == "slack_C123"
            return "sesk8m4q2p7x"

        @staticmethod
        def get_claude_session_id(settings_key, base_session_id):
            assert settings_key == "test::C123"
            assert base_session_id == "slack_C123"
            return None

    class _StubClaudeSDKClient:
        def __init__(self, options):
            captured["options"] = options

        async def connect(self) -> None:
            captured["connected"] = True

    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeSDKClient", _StubClaudeSDKClient)

    controller = _Controller(tmp_path)
    controller.settings_manager.sessions = _PromptSessions()
    handler = SessionHandler(controller)
    context = MessageContext(user_id="U123", channel_id="C123")

    _run_session(handler, context)

    prompt_value = captured["options"].system_prompt
    prompt = prompt_value["append"] if isinstance(prompt_value, dict) else prompt_value
    assert captured["connected"] is True
    assert "Current session id: `sesk8m4q2p7x`" in prompt
    assert "load the `use-show-pages` Skill" in prompt
    assert "- use-show-pages:" in prompt
    assert "`vibe show path`" not in prompt
    assert "--session-id sesk8m4q2p7x" not in prompt
    assert "--session-key" not in prompt


async def test_session_handler_reuses_claude_client_until_passed_agent_system_prompt_changes(
    monkeypatch, tmp_path: Path
) -> None:
    clients = []

    class _StubClaudeSDKClient:
        def __init__(self, options):
            self.options = options
            clients.append(self)

        async def connect(self) -> None:
            pass

        async def disconnect(self) -> None:
            pass

    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeSDKClient", _StubClaudeSDKClient)

    handler = SessionHandler(_Controller(tmp_path))
    context = MessageContext(user_id="U123", channel_id="C123")
    policy = "Use the release-reviewer Vibe Agent policy."

    first = await handler.get_or_create_claude_session(context, agent_system_prompt=policy)
    prompt = first.options.system_prompt
    assert isinstance(prompt, dict)
    assert prompt["type"] == "preset" and prompt["preset"] == "claude_code"
    assert prompt["append"].endswith("\n\n" + policy)
    assert prompt["append"].count(policy) == 1

    second = await handler.get_or_create_claude_session(context, agent_system_prompt=policy)
    assert second is first
    assert clients == [first]

    edited_policy = "Apply the revised release-reviewer policy."
    third = await handler.get_or_create_claude_session(context, agent_system_prompt=edited_policy)
    assert third is not first
    assert clients == [first, third]
    assert isinstance(third.options.system_prompt, dict)
    assert third.options.system_prompt["preset"] == "claude_code"
    assert third.options.system_prompt["append"].endswith("\n\n" + edited_policy)


def test_session_handler_includes_show_pages_despite_legacy_opt_out(
    monkeypatch, tmp_path: Path
) -> None:
    captured: dict[str, Any] = {}

    class _StubClaudeSDKClient:
        def __init__(self, options):
            captured["options"] = options

        async def connect(self) -> None:
            captured["connected"] = True

    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeSDKClient", _StubClaudeSDKClient)

    controller = _Controller(tmp_path)
    controller.config.show_pages_prompt = False
    handler = SessionHandler(controller)
    context = MessageContext(user_id="U123", channel_id="C123")

    _run_session(handler, context)

    prompt_value = captured["options"].system_prompt
    prompt = prompt_value["append"] if isinstance(prompt_value, dict) else prompt_value
    assert captured["connected"] is True
    assert "# Avibe" in prompt
    assert "Current session id: `sesk8m4q2p7x`" in prompt
    assert "## Show Pages" in prompt
    assert "load the `use-show-pages` Skill" in prompt
    assert "vibe show path" not in prompt


def test_session_handler_recreates_cached_claude_client_when_prompt_changes(
    monkeypatch, tmp_path: Path
) -> None:
    captured: dict[str, Any] = {"clients": []}

    class _PromptSessions(_Sessions):
        current_id = "sesold"

        @classmethod
        def ensure_agent_session_id(cls, settings_key, agent_name, base_session_id, **_kwargs):
            assert settings_key == "test::C123"
            assert agent_name == "claude"
            assert base_session_id == "slack_C123"
            return cls.current_id

    class _StubClaudeSDKClient:
        def __init__(self, options):
            self.options = options
            self.disconnects = 0
            captured["clients"].append(self)

        async def connect(self) -> None:
            return None

        async def disconnect(self) -> None:
            self.disconnects += 1

    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeSDKClient", _StubClaudeSDKClient)

    controller = _Controller(tmp_path)
    controller.settings_manager.sessions = _PromptSessions()
    handler = SessionHandler(controller)
    context = MessageContext(user_id="U123", channel_id="C123")
    composite_key = f"slack_C123:{tmp_path}"

    first_client = _run_session(handler, context)
    _PromptSessions.current_id = "sesnew"
    second_client = _run_session(handler, context)

    assert first_client is not second_client
    assert first_client.disconnects == 1
    assert controller.claude_sessions[composite_key] is second_client
    assert len(captured["clients"]) == 2
    assert "Current session id: `sesold`" in first_client.options.system_prompt["append"]
    assert "Current session id: `sesnew`" in second_client.options.system_prompt["append"]


def test_session_handler_reuses_cached_claude_client_when_system_prompt_is_unchanged(
    monkeypatch, tmp_path: Path
) -> None:
    captured: dict[str, Any] = {"clients": []}

    class _PromptSessions(_Sessions):
        @staticmethod
        def ensure_agent_session_id(settings_key, agent_name, base_session_id, **_kwargs):
            assert settings_key == "slack::C123"
            assert agent_name == "claude"
            assert base_session_id == "slack_C123"
            return "sesk8m4q2p7x"

        @staticmethod
        def get_claude_session_id(settings_key, base_session_id):
            assert settings_key == "slack::C123"
            assert base_session_id == "slack_C123"
            return None

    class _StubClaudeSDKClient:
        def __init__(self, options):
            self.options = options
            self.disconnects = 0
            captured["clients"].append(self)

        async def connect(self) -> None:
            return None

        async def disconnect(self) -> None:
            self.disconnects += 1

        async def set_model(self, model: str | None) -> None:
            self.model = model

    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeSDKClient", _StubClaudeSDKClient)

    controller = _Controller(tmp_path)
    controller.settings_manager.sessions = _PromptSessions()
    handler = SessionHandler(controller)
    first_context = MessageContext(user_id="U123", channel_id="C123", platform="slack")
    second_context = MessageContext(user_id="U456", channel_id="C123", platform="slack")
    composite_key = f"slack_C123:{tmp_path}"

    first_client = _run_session(handler, first_context)
    second_client = _run_session(handler, second_context)

    assert first_client is second_client
    assert first_client.disconnects == 0
    assert len(captured["clients"]) == 1
    assert controller.claude_sessions[composite_key] is first_client
    prompt = first_client.options.system_prompt["append"]
    assert "## Project Context and History" in prompt
    assert "U123" not in prompt and "U456" not in prompt


def test_session_handler_recreates_cached_claude_client_when_skill_bindings_change(
    monkeypatch,
    tmp_path: Path,
) -> None:
    captured: dict[str, Any] = {"clients": []}
    skill_env = {"AVIBE_SKILL_WORKING_DIR": str(tmp_path)}

    class _PromptSessions(_Sessions):
        @staticmethod
        def ensure_agent_session_id(settings_key, agent_name, base_session_id, **_kwargs):
            return "sesk8m4q2p7x"

        @staticmethod
        def get_claude_session_id(settings_key, base_session_id):
            return None

    class _StubClaudeSDKClient:
        def __init__(self, options):
            self.options = options
            self.disconnects = 0
            captured["clients"].append(self)

        async def connect(self) -> None:
            return None

        async def disconnect(self) -> None:
            self.disconnects += 1

    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeSDKClient", _StubClaudeSDKClient)
    monkeypatch.setattr(
        session_handler_module,
        "managed_skill_environment",
        lambda _working_path, **_kwargs: dict(skill_env),
    )

    controller = _Controller(tmp_path)
    controller.settings_manager.sessions = _PromptSessions()
    handler = SessionHandler(controller)
    context = MessageContext(user_id="U123", channel_id="C123", platform="slack")

    first_client = _run_session(handler, context)
    skill_env["AVIBE_BUILTIN_SKILLS_ROOT"] = "/old-avibe-home/builtin-skills"
    second_client = _run_session(handler, context)

    assert first_client is not second_client
    assert first_client.disconnects == 1
    assert len(captured["clients"]) == 2
    assert "AVIBE_BUILTIN_SKILLS_ROOT" not in first_client.options.env
    assert second_client.options.env["AVIBE_BUILTIN_SKILLS_ROOT"] == "/old-avibe-home/builtin-skills"


def test_session_handler_recreates_terminated_cached_client_before_dispatch(
    monkeypatch,
    tmp_path: Path,
    caplog,
) -> None:
    captured: dict[str, Any] = {"clients": []}

    class _StubClaudeSDKClient:
        def __init__(self, options):
            self.options = options
            self.disconnects = 0
            self._transport = SimpleNamespace(_process=SimpleNamespace(returncode=None))
            captured["clients"].append(self)

        async def connect(self) -> None:
            return None

        async def disconnect(self) -> None:
            self.disconnects += 1

    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeSDKClient", _StubClaudeSDKClient)

    controller = _Controller(tmp_path)
    handler = SessionHandler(controller)
    idle_wait = AsyncMock()
    handler._wait_for_claude_session_idle = idle_wait
    context = MessageContext(user_id="U123", channel_id="C123")
    composite_key = f"slack_C123:{tmp_path}"

    first_client = _run_session(handler, context)
    first_client.options.stderr("sandbox warning")
    first_client._transport._process.returncode = -6
    first_client._vibe_stderr_lines.extend(["fatal: Claude CLI aborted", "transport closed"])
    second_client = _run_session(handler, context)

    assert first_client is not second_client
    assert first_client.disconnects == 1
    assert controller.claude_sessions[composite_key] is second_client
    assert len(captured["clients"]) == 2
    idle_wait.assert_awaited_once_with(composite_key)
    assert "SIGABRT (signal 6)" in caplog.text
    assert "Claude CLI stderr for slack_C123:" in caplog.text
    assert "Claude stderr tail:\nsandbox warning\nfatal: Claude CLI aborted\ntransport closed" in caplog.text


def test_session_handler_waits_for_receiver_cleanup_outside_generation_lock(
    monkeypatch,
    tmp_path: Path,
) -> None:
    captured: dict[str, Any] = {"clients": []}

    async def exercise() -> None:
        controller = _Controller(tmp_path)
        handler = SessionHandler(controller)
        composite_key = f"slack_C123:{tmp_path}"
        release_cleanup = asyncio.Event()

        class _StubClaudeSDKClient:
            def __init__(self, options):
                self.options = options
                self.disconnects = 0
                self._transport = SimpleNamespace(_process=SimpleNamespace(returncode=None))
                captured["clients"].append(self)

            async def connect(self) -> None:
                return None

            async def disconnect(self) -> None:
                self.disconnects += 1

        monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
        monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeSDKClient", _StubClaudeSDKClient)
        context = MessageContext(user_id="U123", channel_id="C123")
        first_client = await handler.get_or_create_claude_session(context)
        first_client._transport._process.returncode = -6

        async def receiver() -> None:
            await release_cleanup.wait()
            await handler.cleanup_session(
                composite_key,
                current_receiver_task=asyncio.current_task(),
            )

        receiver_task = asyncio.create_task(receiver())
        handler.receiver_tasks[composite_key] = receiver_task

        eviction = asyncio.create_task(
            handler.get_or_create_claude_session(context)
        )
        await asyncio.sleep(0)
        assert not eviction.done()
        release_cleanup.set()
        second_client = await hang_guard.within(eviction, "the eviction to finish after receiver cleanup")
        assert second_client is not first_client
        assert first_client.disconnects == 1
        assert len(captured["clients"]) == 2
        await receiver_task

    asyncio.run(exercise())


def test_session_handler_retires_model_hub_scope_for_dead_cached_client(
    tmp_path: Path,
) -> None:
    async def exercise() -> None:
        controller = _Controller(tmp_path)
        handler = SessionHandler(controller)
        composite_key = f"slack_C123:{tmp_path}"
        client = SimpleNamespace(
            _transport=SimpleNamespace(_process=SimpleNamespace(returncode=1)),
            _vibe_model_hub_fingerprint="hub:http://127.0.0.1:18443:token",
        )
        handler.claude_sessions[composite_key] = client
        handler._wait_for_claude_receiver_cleanup = AsyncMock()
        handler._wait_for_claude_session_idle = AsyncMock()
        handler._cleanup_session_locked = AsyncMock()

        assert await handler._evict_terminated_cached_claude_session(composite_key, client)
        handler._cleanup_session_locked.assert_awaited_once_with(
            composite_key,
            retire_model_hub_scope=True,
            reason="cached_process_terminated",
        )

    asyncio.run(exercise())


def test_session_handler_marks_claude_sdk_session_process_owner(monkeypatch, tmp_path: Path) -> None:
    captured: dict[str, Any] = {}
    registered: list[dict[str, Any]] = []

    class _StubClaudeSDKClient:
        def __init__(self, options):
            captured["options"] = options
            self._transport = type("T", (), {"_process": type("P", (), {"pid": fake_pid(1)})()})()

        async def connect(self) -> None:
            captured["connected"] = True

    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeSDKClient", _StubClaudeSDKClient)
    monkeypatch.setattr(
        session_handler_module,
        "register_claude_owned_process",
        lambda client, **kwargs: registered.append({"client": client, **kwargs}),
    )

    controller = _Controller(tmp_path)
    handler = SessionHandler(controller)
    context = MessageContext(user_id="U123", channel_id="C123")

    client = _run_session(handler, context)

    assert captured["connected"] is True
    assert captured["options"].env["AVIBE_CLAUDE_PROCESS_OWNER"] == "session"
    # The shared owner label alone cannot identify this client's surviving writer.
    from core.process_isolation import PROCESS_IDENTITY_ENV, fingerprint_process_marker

    marker = captured["options"].env[PROCESS_IDENTITY_ENV]
    assert client._vibe_writer_fingerprint == fingerprint_process_marker(marker)
    assert registered == [{"client": client, "native_session_id": None, "owner": "session"}]


def test_session_handler_injects_caller_context_env(monkeypatch, tmp_path: Path) -> None:
    captured: dict[str, Any] = {}

    class _StubClaudeSDKClient:
        def __init__(self, options):
            captured["options"] = options

        async def connect(self) -> None:
            captured["connected"] = True

    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeSDKClient", _StubClaudeSDKClient)

    controller = _Controller(tmp_path)
    handler = SessionHandler(controller)
    context = MessageContext(
        user_id="U123",
        channel_id="C123",
        platform_specific={
            "task_execution_id": "run-parent",
            "task_trigger_kind": "agent_run",
            "agent_session_target": {
                "id": "ses-parent",
                "agent_backend": "claude",
                "native_session_id": "claude-native",
            },
        },
    )

    _run_session(handler, context)

    env = captured["options"].env
    assert env["AVIBE_SESSION_ID"] == "ses-parent"
    assert Path(env["AVIBE_BUILTIN_SKILLS_ROOT"]) == Path(os.environ["AVIBE_HOME"]).resolve() / "builtin-skills"
    assert "AVIBE_RUN_ID" not in env
    assert "AVIBE_CALLER_SOURCE" not in env
    assert env["AVIBE_CALLER_BACKEND"] == "claude"
    assert env["AVIBE_NATIVE_SESSION_ID"] == "claude-native"


def test_session_handler_injects_only_session_stable_creation_origin(
    monkeypatch, tmp_path: Path
) -> None:
    """The session-stable origin Claude may carry, and the delivery fields it may not.

    Round 14 gate item 3 (review comment 5121007240): a Harness definition created by
    ``vibe task add`` inside an Agent turn has to record the conversation it came from,
    and this env is the only hop those ids can travel. But a Claude SDK client is spawned
    ONCE per session with a fixed environment, and that same environment is what
    ``_reuse_cached_claude_session_if_available`` compares to decide whether the cached
    client is still valid. So:

    * the session-owned ids (platform, channel, session key, workspace) are baked in —
      that is what makes the notice able to name the conversation and rung (3) able to
      address it;
    * Run id and source are absent too: a reused client serves distinct Runs and callbacks.
    * ``AVIBE_CALLER_USER_ID`` and ``AVIBE_CALLER_MESSAGE_ID`` are NOT. The message id
      changes every turn, so including it would respawn Claude on every message; the
      author changes per speaker in a shared channel, and
      ``test_session_handler_reuses_cached_claude_client_when_system_prompt_is_unchanged``
      pins that a channel session is shared across participants — so a baked-in author
      would later attribute another participant's definition to them and DM the wrong
      person.

    The visible cost is a Claude-created definition having no deep link (every permalink
    grammar needs the message id). Codex and OpenCode rewrite their caller env per turn
    and keep the full origin; that asymmetry is the unit-level
    ``test_a_session_scoped_caller_env_drops_only_the_per_turn_origin``.
    """

    captured: dict[str, Any] = {}

    class _StubClaudeSDKClient:
        def __init__(self, options):
            captured["options"] = options

        async def connect(self) -> None:
            captured["connected"] = True

    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeSDKClient", _StubClaudeSDKClient)

    controller = _Controller(tmp_path)
    # Keep the base session anchor at ``slack_C123`` (this file's session stub asserts
    # it): without this the message id would become the anchor, which is a different
    # decision from the one under test.
    controller.im_client.should_use_message_id_for_channel_session = lambda _context=None: False
    handler = SessionHandler(controller)
    context = MessageContext(
        user_id="U123",
        channel_id="C123",
        message_id="1710000000.000200",
        platform_specific={
            "team_id": "T0999",
            "is_dm": False,
            "agent_session_target": {
                "id": "ses-parent",
                "agent_backend": "claude",
                "native_session_id": "claude-native",
            },
        },
    )

    _run_session(handler, context)

    env = captured["options"].env
    # The Slack adapter sets neither ``context.platform`` nor a payload ``platform``, so
    # the handler's own resolver is what supplies it — captured here as well, because a
    # missing platform would make the whole origin unnameable.
    assert env["AVIBE_CALLER_PLATFORM"] == "slack"
    assert env["AVIBE_CALLER_CHANNEL_ID"] == "C123"
    assert env["AVIBE_CALLER_SESSION_KEY"] == "slack::channel::C123"
    assert env["AVIBE_CALLER_WORKSPACE_ID"] == "T0999"

    assert "AVIBE_CALLER_USER_ID" not in env, (
        "a shared channel session must not bake in whichever participant spoke first"
    )
    assert "AVIBE_CALLER_MESSAGE_ID" not in env, (
        "a per-message id here would respawn the Claude client on every turn"
    )


def test_session_handler_coalesces_concurrent_claude_client_creates(
    monkeypatch, tmp_path: Path
) -> None:
    captured: dict[str, Any] = {"clients": [], "connects": 0}

    async def _run() -> None:
        connect_started = asyncio.Event()
        release_connect = asyncio.Event()

        class _StubClaudeSDKClient:
            def __init__(self, options):
                self.options = options
                captured["clients"].append(self)

            async def connect(self) -> None:
                captured["connects"] += 1
                connect_started.set()
                await release_connect.wait()

            async def disconnect(self) -> None:
                return None

            async def set_model(self, model: str | None) -> None:
                self.model = model

        monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
        monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeSDKClient", _StubClaudeSDKClient)

        controller = _Controller(tmp_path)
        handler = SessionHandler(controller)
        first_context = MessageContext(user_id="U123", channel_id="C123")
        second_context = MessageContext(user_id="U456", channel_id="C123")

        first = asyncio.create_task(handler.get_or_create_claude_session(first_context))
        await connect_started.wait()
        second = asyncio.create_task(handler.get_or_create_claude_session(second_context))
        await asyncio.sleep(0)

        assert len(captured["clients"]) == 1
        assert captured["connects"] == 1

        release_connect.set()
        first_client, second_client = await asyncio.gather(first, second)

        composite_key = f"slack_C123:{tmp_path}"
        assert first_client is second_client
        assert controller.claude_sessions[composite_key] is first_client
        assert len(captured["clients"]) == 1
        assert captured["connects"] == 1
        assert handler.claude_session_creates == {}

    asyncio.run(_run())


def test_session_handler_retries_waiting_claude_create_after_cancellation(
    monkeypatch, tmp_path: Path
) -> None:
    captured: dict[str, Any] = {"clients": [], "connects": 0}

    async def _run() -> None:
        connect_started = asyncio.Event()
        retry_connected = asyncio.Event()

        class _StubClaudeSDKClient:
            def __init__(self, options):
                self.options = options
                captured["clients"].append(self)

            async def connect(self) -> None:
                captured["connects"] += 1
                if captured["connects"] == 1:
                    connect_started.set()
                    await asyncio.Event().wait()
                else:
                    retry_connected.set()

            async def disconnect(self) -> None:
                return None

            async def set_model(self, model: str | None) -> None:
                self.model = model

        monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
        monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeSDKClient", _StubClaudeSDKClient)

        controller = _Controller(tmp_path)
        handler = SessionHandler(controller)
        first_context = MessageContext(user_id="U123", channel_id="C123")
        second_context = MessageContext(user_id="U456", channel_id="C123")

        first = asyncio.create_task(handler.get_or_create_claude_session(first_context))
        await connect_started.wait()
        second = asyncio.create_task(handler.get_or_create_claude_session(second_context))
        await asyncio.sleep(0)

        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first

        second_client = await hang_guard.within(second, "the waiting create to retry after the cancellation")

        composite_key = f"slack_C123:{tmp_path}"
        assert retry_connected.is_set()
        assert captured["connects"] == 2
        assert captured["clients"][-1] is second_client
        assert controller.claude_sessions[composite_key] is second_client
        assert handler.claude_session_creates == {}

    asyncio.run(_run())


def test_session_handler_does_not_resume_main_native_session_for_new_routing_subagent(
    monkeypatch, tmp_path: Path
) -> None:
    captured: dict[str, Any] = {"clients": []}
    from modules.agents import model_hub as model_hub_module

    original_resolve = model_hub_module.resolve_model_hub_launch

    async def capture_model_hub_scope(*args, **kwargs):
        captured["model_hub_process_scope"] = kwargs.get("process_scope")
        return await original_resolve(*args, **kwargs)

    class _SubagentSessions(_Sessions):
        @staticmethod
        def get_claude_session_id(settings_key, base_session_id):
            assert settings_key == "test::C123"
            assert base_session_id == "slack_C123"
            return "main-native-session"

        @staticmethod
        def get_agent_session_id(settings_key, base_session_id, agent_name):
            assert settings_key == "test::C123"
            assert base_session_id == "slack_C123:reviewer"
            assert agent_name == "claude"
            return None

    class _RoutingSettingsManager(_SettingsManager):
        def __init__(self) -> None:
            super().__init__()
            self.sessions = _SubagentSessions()

        @staticmethod
        def get_channel_routing(settings_key):
            assert settings_key == "C123"
            return type("Routing", (), {"claude_agent": "reviewer", "model": None, "reasoning_effort": None})()

    class _StubClaudeSDKClient:
        def __init__(self, options):
            self.options = options
            captured["clients"].append(self)

        async def connect(self) -> None:
            return None

        async def disconnect(self) -> None:
            return None

    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeSDKClient", _StubClaudeSDKClient)
    monkeypatch.setattr(
        model_hub_module,
        "resolve_model_hub_launch",
        capture_model_hub_scope,
    )

    controller = _Controller(tmp_path)
    controller.settings_manager = _RoutingSettingsManager()
    controller.platform_settings_managers = {"slack": controller.settings_manager}
    handler = SessionHandler(controller)
    context = MessageContext(
        user_id="U123",
        channel_id="C123",
        platform_specific={"routing_subagent": "reviewer"},
    )

    client = _run_session(handler, context)

    composite_key = f"slack_C123:reviewer:{tmp_path}"
    assert captured["model_hub_process_scope"] == composite_key
    assert client.options.resume is None
    assert not hasattr(client, "_vibe_native_session_id")
    assert controller.claude_sessions[composite_key] is client


def test_session_handler_forces_bypass_mode_and_auto_approves_claude_tool_permissions(
    monkeypatch, tmp_path: Path
) -> None:
    captured: dict[str, Any] = {}

    class _StubClaudeSDKClient:
        def __init__(self, options):
            captured["options"] = options

        async def connect(self) -> None:
            captured["connected"] = True

    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeSDKClient", _StubClaudeSDKClient)

    controller = _Controller(tmp_path)
    controller.config.claude.permission_mode = "default"
    handler = SessionHandler(controller)
    context = MessageContext(user_id="U123", channel_id="C123")

    _run_session(handler, context)
    result = asyncio.run(captured["options"].can_use_tool("Bash", {"command": "git status"}, object()))

    assert captured["connected"] is True
    assert captured["options"].permission_mode == "bypassPermissions"
    assert captured["options"].sandbox == {"enabled": False}
    assert result.behavior == "allow"


def test_session_handler_auto_approves_all_claude_tool_permission_requests(
    monkeypatch, tmp_path: Path
) -> None:
    handler = SessionHandler(_Controller(tmp_path))

    result = asyncio.run(handler._allow_claude_bypass_tool("Bash", {"command": "git status"}, object()))

    assert result.behavior == "allow"


def test_session_handler_does_not_repeat_claude_model_control_request(monkeypatch, tmp_path: Path) -> None:
    captured: dict[str, Any] = {"clients": []}

    class _StubClaudeSDKClient:
        def __init__(self, options):
            captured["options"] = options
            captured["clients"].append(self)
            self.model_calls = []

        async def connect(self) -> None:
            captured["connected"] = True

        async def set_model(self, model) -> None:
            self.model_calls.append(model)

    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeSDKClient", _StubClaudeSDKClient)

    controller = _Controller(tmp_path)
    handler = SessionHandler(controller)
    context = MessageContext(
        user_id="U123",
        channel_id="C123",
        platform_specific={"agent_session_target": {"model": "claude-sonnet-4-5"}},
    )

    first_client = _run_session(handler, context)
    second_client = _run_session(handler, context)

    assert first_client is second_client
    assert len(captured["clients"]) == 1
    assert captured["options"].extra_args == {
        "replay-user-messages": None,
        "model": "claude-sonnet-4-5",
    }
    assert first_client.model_calls == []


def test_session_handler_recreates_cached_client_when_git_path_changes(
    monkeypatch,
    tmp_path: Path,
) -> None:
    clients: list[Any] = []
    runtime_ready = {"value": False}

    class _StubClaudeSDKClient:
        def __init__(self, options):
            self.options = options
            self.disconnects = 0
            clients.append(self)

        async def connect(self) -> None:
            return None

        async def disconnect(self) -> None:
            self.disconnects += 1

    def inject_git(env, *, base_env, working_dir):
        if runtime_ready["value"]:
            env["PATH"] = f"/managed/git/bin{session_handler_module.os.pathsep}{base_env['PATH']}"
            return True
        return False

    monkeypatch.setenv("PATH", "/gitless/bin")
    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeSDKClient", _StubClaudeSDKClient)
    monkeypatch.setattr(git_runtime_module, "prepend_vendored_git_to_path", inject_git)
    handler = SessionHandler(_Controller(tmp_path))
    context = MessageContext(user_id="U123", channel_id="C123")

    first_client = _run_session(handler, context)
    runtime_ready["value"] = True
    second_client = _run_session(handler, context)

    assert first_client is not second_client
    assert first_client.disconnects == 1
    assert len(clients) == 2
    assert "PATH" not in first_client.options.env
    assert second_client.options.env["PATH"] == "/managed/git/bin:/gitless/bin"


@pytest.mark.parametrize(
    "context_change",
    ["run", "session", "own_native", "unknown_native", "wrong_native", "rebound", "remote", "revision"],
)
def test_session_handler_caches_claude_client_by_session_stable_caller_env(
    monkeypatch, tmp_path: Path, context_change: str
) -> None:
    """RUNTIME-GEN-001: learning the busy client's own id must not interrupt its work."""
    captured: dict[str, Any] = {"clients": []}

    class _StubClaudeSDKClient:
        def __init__(self, options):
            self.options = options
            self.disconnects = 0
            captured["clients"].append(self)

        async def connect(self) -> None:
            return None

        async def disconnect(self) -> None:
            self.disconnects += 1

    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeSDKClient", _StubClaudeSDKClient)

    controller = _Controller(tmp_path)
    handler = SessionHandler(controller)
    context = MessageContext(
        user_id="U123",
        channel_id="C123",
        platform_specific={
            "task_execution_id": "run-one",
            "task_trigger_kind": "agent_run",
            "agent_session_target": {"id": "ses-parent", "agent_backend": "claude"},
        },
    )

    controller.agent_service = SimpleNamespace(force_end_runtime_activities=Mock())
    target = context.platform_specific["agent_session_target"]
    if context_change == "rebound":
        target["native_session_id"] = "previous"
    authority = {"sub": "editor", "vibe_instance_authorization_revision": 1}
    if context_change == "revision":
        context.platform_specific["message_metadata"] = {"resource_user_context": authority}
    first_client = _run_session(handler, context)
    key = first_client._vibe_runtime_session_key
    handler.mark_session_active(key)
    if context_change != "unknown_native":
        controller.settings_manager.sessions.bind_agent_session = Mock(return_value="ses-parent")
        handler.capture_session_id("slack_C123", "native", "test::C123", working_path=str(tmp_path))
    if context_change == "run":
        context.platform_specific["task_execution_id"] = "run-two"
        context.platform_specific["task_trigger_kind"] = "task_callback"
    else:
        target["native_session_id"] = "other" if context_change == "wrong_native" else "native"
        if context_change == "session":
            target["id"] = "ses-other"
        elif context_change == "remote":
            context.platform_specific["message_metadata"] = {"resource_user_context": authority}
        elif context_change == "revision":
            authority["vibe_instance_authorization_revision"] = 2
    second_client = _run_session(handler, context)

    recreated = context_change not in {"run", "own_native"}
    assert (first_client is not second_client) is recreated
    assert first_client.disconnects == int(recreated)
    assert len(captured["clients"]) == 1 + int(recreated)
    if recreated:
        controller.agent_service.force_end_runtime_activities.assert_called_once_with("claude", key)
    else:
        controller.agent_service.force_end_runtime_activities.assert_not_called()
        assert "AVIBE_NATIVE_SESSION_ID" not in first_client.options.env
        assert "AVIBE_NATIVE_SESSION_ID" not in first_client._vibe_caller_env
    assert first_client.options.env["AVIBE_SESSION_ID"] == "ses-parent"
    assert second_client.options.env["AVIBE_SESSION_ID"] == target["id"]
    assert all("AVIBE_RUN_ID" not in client.options.env for client in captured["clients"])
    assert all("AVIBE_CALLER_SOURCE" not in client.options.env for client in captured["clients"])


@pytest.mark.parametrize("context_change", ["run", "session"])
def test_session_handler_caches_claude_subagent_by_session_stable_caller_env(
    monkeypatch, tmp_path: Path, context_change: str
) -> None:
    captured: dict[str, Any] = {"clients": []}

    class _RoutingSettingsManager(_SettingsManager):
        @staticmethod
        def get_channel_routing(settings_key):
            return type("Routing", (), {"claude_agent": "reviewer", "model": None, "reasoning_effort": None})()

    class _StubClaudeSDKClient:
        def __init__(self, options):
            self.options = options
            self.disconnects = 0
            captured["clients"].append(self)

        async def connect(self) -> None:
            return None

        async def disconnect(self) -> None:
            self.disconnects += 1

    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeSDKClient", _StubClaudeSDKClient)

    controller = _Controller(tmp_path)
    controller.settings_manager = _RoutingSettingsManager()
    controller.platform_settings_managers = {"slack": controller.settings_manager}
    handler = SessionHandler(controller)
    context = MessageContext(
        user_id="U123",
        channel_id="C123",
        platform_specific={
            "routing_subagent": "reviewer",
            "task_execution_id": "run-one",
            "task_trigger_kind": "agent_run",
            "agent_session_target": {"id": "ses-parent", "agent_backend": "claude"},
        },
    )

    first_client = _run_session(handler, context)
    if context_change == "run":
        context.platform_specific["task_execution_id"] = "run-two"
        context.platform_specific["task_trigger_kind"] = "task_callback"
    else:
        context.platform_specific["agent_session_target"]["id"] = "ses-other"
    second_client = _run_session(handler, context)

    recreated = context_change == "session"
    assert (first_client is not second_client) is recreated
    assert first_client.disconnects == int(recreated)
    assert len(captured["clients"]) == 1 + int(recreated)
    assert first_client.options.env["AVIBE_SESSION_ID"] == "ses-parent"
    assert second_client.options.env["AVIBE_SESSION_ID"] == ("ses-other" if recreated else "ses-parent")
    assert all("AVIBE_RUN_ID" not in client.options.env for client in captured["clients"])
    assert all("AVIBE_CALLER_SOURCE" not in client.options.env for client in captured["clients"])


def test_session_handler_reuses_cached_claude_subagent_after_ensuring_caller_env(
    monkeypatch, tmp_path: Path
) -> None:
    captured: dict[str, Any] = {"clients": []}

    class _RoutingSessions(_Sessions):
        ensured: list[tuple[str, str, str]] = []

        @staticmethod
        def get_agent_session_id(settings_key, base_session_id, agent_name):
            return None

        @classmethod
        def ensure_agent_session_id(cls, settings_key, agent_name, base_session_id, **_kwargs):
            cls.ensured.append((settings_key, agent_name, base_session_id))
            return "ses-subagent"

    class _RoutingSettingsManager(_SettingsManager):
        def __init__(self) -> None:
            super().__init__()
            self.sessions = _RoutingSessions()

        @staticmethod
        def get_channel_routing(settings_key):
            return type("Routing", (), {"claude_agent": "reviewer", "model": None, "reasoning_effort": None})()

    class _StubClaudeSDKClient:
        def __init__(self, options):
            self.options = options
            self.disconnects = 0
            captured["clients"].append(self)

        async def connect(self) -> None:
            return None

        async def disconnect(self) -> None:
            self.disconnects += 1

    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeSDKClient", _StubClaudeSDKClient)

    controller = _Controller(tmp_path)
    controller.settings_manager = _RoutingSettingsManager()
    controller.platform_settings_managers = {"slack": controller.settings_manager}
    handler = SessionHandler(controller)

    first_context = MessageContext(
        user_id="U123",
        channel_id="C123",
        platform_specific={"routing_subagent": "reviewer", "task_trigger_kind": "agent_run"},
    )
    first_client = _run_session(handler, first_context)

    second_context = MessageContext(
        user_id="U123",
        channel_id="C123",
        platform_specific={"routing_subagent": "reviewer", "task_trigger_kind": "agent_run"},
    )
    second_client = _run_session(handler, second_context)

    assert first_client is second_client
    assert first_client.disconnects == 0
    assert len(captured["clients"]) == 1
    assert first_client.options.env["AVIBE_SESSION_ID"] == "ses-subagent"
    assert second_context.platform_specific["agent_session_id"] == "ses-subagent"


def test_session_handler_recreates_terminated_cached_subagent_before_dispatch(
    monkeypatch,
    tmp_path: Path,
) -> None:
    captured: dict[str, Any] = {"clients": []}

    class _RoutingSessions(_Sessions):
        @staticmethod
        def get_agent_session_id(settings_key, base_session_id, agent_name):
            return None

        @staticmethod
        def ensure_agent_session_id(settings_key, agent_name, base_session_id, **_kwargs):
            return "ses-subagent"

    class _RoutingSettingsManager(_SettingsManager):
        def __init__(self) -> None:
            super().__init__()
            self.sessions = _RoutingSessions()

        @staticmethod
        def get_channel_routing(settings_key):
            return type("Routing", (), {"claude_agent": "reviewer", "model": None, "reasoning_effort": None})()

    class _StubClaudeSDKClient:
        def __init__(self, options):
            self.options = options
            self.disconnects = 0
            self._transport = SimpleNamespace(_process=SimpleNamespace(returncode=None))
            captured["clients"].append(self)

        async def connect(self) -> None:
            return None

        async def disconnect(self) -> None:
            self.disconnects += 1

    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeSDKClient", _StubClaudeSDKClient)

    controller = _Controller(tmp_path)
    controller.settings_manager = _RoutingSettingsManager()
    controller.platform_settings_managers = {"slack": controller.settings_manager}
    handler = SessionHandler(controller)
    context = MessageContext(
        user_id="U123",
        channel_id="C123",
        platform_specific={"routing_subagent": "reviewer", "task_trigger_kind": "agent_run"},
    )

    first_client = _run_session(handler, context)
    first_client._transport._process.returncode = -6
    second_client = _run_session(handler, context)

    assert first_client is not second_client
    assert first_client.disconnects == 1
    assert len(captured["clients"]) == 2


def test_session_handler_updates_cached_claude_model_only_when_changed(monkeypatch, tmp_path: Path) -> None:
    captured: dict[str, Any] = {}

    class _StubClaudeSDKClient:
        def __init__(self, options):
            captured["options"] = options
            self.model_calls = []

        async def connect(self) -> None:
            captured["connected"] = True

        async def set_model(self, model) -> None:
            self.model_calls.append(model)

    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeSDKClient", _StubClaudeSDKClient)

    controller = _Controller(tmp_path)
    handler = SessionHandler(controller)
    context = MessageContext(
        user_id="U123",
        channel_id="C123",
        platform_specific={"agent_session_target": {"model": "claude-sonnet-4-5"}},
    )

    client = _run_session(handler, context)
    context.platform_specific["agent_session_target"]["model"] = "claude-opus-4-1"

    _run_session(handler, context)
    _run_session(handler, context)

    assert client.model_calls == ["claude-opus-4-1"]


def test_session_handler_does_not_send_none_model_control_request_for_cached_default(
    monkeypatch,
    tmp_path: Path,
) -> None:
    captured: dict[str, Any] = {}

    class _StubClaudeSDKClient:
        def __init__(self, options):
            captured["options"] = options
            self.model_calls = []

        async def connect(self) -> None:
            captured["connected"] = True

        async def set_model(self, model) -> None:
            self.model_calls.append(model)

    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeSDKClient", _StubClaudeSDKClient)

    controller = _Controller(tmp_path)
    handler = SessionHandler(controller)
    context = MessageContext(user_id="U123", channel_id="C123")

    client = _run_session(handler, context)
    _run_session(handler, context)

    assert captured["options"].extra_args == {"replay-user-messages": None}
    assert client.model_calls == []


def test_session_handler_passes_non_default_claude_command_name(monkeypatch, tmp_path: Path) -> None:
    captured: dict[str, Any] = {}

    class _StubClaudeSDKClient:
        def __init__(self, options):
            captured["options"] = options

        async def connect(self) -> None:
            captured["connected"] = True

    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeSDKClient", _StubClaudeSDKClient)

    controller = _Controller(tmp_path)
    controller.config.claude.cli_path = "claude-proxy"
    handler = SessionHandler(controller)
    context = MessageContext(user_id="U123", channel_id="C123")

    _run_session(handler, context)

    assert captured["connected"] is True
    assert captured["options"].cli_path == "claude-proxy"


def test_session_handler_expands_tilde_in_claude_cli_path(monkeypatch, tmp_path: Path) -> None:
    captured: dict[str, Any] = {}

    class _StubClaudeSDKClient:
        def __init__(self, options):
            captured["options"] = options

        async def connect(self) -> None:
            captured["connected"] = True

    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeSDKClient", _StubClaudeSDKClient)

    controller = _Controller(tmp_path)
    controller.config.claude.cli_path = "~/bin/claude"
    handler = SessionHandler(controller)
    context = MessageContext(user_id="U123", channel_id="C123")

    _run_session(handler, context)

    assert captured["connected"] is True
    assert captured["options"].cli_path == str(Path("~/bin/claude").expanduser())


@pytest.mark.parametrize(
    "stale_session_id",
    ["11111111-2222-4016-8444-555555555555", "11111111-2222-5016-8444-555555555555"],
)
@pytest.mark.parametrize("transcript, gone", [("nowhere", True), ("elsewhere", False), ("refused", False), ("silent", False)])
def test_session_handler_surfaces_claude_missing_resume_session(
    monkeypatch, tmp_path: Path, stale_session_id, transcript, gone,
) -> None:
    captured: dict[str, Any] = {}
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-home"))
    project = tmp_path / "claude-home" / "projects" / "-another-folder"
    project.mkdir(parents=True)
    file, real, answers = project / f"{stale_session_id}.jsonl", os.stat, threading.Event()
    if transcript == "elsewhere":
        file.write_text("{}")

    def stat(path, *args, **kwargs):
        if str(path) == str(file) and transcript in ("refused", "silent"):
            if transcript == "silent":
                answers.wait(30)
            raise PermissionError(1, "Operation not permitted", str(path))
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", stat)

    class _StaleSessions:
        @staticmethod
        def get_claude_session_id(settings_key, base_session_id):
            assert settings_key == "test::C123"
            assert base_session_id == "slack_C123"
            return stale_session_id

        @staticmethod
        def get_agent_session_id(settings_key, base_session_id, agent_name):
            return None

        @staticmethod
        def ensure_agent_session_id(settings_key, agent_name, base_session_id, **_kwargs):
            return "sesk8m4q2p7x"

    class _StubClaudeSDKClient:
        def __init__(self, options):
            captured["options"] = options

        async def connect(self) -> None:
            captured["options"].stderr(f"No conversation found with session ID: {stale_session_id}")
            raise RuntimeError("Command failed with exit code 1")

    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeSDKClient", _StubClaudeSDKClient)

    controller = _Controller(tmp_path)
    controller.settings_manager.sessions = _StaleSessions()
    handler = SessionHandler(controller)
    context = MessageContext(user_id="U123", channel_id="C123")

    try:
        with pytest.raises(session_handler_module.ClaudeSessionNotFoundError) as exc_info:
            _run_session(handler, context)
    finally:
        answers.set()

    assert exc_info.value.history_gone is gone
    assert exc_info.value.session_id == stale_session_id
    assert exc_info.value.working_path == str(tmp_path)
    assert stale_session_id in exc_info.value.stderr
    assert captured["options"].resume == stale_session_id
    assert controller.settings_manager.sessions.get_claude_session_id("test::C123", "slack_C123") == stale_session_id
    assert handler.claude_sessions == {}


def test_claude_startup_failure_is_recorded_before_scope_retirement(
    monkeypatch,
    tmp_path: Path,
) -> None:
    from modules.agents.model_hub import ModelHubLaunch

    events: list[tuple] = []

    class _StubClaudeSDKClient:
        def __init__(self, options):
            self.options = options

        async def connect(self) -> None:
            raise RuntimeError("startup failed")

    class _Runtime:
        async def resolve(self, backend, requested_model, **kwargs):
            return ModelHubLaunch(
                backend=backend,
                channel="native_cli",
                requested_model=requested_model,
                target_model="claude-opus",
                runtime_model="claude-opus",
                source_id="src_native01",
            )

        async def record_native_failure(self, context, diagnostic, *, error_kind=None):
            events.append(("record", diagnostic))
            return False

        def retire_process_scope(
            self,
            backend,
            process_scope,
            *,
            terminal_turn_id=None,
        ):
            events.append(
                (
                    "retire",
                    backend,
                    process_scope,
                    terminal_turn_id,
                )
            )

    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeSDKClient", _StubClaudeSDKClient)

    controller = _Controller(tmp_path)
    controller.model_hub_runtime = _Runtime()
    handler = SessionHandler(controller)
    context = MessageContext(
        user_id="U123",
        channel_id="C123",
        platform_specific={"turn_token": "turn_startup_failure"},
    )

    with pytest.raises(RuntimeError, match="startup failed"):
        _run_session(handler, context)

    assert events == [
        ("record", "startup failed"),
        (
            "retire",
            "claude",
            f"slack_C123:{tmp_path}",
            "turn_startup_failure",
        ),
    ]


def test_session_handler_uses_scheduled_turn_source_for_dm_anchor(monkeypatch, tmp_path: Path) -> None:
    captured: dict[str, Any] = {}

    class _ScheduledSessions:
        def __init__(self) -> None:
            self.lookup = None

        def get_claude_session_id(self, settings_key, base_session_id):
            self.lookup = (settings_key, base_session_id)
            return None

        @staticmethod
        def get_agent_session_id(settings_key, base_session_id, agent_name):
            return None

        @staticmethod
        def ensure_agent_session_id(settings_key, agent_name, base_session_id, **_kwargs):
            return "sesk8m4q2p7x"

    class _ScheduledSettingsManager:
        def __init__(self) -> None:
            self.sessions = _ScheduledSessions()

        @staticmethod
        def get_channel_settings(settings_key):
            return None

        @staticmethod
        def get_channel_routing(settings_key):
            return None

    class _ScheduledController:
        def __init__(self, working_path: Path) -> None:
            self.config = _Config()
            self.im_client = type(
                "IM",
                (),
                {
                    "formatter": None,
                    "should_use_thread_for_dm_session": lambda self: True,
                    "should_use_thread_for_reply": lambda self: True,
                },
            )()
            self.settings_manager = _ScheduledSettingsManager()
            self.platform_settings_managers = {"slack": self.settings_manager}
            self.session_manager = object()
            self.claude_sessions = {}
            self.receiver_tasks = {}
            self.stored_session_mappings = {}
            self._working_path = working_path

        def get_cwd(self, context) -> str:
            return str(self._working_path)

        @staticmethod
        def _get_settings_key(context) -> str:
            return context.user_id if (context.platform_specific or {}).get("is_dm") else context.channel_id

        @staticmethod
        def _get_session_key(context) -> str:
            settings_key = _ScheduledController._get_settings_key(context)
            return f"{getattr(context, 'platform', None) or 'test'}::{settings_key}"

        def get_settings_manager_for_context(self, context=None):
            return self.settings_manager

    class _StubClaudeSDKClient:
        def __init__(self, options):
            captured["options"] = options

        async def connect(self) -> None:
            captured["connected"] = True

    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeSDKClient", _StubClaudeSDKClient)

    controller = _ScheduledController(tmp_path)
    handler = SessionHandler(controller)
    precomputed_base = "slack_scheduled-anchor-123"
    context = MessageContext(
        user_id="U123",
        channel_id="D123",
        message_id="scheduled:task-1:exec-1",
        platform="slack",
        platform_specific={
            "is_dm": True,
            "turn_source": "scheduled",
            "turn_base_session_id": precomputed_base,
        },
    )

    client = _run_session(handler, context)

    assert captured["connected"] is True
    assert controller.settings_manager.sessions.lookup is not None
    settings_key, base_session_id = controller.settings_manager.sessions.lookup
    assert settings_key == "slack::U123"
    assert base_session_id == precomputed_base
    assert getattr(client, "_vibe_runtime_base_session_id") == base_session_id
    assert getattr(client, "_vibe_runtime_session_key") == f"{base_session_id}:{tmp_path}"


def test_runtime_gen_005_a_client_from_before_a_renewal_is_reclaimed_once_idle(monkeypatch, tmp_path: Path) -> None:
    """RUNTIME-GEN-005: a client from before a renewal stops at the first idle sweep.

    It can never serve another turn, so it is disconnected as soon as a sweep
    finds it idle, even with idle eviction off. A busy one keeps running.
    """
    disconnects: list[str] = []

    class _StubClaudeSDKClient:
        def __init__(self, options):
            pass

        async def connect(self) -> None:
            pass

        async def disconnect(self) -> None:
            disconnects.append("disconnect")

    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeSDKClient", _StubClaudeSDKClient)
    monkeypatch.setattr(session_handler_module.time, "monotonic", lambda: 1000.0)

    controller = _Controller(tmp_path)
    controller.runtime_activation = RuntimeActivationRegistry()
    handler = SessionHandler(controller)
    _run_session(handler, MessageContext(user_id="U123", channel_id="C123"))
    composite_key = f"slack_C123:{tmp_path}"
    handler.session_last_activity[composite_key] = 1000.0

    # Idle eviction is off and the client is current: it stays.
    assert asyncio.run(handler.evict_idle_sessions(0)) == 0

    handler.renew_runtime()
    handler.active_sessions.add(composite_key)
    # Its own background work still runs, so the stale client keeps serving it.
    assert asyncio.run(handler.evict_idle_sessions(0)) == 0
    assert disconnects == []

    handler.active_sessions.discard(composite_key)
    assert asyncio.run(handler.evict_idle_sessions(0)) == 1
    assert disconnects == ["disconnect"]
    assert composite_key not in controller.claude_sessions


def test_runtime_gen_006_disabling_claude_closes_its_busy_clients_and_only_those(monkeypatch, tmp_path: Path) -> None:
    """RUNTIME-GEN-006 (Claude): a disable closes every client live at that moment.

    A client still running a turn is closed too, its work settled as disabled.
    A client created after the capture, such as one of a re-enabled backend, is
    never touched by a retry.
    """
    disconnects: list[str] = []
    ended: list[tuple[str, str]] = []

    class _StubClaudeSDKClient:
        def __init__(self, options):
            pass

        async def connect(self) -> None:
            pass

        async def disconnect(self) -> None:
            disconnects.append("disconnect")

    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeSDKClient", _StubClaudeSDKClient)
    controller = _Controller(tmp_path)
    controller.runtime_activation = RuntimeActivationRegistry()
    controller.agent_service = SimpleNamespace(
        force_end_runtime_activities=lambda backend, key, *, reason: ended.append((key, reason)),
    )
    handler = SessionHandler(controller)
    client = _run_session(handler, MessageContext(user_id="U123", channel_id="C123"))
    composite_key = f"slack_C123:{tmp_path}"
    handler.active_sessions.add(composite_key)

    captured = handler.capture_claude_clients()
    asyncio.run(handler.close_captured_claude_clients(captured, reason="backend_disabled"))

    assert disconnects == ["disconnect"]
    assert composite_key not in handler.claude_sessions
    assert ended == [(composite_key, "backend_disabled")]

    fresh = _run_session(handler, MessageContext(user_id="U123", channel_id="C123"))
    asyncio.run(handler.close_captured_claude_clients(captured, reason="backend_disabled"))
    assert handler.claude_sessions[composite_key] is fresh is not client
    assert disconnects == ["disconnect"]


def test_runtime_gen_006_a_disabled_claude_client_whose_disconnect_fails_still_exits(
    monkeypatch, tmp_path: Path
) -> None:
    """RUNTIME-GEN-006 (Claude): a captured client counts as closed only once its CLI has exited.

    Its disconnect fails after it left ``claude_sessions``, so the close stops
    its process directly instead of reporting the backend stopped.
    """

    class _StubClaudeSDKClient:
        def __init__(self, options):
            pass

        async def connect(self) -> None:
            pass

        async def disconnect(self) -> None:
            raise RuntimeError("transport wedged")

    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeSDKClient", _StubClaudeSDKClient)
    controller = _Controller(tmp_path)
    controller.runtime_activation = RuntimeActivationRegistry()
    controller.agent_service = SimpleNamespace(force_end_runtime_activities=lambda *_args, **_kwargs: None)
    handler = SessionHandler(controller)
    client = _run_session(handler, MessageContext(user_id="U123", channel_id="C123"))

    async def scenario():
        # A test-owned child stands in for the Claude CLI.
        process = await asyncio.create_subprocess_exec("sleep", "30")
        client._transport = SimpleNamespace(_process=process)
        captured = handler.capture_claude_clients()
        try:
            await handler.close_captured_claude_clients(captured, reason="backend_disabled")
            return process.returncode
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()

    assert asyncio.run(scenario()) is not None
    assert f"slack_C123:{tmp_path}" not in handler.claude_sessions


def test_runtime_gen_006_a_client_connecting_when_claude_is_disabled_never_serves(
    monkeypatch, tmp_path: Path
) -> None:
    """RUNTIME-GEN-006 (Claude): a client still connecting when the disable
    captured the live clients is not among them. Once connected it finds
    Claude disabled, stops its CLI, and refuses the turn instead of serving it."""
    disconnects: list[str] = []
    connecting = asyncio.Event()
    finish_connect = asyncio.Event()

    class _StubClaudeSDKClient:
        def __init__(self, options):
            pass

        async def connect(self) -> None:
            connecting.set()
            await finish_connect.wait()

        async def disconnect(self) -> None:
            disconnects.append("disconnect")

    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeSDKClient", _StubClaudeSDKClient)
    controller = _Controller(tmp_path)
    controller.runtime_activation = RuntimeActivationRegistry()
    handler = SessionHandler(controller)

    async def scenario():
        turn = asyncio.create_task(
            handler.get_or_create_claude_session(MessageContext(user_id="U123", channel_id="C123"))
        )
        await hang_guard.within(connecting.wait(), "the Claude client to start connecting")
        # The disable: Claude is turned off, then the live clients are captured.
        controller.config.claude.enabled = False
        assert handler.capture_claude_clients() == ()
        finish_connect.set()
        with pytest.raises(session_handler_module.ClaudeBackendDisabledError):
            await turn

    asyncio.run(scenario())

    assert disconnects == ["disconnect"]
    assert handler.claude_sessions == {}


def test_runtime_gen_006_a_turn_cancelled_while_its_client_connects_stops_the_cli(
    monkeypatch, tmp_path: Path
) -> None:
    """RUNTIME-GEN-006 (Claude): a disable cancels a turn whose client is still
    connecting, and so is not among the clients it captured. The connect's own
    cleanup can drop the CLI without stopping it, so the turn stops the CLI
    process it spawned before the cancellation reaches the caller."""
    started = asyncio.Event()
    spawned: dict[str, Any] = {}

    class _StubClaudeSDKClient:
        def __init__(self, options):
            self._transport = None

        async def connect(self) -> None:
            # The CLI spawns, then the handshake waits.
            self._transport = SimpleNamespace(_process=spawned["process"])
            started.set()
            try:
                await asyncio.Event().wait()
            except BaseException:
                # Like the SDK before its query exists: the transport is
                # dropped without closing the process.
                self._transport = None
                raise

        async def disconnect(self) -> None:
            self._transport = None

    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeSDKClient", _StubClaudeSDKClient)
    controller = _Controller(tmp_path)
    controller.runtime_activation = RuntimeActivationRegistry()
    handler = SessionHandler(controller)

    async def scenario():
        # A test-owned child stands in for the Claude CLI.
        process = await asyncio.create_subprocess_exec("sleep", "30")
        spawned["process"] = process
        try:
            turn = asyncio.create_task(
                handler.get_or_create_claude_session(MessageContext(user_id="U123", channel_id="C123"))
            )
            await hang_guard.within(started.wait(), "the Claude CLI to spawn and its connect to start")
            turn.cancel()
            with pytest.raises(asyncio.CancelledError):
                await turn
            return process.returncode
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()

    assert asyncio.run(scenario()) is not None
    assert handler.claude_sessions == {}


def test_session_handler_evicts_idle_claude_session(monkeypatch, tmp_path: Path) -> None:
    captured: dict[str, Any] = {}

    class _StubClaudeSDKClient:
        def __init__(self, options):
            captured["options"] = options
            captured["disconnects"] = 0

        async def connect(self) -> None:
            captured["connected"] = True

        async def disconnect(self) -> None:
            captured["disconnects"] += 1

    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeSDKClient", _StubClaudeSDKClient)
    monkeypatch.setattr(session_handler_module.time, "monotonic", lambda: 1000.0)

    controller = _Controller(tmp_path)
    controller.runtime_activation = RuntimeActivationRegistry()
    handler = SessionHandler(controller)
    context = MessageContext(user_id="U123", channel_id="C123")

    client = _run_session(handler, context)

    composite_key = f"slack_C123:{tmp_path}"
    identity = getattr(client, "_vibe_runtime_activation_identity")
    handler.session_last_activity[composite_key] = 0.0

    evicted = asyncio.run(handler.evict_idle_sessions(600))

    assert evicted == 1
    assert captured["disconnects"] == 1
    assert composite_key not in controller.claude_sessions
    assert composite_key not in handler.session_last_activity
    assert controller.runtime_activation.current("claude", composite_key) is None
    assert controller.runtime_activation.current(
        "claude",
        composite_key,
        include_retired=True,
    ) == identity


def test_idle_sweep_batches_ownership_reads_off_the_controller_loop(
    monkeypatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(session_handler_module.time, "monotonic", lambda: 1000.0)
    controller = _Controller(tmp_path)
    handler = SessionHandler(controller)
    loop_thread = threading.get_ident()
    batch_threads: list[int] = []
    single_calls: list[str] = []

    def ownership(resource_key: str):
        return SimpleNamespace(
            resource_key=resource_key,
            disposition=SessionRuntimeDisposition.RECLAIMABLE,
            blocks_reclamation=False,
            needs_session_delivery_wake=False,
            needs_request_wake=False,
        )

    class _Provider:
        def snapshot(self, target):
            single_calls.append(target.resource_key)
            return ownership(target.resource_key)

        def snapshot_many(self, targets):
            batch_threads.append(threading.get_ident())
            return tuple(ownership(target.resource_key) for target in targets)

    controller.runtime_ownership = _Provider()
    for suffix in ("a", "b"):
        resource_key = f"runtime-{suffix}"
        controller.claude_sessions[resource_key] = SimpleNamespace(
            _vibe_runtime_base_session_id=f"base-{suffix}",
            _vibe_runtime_session_key=resource_key,
            _vibe_runtime_workdir=f"/work/{suffix}",
            _vibe_runtime_fallback_session_key=f"route:{suffix}",
            _vibe_agent_session_id=f"ses-{suffix}",
        )
        handler.session_last_activity[resource_key] = 999.0

    assert asyncio.run(handler.evict_idle_sessions(600)) == 0
    assert single_calls == []
    assert len(batch_threads) == 1
    assert batch_threads[0] != loop_thread


def test_session_handler_keeps_active_claude_session(monkeypatch, tmp_path: Path) -> None:
    captured: dict[str, Any] = {}

    class _StubClaudeSDKClient:
        def __init__(self, options):
            captured["options"] = options
            captured["disconnects"] = 0

        async def connect(self) -> None:
            captured["connected"] = True

        async def disconnect(self) -> None:
            captured["disconnects"] += 1

    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeSDKClient", _StubClaudeSDKClient)
    monkeypatch.setattr(session_handler_module.time, "monotonic", lambda: 1000.0)

    controller = _Controller(tmp_path)
    handler = SessionHandler(controller)
    context = MessageContext(user_id="U123", channel_id="C123")

    _run_session(handler, context)

    composite_key = f"slack_C123:{tmp_path}"
    handler.session_last_activity[composite_key] = 0.0
    handler.active_sessions.add(composite_key)

    evicted = asyncio.run(handler.evict_idle_sessions(600))

    assert evicted == 0
    assert captured["disconnects"] == 0
    assert composite_key in controller.claude_sessions


@pytest.mark.parametrize("ownership_arrives_during_check", [False, True])
def test_silent_owned_claude_turn_survives_both_reclamation_checks(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    ownership_arrives_during_check: bool,
) -> None:
    captured: dict[str, Any] = {}
    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeSDKClient", _disconnect_counting_client(captured))
    controller = _Controller(tmp_path)
    handler = SessionHandler(controller)
    _run_session(handler, MessageContext(user_id="U123", channel_id="C123"))
    composite_key = f"slack_C123:{tmp_path}"
    handler.session_last_activity[composite_key] = 0.0
    handler.active_sessions.add(composite_key)
    monkeypatch.setattr(session_handler_module.time, "monotonic", lambda: 1_000_000.0)

    def snapshot(target, disposition=SessionRuntimeDisposition.ACTIVE):
        return RuntimeTargetOwnershipSnapshot(
            backend="claude",
            resource_key=target.resource_key,
            activity_runtime_keys=(),
            sessions=(),
            sessionless_active_activity_ids=(),
            sessionless_fallback_run_ids=(),
            disposition=disposition,
        )

    controller.runtime_ownership = SimpleNamespace(
        snapshot=snapshot,
        snapshot_many=lambda targets: tuple(
            snapshot(
                target,
                SessionRuntimeDisposition.RECLAIMABLE
                if ownership_arrives_during_check else SessionRuntimeDisposition.ACTIVE,
            )
            for target in targets
        ),
    )
    assert asyncio.run(handler.evict_idle_sessions(600)) == 0
    assert captured["disconnects"] == 0
    assert composite_key in handler.active_sessions
    assert composite_key in controller.claude_sessions


def test_evict_idle_sessions_force_evicts_stuck_active_session(monkeypatch, tmp_path: Path) -> None:
    """The active flag is not an absolute veto.

    Regression for the no-EOF / blocked-receiver leak: a receiver coroutine that
    stays alive but blocked never releases the per-turn ``active`` flag, so the
    session is pinned in ``active_sessions`` forever and its ``last_activity`` is
    frozen. Once that frozen activity is older than the absolute cap
    (``idle_timeout * multiplier``), the backstop must force-evict it. This is
    distinct from the stream-exhausted path covered elsewhere, which relies on
    the receiver actually terminating to release the flag.
    """
    captured: dict[str, Any] = {}

    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeSDKClient", _disconnect_counting_client(captured))
    monkeypatch.setattr(session_handler_module.time, "monotonic", lambda: 1000.0)

    controller = _Controller(tmp_path)
    cleanup_calls: list[str] = []

    class _ClaudeAgent:
        @staticmethod
        async def force_cleanup_stuck_active_session(
            composite_key: str,
            *,
            runtime_lock_held: bool = False,
        ) -> None:
            assert runtime_lock_held is True
            cleanup_calls.append(composite_key)
            handler.clear_session_tracking(composite_key)

    controller.agent_service = type("AgentService", (), {"agents": {"claude": _ClaudeAgent()}})()
    handler = SessionHandler(controller)
    context = MessageContext(user_id="U123", channel_id="C123")

    _run_session(handler, context)

    composite_key = f"slack_C123:{tmp_path}"
    # Stuck-active: active flag set, but activity frozen 2000s ago. With the
    # default 3x multiplier the cap is 1800s, so 2000s > cap -> force-evict.
    handler.session_last_activity[composite_key] = -1000.0
    handler.active_sessions.add(composite_key)

    evicted = asyncio.run(handler.evict_idle_sessions(600))

    assert evicted == 1
    assert cleanup_calls == [composite_key]
    assert captured["disconnects"] == 0
    assert composite_key in controller.claude_sessions
    assert composite_key not in handler.active_sessions


def test_evict_idle_sessions_keeps_stuck_active_below_cap(monkeypatch, tmp_path: Path) -> None:
    """An active session below the absolute cap is still protected."""
    captured: dict[str, Any] = {}

    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeSDKClient", _disconnect_counting_client(captured))
    monkeypatch.setattr(session_handler_module.time, "monotonic", lambda: 1000.0)

    controller = _Controller(tmp_path)
    handler = SessionHandler(controller)
    context = MessageContext(user_id="U123", channel_id="C123")

    _run_session(handler, context)

    composite_key = f"slack_C123:{tmp_path}"
    # Idle for 1700s: past idle_timeout (600) but below the 1800s absolute cap.
    handler.session_last_activity[composite_key] = -700.0
    handler.active_sessions.add(composite_key)

    evicted = asyncio.run(handler.evict_idle_sessions(600))

    assert evicted == 0
    assert captured["disconnects"] == 0
    assert composite_key in controller.claude_sessions
    assert composite_key in handler.active_sessions


def test_evict_idle_sessions_stuck_cap_floor_dominates_small_timeout(monkeypatch, tmp_path: Path) -> None:
    """A tiny idle timeout must not shrink the active-turn grace below 30min."""
    captured: dict[str, Any] = {}

    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeSDKClient", _disconnect_counting_client(captured))
    monkeypatch.setattr(session_handler_module.time, "monotonic", lambda: 1000.0)

    controller = _Controller(tmp_path)
    handler = SessionHandler(controller)
    context = MessageContext(user_id="U123", channel_id="C123")

    _run_session(handler, context)

    composite_key = f"slack_C123:{tmp_path}"
    # idle_timeout=60 would make a 180s multiplier window; the 1800s floor
    # dominates, so 1000s of quiet active time stays protected.
    handler.session_last_activity[composite_key] = 0.0
    handler.active_sessions.add(composite_key)

    evicted = asyncio.run(handler.evict_idle_sessions(60))

    assert evicted == 0
    assert captured["disconnects"] == 0
    assert composite_key in controller.claude_sessions
    assert composite_key in handler.active_sessions


def test_evict_idle_sessions_stuck_active_backstop_can_be_disabled(monkeypatch, tmp_path: Path) -> None:
    """``stuck_active_multiplier <= 0`` restores the absolute active veto."""
    captured: dict[str, Any] = {}

    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeSDKClient", _disconnect_counting_client(captured))
    monkeypatch.setattr(session_handler_module.time, "monotonic", lambda: 1000.0)

    controller = _Controller(tmp_path)
    handler = SessionHandler(controller)
    context = MessageContext(user_id="U123", channel_id="C123")

    _run_session(handler, context)

    composite_key = f"slack_C123:{tmp_path}"
    handler.session_last_activity[composite_key] = -100000.0
    handler.active_sessions.add(composite_key)

    evicted = asyncio.run(handler.evict_idle_sessions(600, stuck_active_multiplier=0))

    assert evicted == 0
    assert captured["disconnects"] == 0
    assert composite_key in controller.claude_sessions


def test_evict_idle_sessions_spares_session_refreshed_between_passes(monkeypatch, tmp_path: Path) -> None:
    """The recheck pass re-reads ``last_activity`` from current state.

    A session that looked idle in the collect pass but was touched (a new
    message arrived) before the recheck pass must NOT be evicted.
    """
    captured: dict[str, Any] = {}

    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeSDKClient", _disconnect_counting_client(captured))
    monkeypatch.setattr(session_handler_module.time, "monotonic", lambda: 1000.0)

    controller = _Controller(tmp_path)
    handler = SessionHandler(controller)
    context = MessageContext(user_id="U123", channel_id="C123")

    _run_session(handler, context)

    composite_key = f"slack_C123:{tmp_path}"

    class _RefreshingActivity(dict):
        # Collect pass iterates .items() and sees the stale 0.0 (idle 1000s);
        # the recheck pass calls .get() and sees a freshly-touched 900.0
        # (idle 100s < idle_timeout), so the session must be spared.
        def get(self, key, default=None):
            return 900.0

    handler.session_last_activity = _RefreshingActivity({composite_key: 0.0})

    evicted = asyncio.run(handler.evict_idle_sessions(600))

    assert evicted == 0
    assert captured["disconnects"] == 0
    assert composite_key in controller.claude_sessions


def test_evict_idle_sessions_evicts_stuck_active_deactivated_between_passes(monkeypatch, tmp_path: Path) -> None:
    """Stuck-active in the collect pass, deactivated before recheck.

    It must still be evicted — via the normal idle path — since by the recheck
    pass it is no longer active and is well past ``idle_timeout``.
    """
    captured: dict[str, Any] = {}

    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeSDKClient", _disconnect_counting_client(captured))
    monkeypatch.setattr(session_handler_module.time, "monotonic", lambda: 1000.0)

    controller = _Controller(tmp_path)
    handler = SessionHandler(controller)
    context = MessageContext(user_id="U123", channel_id="C123")

    _run_session(handler, context)

    composite_key = f"slack_C123:{tmp_path}"
    # Idle 2000s (>= 1800 stuck cap and >= 600 idle_timeout).
    handler.session_last_activity[composite_key] = -1000.0

    class _DeactivatingActiveSet(set):
        def __init__(self, target_key: str):
            super().__init__()
            self.target_key = target_key
            self.add(target_key)
            self._checks = 0

        def __contains__(self, item):
            if item == self.target_key:
                self._checks += 1
                # active in the collect pass, deactivated by the recheck pass
                return self._checks < 2
            return super().__contains__(item)

    handler.active_sessions = _DeactivatingActiveSet(composite_key)

    evicted = asyncio.run(handler.evict_idle_sessions(600))

    assert evicted == 1
    assert captured["disconnects"] == 1
    assert composite_key not in controller.claude_sessions


def test_reap_orphaned_sessions_disables_in_tree_sweep_when_pid_unresolved(monkeypatch, tmp_path: Path) -> None:
    """If a tracked client's pid cannot be resolved, the in-tree sweep is
    disabled so the live process is not misclassified as an orphan."""
    captured: dict[str, Any] = {}

    async def _fake_reap(**kwargs):
        captured.update(kwargs)
        return 0

    monkeypatch.setattr(session_handler_module, "reap_orphaned_claude_processes", _fake_reap)
    monkeypatch.setattr(session_handler_module, "get_claude_client_pid", lambda client: None)

    controller = _Controller(tmp_path)
    handler = SessionHandler(controller)
    composite_key = f"slack_C123:{tmp_path}"
    controller.claude_sessions[composite_key] = object()  # tracked but pid unresolved

    asyncio.run(handler.reap_orphaned_claude_sessions())

    assert captured["reap_in_tree"] is False


def test_reap_orphaned_sessions_disables_in_tree_sweep_when_create_in_flight(monkeypatch, tmp_path: Path) -> None:
    """A session create in flight (subprocess spawned, not yet tracked) disables
    the in-tree sweep."""
    captured: dict[str, Any] = {}

    async def _fake_reap(**kwargs):
        captured.update(kwargs)
        return 0

    monkeypatch.setattr(session_handler_module, "reap_orphaned_claude_processes", _fake_reap)
    monkeypatch.setattr(session_handler_module, "get_claude_client_pid", lambda client: fake_pid(1))

    controller = _Controller(tmp_path)
    handler = SessionHandler(controller)
    handler.claude_session_creates["slack_C123:/in/flight"] = object()

    asyncio.run(handler.reap_orphaned_claude_sessions())

    assert captured["reap_in_tree"] is False


def test_reap_orphaned_sessions_enables_in_tree_sweep_when_owner_set_complete(monkeypatch, tmp_path: Path) -> None:
    captured: dict[str, Any] = {}

    async def _fake_reap(**kwargs):
        captured.update(kwargs)
        return 0

    monkeypatch.setattr(session_handler_module, "reap_orphaned_claude_processes", _fake_reap)
    monkeypatch.setattr(session_handler_module, "get_claude_client_pid", lambda client: fake_pid(1))

    controller = _Controller(tmp_path)
    handler = SessionHandler(controller)
    controller.claude_sessions[f"slack_C123:{tmp_path}"] = object()

    asyncio.run(handler.reap_orphaned_claude_sessions())

    assert captured["reap_in_tree"] is True


def test_reap_orphaned_sessions_excludes_active_watch_process_roots(monkeypatch, tmp_path: Path) -> None:
    captured: dict[str, Any] = {}

    async def _fake_reap(**kwargs):
        captured.update(kwargs)
        return 0

    class _WatchService:
        @staticmethod
        def active_process_pids():
            return {500}

    monkeypatch.setattr(session_handler_module, "reap_orphaned_claude_processes", _fake_reap)
    monkeypatch.setattr(session_handler_module, "get_claude_client_pid", lambda client: fake_pid(1))

    controller = _Controller(tmp_path)
    controller.watch_service = _WatchService()
    handler = SessionHandler(controller)
    controller.claude_sessions[f"slack_C123:{tmp_path}"] = object()

    asyncio.run(handler.reap_orphaned_claude_sessions())

    assert captured["exclude_pids"] == {500}


def test_reap_orphaned_sessions_excludes_active_claude_auth_clients(monkeypatch, tmp_path: Path) -> None:
    captured: dict[str, Any] = {}

    async def _fake_reap(**kwargs):
        captured.update(kwargs)
        return 0

    class _AuthService:
        @staticmethod
        def active_claude_auth_client_pids():
            return {600}

    monkeypatch.setattr(session_handler_module, "reap_orphaned_claude_processes", _fake_reap)
    monkeypatch.setattr(session_handler_module, "get_claude_client_pid", lambda client: fake_pid(1))

    controller = _Controller(tmp_path)
    controller.agent_auth_service = _AuthService()
    handler = SessionHandler(controller)
    controller.claude_sessions[f"slack_C123:{tmp_path}"] = object()

    asyncio.run(handler.reap_orphaned_claude_sessions())

    assert captured["exclude_pids"] == {600}


def test_reap_orphaned_sessions_disables_in_tree_when_auth_client_pid_unknown(
    monkeypatch,
    tmp_path: Path,
) -> None:
    captured: dict[str, Any] = {}

    async def _fake_reap(**kwargs):
        captured.update(kwargs)
        return 0

    class _AuthService:
        @staticmethod
        def active_claude_auth_client_pids():
            return set()

        @staticmethod
        def has_active_claude_auth_client_with_unknown_pid():
            return True

    monkeypatch.setattr(session_handler_module, "reap_orphaned_claude_processes", _fake_reap)
    monkeypatch.setattr(session_handler_module, "get_claude_client_pid", lambda client: fake_pid(1))

    controller = _Controller(tmp_path)
    controller.agent_auth_service = _AuthService()
    handler = SessionHandler(controller)
    controller.claude_sessions[f"slack_C123:{tmp_path}"] = object()

    asyncio.run(handler.reap_orphaned_claude_sessions())

    assert captured["reap_in_tree"] is False


def test_cleanup_session_logs_exact_runtime_generation(
    monkeypatch,
    tmp_path: Path,
    caplog,
) -> None:
    captured: dict[str, Any] = {}

    monkeypatch.setattr(
        session_handler_module.claude_sdk,
        "ClaudeAgentOptions",
        _StubClaudeAgentOptions,
    )
    monkeypatch.setattr(
        session_handler_module.claude_sdk,
        "ClaudeSDKClient",
        _disconnect_counting_client(captured),
    )

    controller = _Controller(tmp_path)
    controller.runtime_activation = RuntimeActivationRegistry()
    handler = SessionHandler(controller)
    context = MessageContext(user_id="U123", channel_id="C123")
    client = _run_session(handler, context)
    composite_key = f"slack_C123:{tmp_path}"
    identity = getattr(client, "_vibe_runtime_activation_identity")

    async def _exercise_cleanup() -> int:
        receiver = asyncio.create_task(asyncio.sleep(3600))
        controller.receiver_tasks[composite_key] = receiver
        handler.mark_session_active(composite_key)
        receiver_identity = id(receiver)
        with caplog.at_level("INFO", logger="core.handlers.session_handler"):
            await handler.cleanup_session(
                composite_key,
                reason="test_requested_teardown",
            )
        return receiver_identity

    receiver_identity = asyncio.run(_exercise_cleanup())

    evidence = caplog.text
    assert f"session={composite_key}" in evidence
    assert "reason=test_requested_teardown" in evidence
    assert "busy=True" in evidence
    assert f"runtime_generation={identity.generation}" in evidence
    assert f"client_identity={id(client)}" in evidence
    assert f"receiver_identity={receiver_identity}" in evidence
    assert "receiver_done=False" in evidence


def test_cleanup_session_swallows_cancelled_receiver_task(monkeypatch, tmp_path: Path) -> None:
    events = []

    class _StubClaudeSDKClient:
        def __init__(self, options):
            self.disconnects = 0

        async def connect(self) -> None:
            return None

        async def disconnect(self) -> None:
            events.append("disconnect")
            self.disconnects += 1

    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeSDKClient", _StubClaudeSDKClient)

    controller = _Controller(tmp_path)
    handler = SessionHandler(controller)
    context = MessageContext(user_id="U123", channel_id="C123")
    client = _run_session(handler, context)
    composite_key = f"slack_C123:{tmp_path}"

    async def _exercise_cleanup() -> None:
        async def _receiver():
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                events.append("cancel")
                raise

        controller.receiver_tasks[composite_key] = asyncio.create_task(_receiver())
        await asyncio.sleep(0)
        await handler.cleanup_session(composite_key)

    asyncio.run(_exercise_cleanup())

    assert client.disconnects == 1
    assert events == ["disconnect", "cancel"]
    assert composite_key not in controller.receiver_tasks
    assert composite_key not in controller.claude_sessions


def test_cleanup_session_retires_model_hub_process_scope(
    monkeypatch,
    tmp_path: Path,
) -> None:
    class _StubClaudeSDKClient:
        def __init__(self, options):
            pass

        async def connect(self) -> None:
            return None

        async def disconnect(self) -> None:
            return None

    monkeypatch.setattr(
        session_handler_module.claude_sdk,
        "ClaudeAgentOptions",
        _StubClaudeAgentOptions,
    )
    monkeypatch.setattr(
        session_handler_module.claude_sdk,
        "ClaudeSDKClient",
        _StubClaudeSDKClient,
    )

    controller = _Controller(tmp_path)
    handler = SessionHandler(controller)
    context = MessageContext(user_id="U123", channel_id="C123")
    _run_session(handler, context)
    composite_key = f"slack_C123:{tmp_path}"
    retired: list[tuple[str, str]] = []
    controller.model_hub_runtime = SimpleNamespace(
        retire_process_scope=lambda backend, scope: retired.append(
            (backend, scope)
        )
    )

    asyncio.run(handler.cleanup_session(composite_key))

    assert retired == [("claude", composite_key)]


def test_cleanup_session_swallows_receiver_task_failure(monkeypatch, tmp_path: Path) -> None:
    events = []
    disconnected = asyncio.Event()

    class _StubClaudeSDKClient:
        def __init__(self, options):
            self.disconnects = 0

        async def connect(self) -> None:
            return None

        async def disconnect(self) -> None:
            events.append("disconnect")
            self.disconnects += 1
            disconnected.set()

    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeSDKClient", _StubClaudeSDKClient)

    controller = _Controller(tmp_path)
    handler = SessionHandler(controller)
    context = MessageContext(user_id="U123", channel_id="C123")
    client = _run_session(handler, context)
    composite_key = f"slack_C123:{tmp_path}"

    async def _exercise_cleanup() -> None:
        async def _receiver():
            await disconnected.wait()
            events.append("receiver-error")
            raise RuntimeError("receiver failed")

        controller.receiver_tasks[composite_key] = asyncio.create_task(_receiver())
        await asyncio.sleep(0)
        await handler.cleanup_session(composite_key)

    asyncio.run(_exercise_cleanup())

    assert client.disconnects == 1
    assert events == ["disconnect", "receiver-error"]
    assert composite_key not in controller.receiver_tasks
    assert composite_key not in controller.claude_sessions


def test_cleanup_session_drains_finished_receiver_task_failure(monkeypatch, tmp_path: Path) -> None:
    class _StubClaudeSDKClient:
        def __init__(self, options):
            self.disconnects = 0

        async def connect(self) -> None:
            return None

        async def disconnect(self) -> None:
            self.disconnects += 1

    class _DoneReceiverTask:
        drained = False

        @staticmethod
        def done():
            return True

        def exception(self):
            self.drained = True
            return RuntimeError("receiver already failed")

    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeSDKClient", _StubClaudeSDKClient)

    controller = _Controller(tmp_path)
    handler = SessionHandler(controller)
    context = MessageContext(user_id="U123", channel_id="C123")
    client = _run_session(handler, context)
    composite_key = f"slack_C123:{tmp_path}"
    receiver_task = _DoneReceiverTask()
    controller.receiver_tasks[composite_key] = receiver_task

    asyncio.run(handler.cleanup_session(composite_key))

    assert client.disconnects == 1
    assert receiver_task.drained
    assert composite_key not in controller.receiver_tasks
    assert composite_key not in controller.claude_sessions


def test_cleanup_session_cancels_receiver_when_disconnect_is_cancelled(monkeypatch, tmp_path: Path) -> None:
    events = {}

    class _StubClaudeSDKClient:
        def __init__(self, options):
            self.disconnects = 0

        async def connect(self) -> None:
            return None

        async def disconnect(self) -> None:
            self.disconnects += 1
            events["disconnect_started"].set()
            await asyncio.Future()

    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeSDKClient", _StubClaudeSDKClient)

    controller = _Controller(tmp_path)
    handler = SessionHandler(controller)
    context = MessageContext(user_id="U123", channel_id="C123")
    composite_key = f"slack_C123:{tmp_path}"

    async def _exercise_cleanup() -> None:
        events["disconnect_started"] = asyncio.Event()
        events["receiver_cancelled"] = asyncio.Event()
        client = await handler.get_or_create_claude_session(context)

        async def _receiver():
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                events["receiver_cancelled"].set()
                raise

        receiver_task = asyncio.create_task(_receiver())
        controller.receiver_tasks[composite_key] = receiver_task
        cleanup_task = asyncio.create_task(handler.cleanup_session(composite_key))

        await events["disconnect_started"].wait()
        assert composite_key not in controller.receiver_tasks

        cleanup_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cleanup_task

        assert client.disconnects == 1
        assert events["receiver_cancelled"].is_set()

    asyncio.run(_exercise_cleanup())

    assert composite_key not in controller.receiver_tasks
    assert composite_key not in controller.claude_sessions


def test_cleanup_session_preserves_new_receiver_during_disconnect(monkeypatch, tmp_path: Path) -> None:
    events = {}

    class _StubClaudeSDKClient:
        def __init__(self, options):
            self.disconnects = 0

        async def connect(self) -> None:
            return None

        async def disconnect(self) -> None:
            self.disconnects += 1
            events["disconnect_started"].set()
            await asyncio.Future()

    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeSDKClient", _StubClaudeSDKClient)

    controller = _Controller(tmp_path)
    handler = SessionHandler(controller)
    context = MessageContext(user_id="U123", channel_id="C123")
    composite_key = f"slack_C123:{tmp_path}"

    async def _exercise_cleanup() -> None:
        events["disconnect_started"] = asyncio.Event()
        events["old_receiver_cancelled"] = asyncio.Event()
        await handler.get_or_create_claude_session(context)

        async def _old_receiver():
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                events["old_receiver_cancelled"].set()
                raise

        old_receiver = asyncio.create_task(_old_receiver())
        new_receiver = asyncio.create_task(asyncio.sleep(3600))
        controller.receiver_tasks[composite_key] = old_receiver
        handler.mark_session_active(composite_key)
        cleanup_task = asyncio.create_task(handler.cleanup_session(composite_key))

        await events["disconnect_started"].wait()
        assert composite_key not in controller.receiver_tasks
        assert composite_key not in handler.active_sessions
        assert composite_key not in handler.session_last_activity
        controller.receiver_tasks[composite_key] = new_receiver
        handler.mark_session_active(composite_key)

        cleanup_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cleanup_task

        assert events["old_receiver_cancelled"].is_set()
        assert controller.receiver_tasks[composite_key] is new_receiver
        assert composite_key in handler.active_sessions
        assert composite_key not in handler.session_last_activity
        new_receiver.cancel()
        with pytest.raises(asyncio.CancelledError):
            await new_receiver

    asyncio.run(_exercise_cleanup())

    assert composite_key in controller.receiver_tasks
    controller.receiver_tasks.pop(composite_key, None)
    assert composite_key not in controller.claude_sessions


def test_cleanup_session_defers_disconnect_for_current_receiver(monkeypatch, tmp_path: Path) -> None:
    events = {}

    class _StubClaudeSDKClient:
        def __init__(self, options):
            self.disconnects = 0

        async def connect(self) -> None:
            return None

        async def disconnect(self) -> None:
            self.disconnects += 1
            events["disconnect_started"].set()
            await events["release_disconnect"].wait()

    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeSDKClient", _StubClaudeSDKClient)

    controller = _Controller(tmp_path)
    handler = SessionHandler(controller)
    context = MessageContext(user_id="U123", channel_id="C123")
    composite_key = f"slack_C123:{tmp_path}"

    async def _exercise_cleanup() -> None:
        events["cleanup_returned"] = asyncio.Event()
        events["disconnect_started"] = asyncio.Event()
        events["release_disconnect"] = asyncio.Event()
        client = await handler.get_or_create_claude_session(context)

        async def _receiver():
            await handler.cleanup_session(
                composite_key,
                current_receiver_task=asyncio.current_task(),
            )
            events["cleanup_returned"].set()

        receiver_task = asyncio.create_task(_receiver())
        controller.receiver_tasks[composite_key] = receiver_task

        await events["cleanup_returned"].wait()
        assert composite_key not in controller.receiver_tasks
        assert composite_key not in controller.claude_sessions

        await events["disconnect_started"].wait()
        assert client.disconnects == 1
        events["release_disconnect"].set()
        await asyncio.sleep(0)

    asyncio.run(_exercise_cleanup())

    assert composite_key not in controller.receiver_tasks
    assert composite_key not in controller.claude_sessions


def test_evict_idle_sessions_rechecks_active_state_before_cleanup(monkeypatch, tmp_path: Path) -> None:
    class _StubClaudeSDKClient:
        def __init__(self, options):
            self.disconnects = 0

        async def connect(self) -> None:
            return None

        async def disconnect(self) -> None:
            self.disconnects += 1

    class _FlippingActiveSet(set):
        def __init__(self, target_key: str):
            super().__init__()
            self.target_key = target_key
            self._checks = 0

        def __contains__(self, item):
            if item == self.target_key:
                self._checks += 1
                return self._checks >= 2
            return super().__contains__(item)

    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeSDKClient", _StubClaudeSDKClient)
    monkeypatch.setattr(session_handler_module.time, "monotonic", lambda: 1000.0)

    controller = _Controller(tmp_path)
    handler = SessionHandler(controller)
    context = MessageContext(user_id="U123", channel_id="C123")
    client = _run_session(handler, context)
    composite_key = f"slack_C123:{tmp_path}"
    handler.session_last_activity[composite_key] = 0.0
    handler.active_sessions = _FlippingActiveSet(composite_key)

    evicted = asyncio.run(handler.evict_idle_sessions(600))

    assert evicted == 0
    assert client.disconnects == 0
    assert composite_key in controller.claude_sessions


def test_evict_idle_sessions_reaps_native_resume_processes(monkeypatch, tmp_path: Path) -> None:
    captured: dict[str, Any] = {"reap_calls": []}

    class _StubSessions(_Sessions):
        @staticmethod
        def get_claude_session_id(settings_key, base_session_id):
            assert settings_key == "test::C123"
            assert base_session_id == "slack_C123"
            return "native-session-1"

    class _StubClaudeSDKClient:
        def __init__(self, options):
            self.disconnects = 0
            self._transport = type(
                "Transport",
                (),
                {"_process": type("Process", (), {"pid": fake_pid(1)})()},
            )()
            captured["client"] = self

        async def connect(self) -> None:
            return None

        async def disconnect(self) -> None:
            self.disconnects += 1

    async def fake_reap(
        native_session_id,
        *,
        keep_pid=None,
        exclude_pids=None,
        cli_path=None,
        logger,
        terminate_timeout=2.0,
    ):
        captured["reap_calls"].append((native_session_id, keep_pid, cli_path))
        captured["exclude_pids"] = exclude_pids
        return 2

    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeSDKClient", _StubClaudeSDKClient)
    monkeypatch.setattr(session_handler_module, "reap_duplicate_claude_resume_processes", fake_reap)
    monkeypatch.setattr(session_handler_module.time, "monotonic", lambda: 1000.0)

    controller = _Controller(tmp_path)
    controller.settings_manager.sessions = _StubSessions()
    handler = SessionHandler(controller)
    context = MessageContext(user_id="U123", channel_id="C123")

    client = _run_session(handler, context)
    composite_key = f"slack_C123:{tmp_path}"
    handler.session_last_activity[composite_key] = 0.0

    evicted = asyncio.run(handler.evict_idle_sessions(600))

    assert evicted == 1
    assert client.disconnects == 1
    assert getattr(client, "_vibe_native_session_id") == "native-session-1"
    assert captured["reap_calls"] == [("native-session-1", None, "/usr/local/bin/claude-proxy")]
    # The evicted client is gone from the registry, so its own pid stays reapable.
    assert captured["exclude_pids"] == set()


def test_cleanup_defers_duplicate_reap_while_a_client_create_is_in_flight(
    monkeypatch, tmp_path: Path
) -> None:
    """An in-flight create owns a subprocess that is not yet registered.

    Generation locks are per composite key, so another key can be inside
    ``connect()`` for the same native resume id. Its pid cannot appear in
    ``claude_sessions`` yet, so the reap must be deferred instead of running
    against a knowingly incomplete owner set.
    """
    captured: dict[str, Any] = {"reap_calls": 0}

    class _StubClaudeSDKClient:
        def __init__(self, options):
            self.disconnects = 0
            self._transport = type(
                "Transport",
                (),
                {"_process": type("Process", (), {"pid": fake_pid(1)})()},
            )()

        async def connect(self) -> None:
            return None

        async def disconnect(self) -> None:
            self.disconnects += 1

    async def fake_reap(*args, **kwargs):
        captured["reap_calls"] += 1
        return 0

    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeSDKClient", _StubClaudeSDKClient)
    monkeypatch.setattr(session_handler_module, "reap_duplicate_claude_resume_processes", fake_reap)
    monkeypatch.setattr(session_handler_module.time, "monotonic", lambda: 1000.0)

    controller = _Controller(tmp_path)
    handler = SessionHandler(controller)
    context = MessageContext(user_id="U123", channel_id="C123")
    client = _run_session(handler, context)
    composite_key = f"slack_C123:{tmp_path}"
    setattr(client, "_vibe_native_session_id", "native-session-1")
    handler.claude_session_creates["slack_C999:other"] = object()

    asyncio.run(handler.cleanup_session(composite_key))

    assert captured["reap_calls"] == 0
    assert client.disconnects == 1


def test_evict_idle_sessions_protects_pids_of_other_live_sessions(monkeypatch, tmp_path: Path) -> None:
    """The duplicate reap must never target a still-registered client's pid.

    ``force_cleanup_stuck_active_session`` reaches cleanup without a receiver
    task, so ``keep_pid`` is dropped and the reaper falls back to "kill every
    process matching this native session id". Ownership of live pids is the
    guard that survives that path.
    """
    captured: dict[str, Any] = {}

    class _StubClaudeSDKClient:
        def __init__(self, options):
            self.disconnects = 0
            self._transport = type(
                "Transport",
                (),
                {"_process": type("Process", (), {"pid": fake_pid(1)})()},
            )()

        async def connect(self) -> None:
            return None

        async def disconnect(self) -> None:
            self.disconnects += 1

    async def fake_reap(
        native_session_id,
        *,
        keep_pid=None,
        exclude_pids=None,
        cli_path=None,
        logger,
        terminate_timeout=2.0,
    ):
        captured["exclude_pids"] = exclude_pids
        return 0

    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeSDKClient", _StubClaudeSDKClient)
    monkeypatch.setattr(session_handler_module, "reap_duplicate_claude_resume_processes", fake_reap)
    monkeypatch.setattr(session_handler_module.time, "monotonic", lambda: 1000.0)

    controller = _Controller(tmp_path)
    handler = SessionHandler(controller)
    context = MessageContext(user_id="U123", channel_id="C123")
    client = _run_session(handler, context)
    composite_key = f"slack_C123:{tmp_path}"
    setattr(client, "_vibe_native_session_id", "native-session-1")

    # A second live client resuming the same native session id, as created by
    # the turn that follows a force eviction.
    replacement = _StubClaudeSDKClient(None)
    replacement._transport._process.pid = 9876
    setattr(replacement, "_vibe_native_session_id", "native-session-1")
    controller.claude_sessions["slack_C999:other"] = replacement

    asyncio.run(handler.cleanup_session(composite_key))

    assert captured["exclude_pids"] == {9876}


def test_cleanup_defers_duplicate_reap_when_a_live_client_pid_is_unresolved(
    monkeypatch, tmp_path: Path
) -> None:
    """An owner whose pid cannot be read still owns its process.

    ``_live_claude_client_pids`` can only name the pids it can resolve. If a
    registered client is not among them the exclusion set is knowingly partial,
    and running the process-table scan against it can select that live client's
    process. ``reap_orphaned_claude_sessions`` already defers on the same
    signal; duplicate cleanup must not treat a partial set as authoritative.
    """
    captured: dict[str, Any] = {"reap_calls": 0}

    class _StubClaudeSDKClient:
        def __init__(self, options):
            self.disconnects = 0
            self._transport = type(
                "Transport",
                (),
                {"_process": type("Process", (), {"pid": fake_pid(1)})()},
            )()

        async def connect(self) -> None:
            return None

        async def disconnect(self) -> None:
            self.disconnects += 1

    async def fake_reap(*args, **kwargs):
        captured["reap_calls"] += 1
        return 0

    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeSDKClient", _StubClaudeSDKClient)
    monkeypatch.setattr(session_handler_module, "reap_duplicate_claude_resume_processes", fake_reap)
    monkeypatch.setattr(session_handler_module.time, "monotonic", lambda: 1000.0)

    controller = _Controller(tmp_path)
    handler = SessionHandler(controller)
    context = MessageContext(user_id="U123", channel_id="C123")
    client = _run_session(handler, context)
    composite_key = f"slack_C123:{tmp_path}"
    setattr(client, "_vibe_native_session_id", "native-session-1")

    # Registered, live, and resuming the same native id — but its pid cannot be
    # resolved, so it cannot be named in ``exclude_pids``.
    replacement = _StubClaudeSDKClient(None)
    replacement._transport._process.pid = None
    setattr(replacement, "_vibe_native_session_id", "native-session-1")
    controller.claude_sessions["slack_C999:other"] = replacement

    asyncio.run(handler.cleanup_session(composite_key))

    assert captured["reap_calls"] == 0
    assert client.disconnects == 1


def test_cleanup_skips_a_generation_a_replacement_already_took_over(
    monkeypatch, tmp_path: Path
) -> None:
    """Containing a stale teardown must not become a second teardown.

    ``cleanup_session`` resolves the composite key again under the generation
    lock. A caller acting on a client that has since been replaced would
    otherwise disconnect the healthy replacement that now owns the key.
    """
    captured: dict[str, Any] = {"reap_calls": 0}

    class _StubClaudeSDKClient:
        def __init__(self, options):
            self.disconnects = 0
            self._transport = type(
                "Transport",
                (),
                {"_process": type("Process", (), {"pid": fake_pid(1)})()},
            )()

        async def connect(self) -> None:
            return None

        async def disconnect(self) -> None:
            self.disconnects += 1

    async def fake_reap(*args, **kwargs):
        captured["reap_calls"] += 1
        return 0

    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeSDKClient", _StubClaudeSDKClient)
    monkeypatch.setattr(session_handler_module, "reap_duplicate_claude_resume_processes", fake_reap)
    monkeypatch.setattr(session_handler_module.time, "monotonic", lambda: 1000.0)

    controller = _Controller(tmp_path)
    handler = SessionHandler(controller)
    context = MessageContext(user_id="U123", channel_id="C123")
    superseded = _run_session(handler, context)
    composite_key = f"slack_C123:{tmp_path}"
    setattr(superseded, "_vibe_native_session_id", "native-session-1")

    # A newer turn registered its own client under the same key.
    replacement = _StubClaudeSDKClient(None)
    setattr(replacement, "_vibe_native_session_id", "native-session-1")
    controller.claude_sessions[composite_key] = replacement

    asyncio.run(handler.cleanup_session(composite_key, expected_client=superseded))

    assert replacement.disconnects == 0
    assert superseded.disconnects == 0
    assert captured["reap_calls"] == 0
    assert controller.claude_sessions[composite_key] is replacement


def test_cleanup_records_no_teardown_intent_for_an_empty_key(monkeypatch, tmp_path: Path) -> None:
    """No generation retired means nothing to explain later.

    A marker left on an already-empty key opens a 120s window in which the NEXT
    client's genuine ``-9`` — dying inside ``connect()``, before registration
    can clear the record — is suppressed as a service teardown.
    """
    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
    monkeypatch.setattr(session_handler_module.time, "monotonic", lambda: 1000.0)

    controller = _Controller(tmp_path)
    handler = SessionHandler(controller)
    composite_key = f"slack_C123:{tmp_path}"

    asyncio.run(handler.cleanup_session(composite_key))

    assert composite_key not in handler.claude_intentional_teardowns


def test_tracking_a_create_retires_the_previous_teardown_record(monkeypatch, tmp_path: Path) -> None:
    """The marker must not outlive the start of the replacement's creation.

    A new generation that exits ``-9`` inside ``connect()`` never registers, so
    its failure is reported with ``client=None``. Clearing only at registration
    would leave the previous teardown's key-level marker standing to classify
    that genuine crash as our own cleanup and swallow the user-facing error.
    """
    monkeypatch.setattr(session_handler_module.claude_sdk, "ClaudeAgentOptions", _StubClaudeAgentOptions)
    monkeypatch.setattr(session_handler_module.time, "monotonic", lambda: 1000.0)

    controller = _Controller(tmp_path)
    handler = SessionHandler(controller)
    composite_key = f"slack_C123:{tmp_path}"
    handler.claude_intentional_teardowns[composite_key] = 1000.0

    async def scenario() -> bool:
        handler._track_claude_session_create(composite_key)
        # No client was ever handed back, so the caller has none to pass.
        return handler.claude_teardown_is_intentional(
            composite_key, RuntimeError("Claude Code process exited with exit code: -9")
        )

    assert asyncio.run(scenario()) is False
    assert composite_key not in handler.claude_intentional_teardowns


def test_to_app_config_never_spawns_npm_on_async_request_paths(monkeypatch, tmp_path: Path) -> None:
    """Runtime path projection must not shell out to npm.

    ``to_app_config`` is reached from async request handlers, and the npm-global
    branch of the resolver runs ``npm config get prefix`` with a five-second
    timeout. One missing backend would stall an event loop for that long.
    """

    monkeypatch.setenv("AVIBE_DESKTOP_MANAGED_RUNTIME", "1")
    monkeypatch.setenv("PATH", "")
    monkeypatch.setattr("vibe.cli_paths.Path.home", lambda: tmp_path)

    # Recorded rather than raised: ``_npm_prefix_for`` wraps its spawn in a bare
    # ``except Exception``, so an assertion raised here would be swallowed and
    # the test would pass while the subprocess still ran.
    spawned: list[object] = []

    def _record_spawn(*args, **kwargs):
        spawned.append(args)
        raise FileNotFoundError("npm")

    monkeypatch.setattr("vibe.cli_paths.subprocess.run", _record_spawn)

    v2 = V2Config(
        mode="self_host",
        version="2",
        slack=SlackConfig(),
        runtime=RuntimeConfig(default_cwd="/tmp/workdir"),
        # Names no host can resolve, so every cheap candidate misses and the
        # npm-global branch is actually reached. Real binary names would be
        # found in Homebrew or /usr/local on a developer machine and the test
        # would pass without proving anything.
        agents=AgentsConfig(
            claude=ClaudeConfig(cli_path="avibe-absent-claude-cli"),
            codex=CodexConfig(cli_path="avibe-absent-codex-cli"),
            opencode=OpenCodeConfig(cli_path="avibe-absent-opencode-cli"),
        ),
    )

    compat = to_app_config(v2)

    assert spawned == [], f"resolution spawned {len(spawned)} subprocess(es) on an async request path"
    # Unresolvable selectors fall through to the saved value rather than failing.
    assert compat.claude.cli_path == "avibe-absent-claude-cli"
    assert compat.codex is not None and compat.codex.binary == "avibe-absent-codex-cli"
    assert compat.opencode is not None and compat.opencode.binary == "avibe-absent-opencode-cli"


def test_claude_launch_on_an_unlisted_model_holds_the_input(tmp_path) -> None:
    """MH-UNLISTED-001: the Claude launch reaches the shared refusal and hold."""
    controller = _Controller(tmp_path)
    controller.model_hub_runtime = unlisted_model_runtime(tmp_path).model_hub_runtime
    controller.settings_manager.get_channel_routing = lambda _key: RoutingSettings(model=UNLISTED_MODEL)
    handler = SessionHandler(controller)
    context = MessageContext(user_id="U123", channel_id="C123")
    set_dispatch_phase(context, DISPATCH_PHASE_PREWRITE)

    with pytest.raises(ModelHubError) as refused:
        _run_session(handler, context)

    assert str(refused.value) == unlisted_model_copy("claude")
    assert prewrite_failure_evidence(context) == {
        "reason": "model_hub_model_unlisted", "requires_explicit_retry": True, "until_a_model": True,
    }
    assert controller.claude_sessions == {}
