from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path
import shutil
import threading
from typing import Any, Callable, Mapping

import pytest

from core.computer_script_handles import _WINDOW_HANDLE_TOOLS
import core.computer_server as computer_server
from core.computer_server import (
    ComputerServerError,
    ComputerUseServer,
    JsonRpcUpstream,
    _SessionState,
    _TargetLockManager,
    UpstreamUnavailable,
    _fold_tool_result,
    _validate_input,
)
from core.private_fs import make_private_file, windows_security
from core.computer_use import (
    COMPUTER_USE_TOOL_NAMES,
    COMPUTER_USE_MACOS_TOOL_NAMES,
    COMPUTER_USE_APPROVED_TOOL_SNAPSHOTS,
    COMPUTER_USE_SESSION_DISPLAY_TOOL_NAMES,
    ComputerUseState,
    ComputerUseStatus,
    ToolSnapshot,
)


def _snapshot() -> dict[str, Any]:
    source = Path("desktop/cua-driver/tools-v0.31.0.json")
    return json.loads(source.read_text(encoding="utf-8"))


_RELEASED_SNAPSHOT_WITHOUT_ACTIVATION = Path(
    "tests/fixtures/computer_use/released-tools-v0.31.0-28.json"
)


@pytest.fixture
def macos_menu_host(monkeypatch):
    """Exercise Mac-only admission portably without touching the real desktop."""
    monkeypatch.setattr("core.computer_server._windows_host", lambda: False)


def _state(
    tmp_path: Path,
    *,
    generation: int = 1,
    snapshot_source: Path = Path("desktop/cua-driver/tools-v0.31.0.json"),
) -> tuple[Path, ComputerUseState]:
    snapshot_path = tmp_path / "tools.json"
    shutil.copyfile(snapshot_source, snapshot_path)
    digest = hashlib.sha256(snapshot_path.read_bytes()).hexdigest()
    state = ComputerUseState(
        schema_version=1,
        enabled=True,
        state="ready",
        reason=None,
        shell_pid=123,
        instance_id="shell-a",
        generation=generation,
        driver_version="0.31.0",
        tool_snapshot=ToolSnapshot(snapshot_path, digest),
        socket_path=str(tmp_path / "driver.sock"),
        proxy_executable=str(tmp_path / "cua-driver"),
        host_bundle_id="bot.avibe.desktop.acceptance",
    )
    payload = {
        "schema_version": 1,
        "enabled": True,
        "state": "ready",
        "reason": None,
        "shell_pid": 123,
        "instance_id": state.instance_id,
        "generation": state.generation,
        "driver_version": state.driver_version,
        "tool_snapshot": {
            "path": str(snapshot_path),
            "sha256": digest,
        },
        "socket_path": state.socket_path,
        "proxy_executable": state.proxy_executable,
        "host_bundle_id": state.host_bundle_id,
    }
    state_path = tmp_path / "computer-use.json"
    if os.name == "nt":
        # Elevated Windows runners default new files to the Administrators
        # owner. DACL repair cannot change that: create with explicit user
        # ownership, as the shell does, before publishing this fixture.
        fd, temporary = windows_security().create_private_temporary_file(state_path)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream)
        os.replace(temporary, state_path)
    else:
        state_path.write_text(json.dumps(payload), encoding="utf-8")
        make_private_file(state_path)
    return state_path, state


async def _wait_until(
    predicate: Callable[[], object],
    *,
    timeout: float = 5.0,
) -> None:
    """Wait for a condition on a wall-clock bound, never a count of loop turns.

    ``ComputerUseServer.call_tool`` crosses ``asyncio.to_thread`` before it
    reaches the upstream, so how many loop iterations that takes depends on
    how busy the machine is.
    """

    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() >= deadline:
            raise AssertionError(f"condition not met within {timeout} seconds")
        await asyncio.sleep(0.001)


class _ObservedLock(asyncio.Lock):
    """An asyncio lock that records each acquire which has to wait."""

    def __init__(self) -> None:
        super().__init__()
        self.contended = 0

    async def acquire(self) -> bool:
        if self.locked():
            self.contended += 1
        return await super().acquire()


class _ObservedTargetLocks(_TargetLockManager):
    """A target lock manager that records each acquire refused by a held lock."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.refusals = 0

    def _available(self, keys: tuple[tuple[str, str], ...]) -> bool:
        available = super()._available(keys)
        if not available:
            self.refusals += 1
        return available


class FakeUpstream:
    _serial = 0

    def __init__(self) -> None:
        type(self)._serial += 1
        self.serial = type(self)._serial
        self.alive = True
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.inflight = 0
        self.max_inflight = 0
        self.inflight_by_tool: dict[str, int] = {}
        self.max_inflight_by_tool: dict[str, int] = {}
        self.block: asyncio.Event | None = None
        self.blocked_tools: set[str] = {"list_apps"}
        self.tool_errors: set[str] = set()
        self.stale_element_tokens: set[str] = set()
        self.resolved_pid = 7
        self.fail_transport = False
        self.fail_after_unblock = False
        self.close_calls = 0
        self.tcc_accessibility: str | None = "pass"
        self.tcc_screen_recording: str | None = "pass"

    async def request(self, method: str, params: Mapping[str, Any]) -> dict[str, Any]:
        assert method == "tools/call"
        if self.fail_transport:
            raise UpstreamUnavailable("transport failed")
        copied = json.loads(json.dumps(params))
        self.calls.append((method, copied))
        self.inflight += 1
        self.max_inflight = max(self.max_inflight, self.inflight)
        tool_name = params.get("name")
        arguments = params.get("arguments") or {}
        if isinstance(tool_name, str):
            self.inflight_by_tool[tool_name] = (
                self.inflight_by_tool.get(tool_name, 0) + 1
            )
            self.max_inflight_by_tool[tool_name] = max(
                self.max_inflight_by_tool.get(tool_name, 0),
                self.inflight_by_tool[tool_name],
            )
        try:
            if self.block is not None and tool_name in self.blocked_tools:
                await self.block.wait()
            if self.fail_after_unblock:
                raise UpstreamUnavailable("transport failed after replacement")
            element_token = arguments.get("element_token")
            if (
                isinstance(element_token, str)
                and element_token in self.stale_element_tokens
            ):
                return {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "result": {
                        "content": [{"type": "text", "text": "stale token"}],
                        "structuredContent": {
                            "code": "stale_element_token",
                            "dispatched": False,
                        },
                        "isError": True,
                    },
                }
            if tool_name in self.tool_errors:
                return {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "result": {
                        "content": [{"type": "text", "text": "tool failed"}],
                        "isError": True,
                    },
                }
            structured = {"tool": params.get("name")}
            if tool_name in {"get_window_state", "zoom"}:
                structured.update(
                    {
                        "pid": arguments.get("pid", self.resolved_pid),
                        "window_id": arguments.get("window_id"),
                    }
                )
            if tool_name == "get_window_state":
                session = arguments.get("session", "session")
                structured["elements"] = [
                    {"element_token": f"{session}-element-token"}
                ]
            if tool_name == "health_report":
                checks = []
                if self.tcc_accessibility is not None:
                    checks.append({
                        "name": "tcc_accessibility",
                        "status": self.tcc_accessibility,
                        "message": "Accessibility status.",
                    })
                if self.tcc_screen_recording is not None:
                    checks.append({
                        "name": "tcc_screen_recording",
                        "status": self.tcc_screen_recording,
                        "message": "Screen Recording status.",
                    })
                structured = {
                    "schema_version": "1",
                    "platform": "darwin",
                    "driver_version": "0.31.0",
                    "overall": "ok" if all(c["status"] == "pass" for c in checks) else "degraded",
                    "checks": checks,
                }
            return {
                "jsonrpc": "2.0",
                "id": 1,
                "result": {
                    "content": [{"type": "image", "data": "png", "mimeType": "image/png"}],
                    "structuredContent": structured,
                },
            }
        finally:
            self.inflight -= 1
            if isinstance(tool_name, str):
                self.inflight_by_tool[tool_name] -= 1

    async def notify(self, method: str, params: Mapping[str, Any]) -> None:
        return None

    async def close(self) -> None:
        self.close_calls += 1
        self.alive = False


_DRIVER_LIFECYCLE_TOOLS = frozenset(
    {"start_session", "end_session", "get_session", "list_sessions"}
)


def driver_session_ended_refusal(tool: str, session: str) -> dict[str, Any]:
    """The exact wire result cua-driver 0.31.0 returns for an ended name.

    ``serve.rs`` refuses the call before dispatch, and the proxy wraps the
    daemon error through ``tool_error_result`` + ``conforming_error_envelope``.
    """

    return {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {
            "content": [
                {
                    "type": "text",
                    "text": (
                        f"session has ended; tool call '{tool}' was rejected. "
                        f"Call start_session with session '{session}' to start "
                        "it again, or use a new session label."
                    ),
                }
            ],
            "isError": True,
            "structuredContent": {
                "exit_code": 1,
                "code": "tool_invocation_failed",
            },
        },
    }


class DriverSessionUpstream(FakeUpstream):
    """FakeUpstream with Cua's named-session tombstones.

    The real driver retires a named session after five idle minutes
    (``DEFAULT_SESSION_IDLE_TTL``) or on ``end_session``; afterwards only
    ``start_session`` revives the name and every other call is refused before
    it is dispatched.
    """

    def __init__(self, *, revivable: bool = True) -> None:
        super().__init__()
        self.blocked_tools = set()
        self.ended: set[str] = set()
        self.revivable = revivable

    def expire_idle(self, session: str) -> None:
        self.ended.add(session)

    async def request(self, method: str, params: Mapping[str, Any]) -> dict[str, Any]:
        name = params.get("name")
        session = (params.get("arguments") or {}).get("session")
        if name == "start_session" and self.revivable:
            self.ended.discard(session)
        elif name == "end_session":
            self.ended.add(session)
        elif name not in _DRIVER_LIFECYCLE_TOOLS and session in self.ended:
            self.calls.append((method, json.loads(json.dumps(params))))
            return driver_session_ended_refusal(str(name), str(session))
        return await super().request(method, params)


class _TestStdin:
    def __init__(self) -> None:
        self.writes: list[bytes] = []

    def write(self, payload: bytes) -> None:
        self.writes.append(payload)

    async def drain(self) -> None:
        return None

    def close(self) -> None:
        return None

    async def wait_closed(self) -> None:
        return None


class _BlockingStdin(_TestStdin):
    def __init__(self) -> None:
        super().__init__()
        self.release = asyncio.Event()

    async def drain(self) -> None:
        await self.release.wait()


class _EofStream:
    async def readline(self) -> bytes:
        return b""


class _BlockedStream:
    def __init__(self) -> None:
        self.release = asyncio.Event()

    async def readline(self) -> bytes:
        await self.release.wait()
        return b""


class _LinesStream:
    def __init__(self, lines: list[bytes]) -> None:
        self.lines = iter([*lines, b""])

    async def readline(self) -> bytes:
        return next(self.lines)


class _RaisingStream:
    async def readline(self) -> bytes:
        raise RuntimeError("stream reader failed\nwith details")


class _TransportProcess:
    def __init__(self, stdout, *, stdin=None, stderr=None) -> None:
        self.returncode = None
        self.stdin = stdin or _TestStdin()
        self.stdout = stdout
        self.stderr = stderr or _EofStream()

    async def wait(self) -> int:
        self.returncode = 0
        return 0

    def kill(self) -> None:
        self.returncode = -9


def _write_fake_mcp_proxy(path: Path) -> None:
    path.write_text(
        """#!/usr/bin/env python3
import base64
import json
import sys


def send(request_id, result):
    print(
        json.dumps(
            {"jsonrpc": "2.0", "id": request_id, "result": result},
            separators=(",", ":"),
        ),
        flush=True,
    )


for line in sys.stdin:
    message = json.loads(line)
    request_id = message.get("id")
    if request_id is None:
        continue
    method = message.get("method")
    if method == "initialize":
        send(request_id, {"protocolVersion": "2025-06-18"})
        continue
    params = message.get("params") or {}
    if method != "tools/call":
        send(request_id, {})
        continue
    name = params.get("name")
    arguments = params.get("arguments") or {}
    if name == "start_session":
        send(
            request_id,
            {
                "content": [{"type": "text", "text": "session started"}],
                "structuredContent": {"active": True},
            },
        )
        continue
    if name == "get_window_state" and arguments.get("window_id") == 6285:
        send(
            request_id,
            {
                "content": [
                    {
                        "type": "text",
                        "text": "simulated owner lookup failure from the driver",
                    }
                ],
                "structuredContent": {
                    "exit_code": 1,
                    "code": "tool_invocation_failed",
                },
                "isError": True,
            },
        )
        continue
    if name == "get_window_state":
        label = "q" * 500
        elements = [
            {
                "element_index": index,
                "role": "group",
                "label": label,
                "depth": 1,
            }
            for index in range(330)
        ]
        tree_markdown = "\\n".join(
            f"- [element_index {index}] group {label}" for index in range(330)
        )
        send(
            request_id,
            {
                "content": [
                    {
                        "type": "image",
                        "data": base64.b64encode(b"p" * 900000).decode("ascii"),
                        "mimeType": "image/png",
                    }
                ],
                "structuredContent": {
                    "pid": arguments["pid"],
                    "window_id": arguments["window_id"],
                    "element_count": len(elements),
                    "elements": elements,
                    "tree_markdown": tree_markdown,
                    "screenshot_width": 1568,
                    "screenshot_height": 1442,
                    "screenshot_mime_type": "image/png",
                },
            },
        )
        continue
    send(
        request_id,
        {
            "content": [{"type": "text", "text": "unexpected tool"}],
            "isError": True,
        },
    )
""",
        encoding="utf-8",
    )
    path.chmod(0o755)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("snapshot", "windows"),
    [
        (Path("desktop/cua-driver/tools-v0.31.0.json"), False),
        (Path("desktop/cua-driver/tools-windows-v0.31.0.json"), True),
    ],
)
async def test_advertised_surface_requires_session_and_drops_output_schema(
    tmp_path: Path,
    monkeypatch,
    snapshot: Path,
    windows: bool,
) -> None:
    """Schema-driven clients must identify every call, including list_sessions."""

    monkeypatch.setattr("core.computer_server._windows_host", lambda: windows)
    state_path, state = _state(tmp_path, snapshot_source=snapshot)
    server = ComputerUseServer(
        state_path=state_path,
        status_reader=lambda: ComputerUseStatus("ready", None, state),
        upstream_factory=lambda _state: None,  # type: ignore[arg-type]
    )
    advertised = await server.tools()
    names = {tool["name"] for tool in advertised}
    expected = set(COMPUTER_USE_MACOS_TOOL_NAMES if not windows else COMPUTER_USE_TOOL_NAMES)
    expected |= set(COMPUTER_USE_SESSION_DISPLAY_TOOL_NAMES)
    assert len(advertised) == (32 if not windows else 31)
    assert names == expected
    assert "set_agent_cursor_enabled" not in names
    for tool in advertised:
        assert "session" in tool["inputSchema"]["required"]
        assert tool["inputSchema"]["properties"]["session"]["minLength"] == 1
        assert "outputSchema" not in tool


@pytest.mark.asyncio
@pytest.mark.parametrize("windows", [False, True])
async def test_desktop_tools_require_the_switch_and_stay_off_standalone_mcp(
    tmp_path: Path,
    monkeypatch,
    windows: bool,
) -> None:
    monkeypatch.setattr(computer_server, "_windows_host", lambda: windows)
    filename = "tools-windows-v0.31.0.json" if windows else "tools-v0.31.0.json"
    snapshot = Path("desktop/cua-driver/desktop-control") / filename
    state_path, state = _state(tmp_path, snapshot_source=snapshot)
    upstream = FakeUpstream()
    enabled = False
    monkeypatch.setattr(computer_server, "desktop_control_enabled", lambda: enabled)
    monkeypatch.setattr(computer_server, "publish_desktop_policy", lambda _path: True)
    server = ComputerUseServer(
        state_path=state_path,
        status_reader=lambda: ComputerUseStatus("ready", None, state),
        upstream_factory=lambda _state: asyncio.sleep(0, result=upstream),
    )

    hidden = {tool["name"] for tool in await server.tools()}
    assert "get_avibe_desktop_state" not in hidden
    assert "avibe_desktop_input" not in hidden
    if windows:
        ordinary = json.loads((snapshot.parent.parent / filename).read_bytes())["tools"]
        assert hidden == {tool["name"] for tool in ordinary}
        from core.computer_use import COMPUTER_USE_WINDOWS_APPROVED_TOOL_SNAPSHOT_SHA256
        assert state.tool_snapshot.sha256 in COMPUTER_USE_WINDOWS_APPROVED_TOOL_SNAPSHOT_SHA256

    refused = await server.call_tool(
        "get_avibe_desktop_state",
        {"session": "ses-member"},
    )
    assert refused["structuredContent"] == {
        "code": "desktop_mode_disabled",
        "dispatched": False,
        "params": {},
    }
    assert upstream.calls == []
    enabled = True
    standalone = await server.handle({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "get_avibe_desktop_state", "arguments": {"session": "ses-member"}},
    })
    assert standalone["result"]["structuredContent"]["code"] == "unknown_tool"
    assert upstream.calls == []
    accepted = await server.call_tool(
        "get_avibe_desktop_state",
        {"session": "ses-member"},
    )
    assert accepted.get("isError") is not True
    assert upstream.calls[-1][1]["name"] == "get_avibe_desktop_state"


@pytest.mark.asyncio
async def test_desktop_cli_and_script_admit_active_turns_independent_of_source(tmp_path, monkeypatch):
    from types import SimpleNamespace

    import httpx

    from core import internal_server, session_turns
    from modules.im import MessageContext

    snapshot = Path("desktop/cua-driver/desktop-control/tools-v0.31.0.json")
    state_path, state = _state(tmp_path, snapshot_source=snapshot)
    upstream = FakeUpstream()
    monkeypatch.setattr(computer_server, "desktop_control_enabled", lambda: True)
    monkeypatch.setattr(computer_server, "publish_desktop_policy", lambda _path: True)
    server = ComputerUseServer(
        state_path=state_path,
        status_reader=lambda: ComputerUseStatus("ready", None, state),
        upstream_factory=lambda _state: asyncio.sleep(0, result=upstream),
    )
    controller = SimpleNamespace(
        controller_id="controller-test",
        computer_use_server=server,
        _session_id_from_context=lambda context: context.platform_specific["agent_session_id"],
    )
    manager = controller.session_turns = session_turns.SessionTurnManager(controller)
    app = internal_server.create_app(controller)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        session_id = "ses-instance"
        tool = "get_avibe_desktop_state"
        call = {"caller_session_id": session_id, "tool": tool, "arguments": {}}
        assert (await client.post("/internal/computer-use", json=call)).status_code == 409
        for platform, sender in (("avibe", "remote:member"), ("slack", "chat-member"), ("avibe", "scheduled")):
            task = asyncio.create_task(asyncio.sleep(60))
            manager.in_flight[session_id] = session_turns.Turn(
                task=task,
                context=MessageContext(sender, "fixture", platform=platform,
                                       platform_specific={"agent_session_id": session_id}),
                logical_turn_id=f"turn-{sender}",
            )
            try:
                assert (await client.post("/internal/computer-use", json=call)).json()["ok"], platform
                opened = (await client.post("/internal/computer-script/open", json={
                    "caller_session_id": session_id, "timeout_seconds": 10,
                })).json()
                result = await client.post("/internal/computer-script/request", json={
                    "connection_token": opened["connection_token"],
                    "tool": tool, "arguments": {}, "descriptor": None,
                })
                assert result.json()["ok"], result.text
            finally:
                controller.computer_script_sessions.close_all()
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
    assert sum(params["name"] == tool for _, params in upstream.calls) == 6


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exit_kind",
    ["stop", "turn_end", "archive", "archive_commit", "archive_rollback", "cancel", "write_failure", "no_input"],
)
async def test_desktop_input_interruption_rotates_only_the_active_session_policy(
    tmp_path: Path, monkeypatch, exit_kind: str,
) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from config.v2_config import V2Config
    from core import computer_desktop, session_turns
    from modules.im import MessageContext

    state_path, state = _state(
        tmp_path, snapshot_source=Path("desktop/cua-driver/desktop-control/tools-v0.31.0.json")
    )
    cfg = tmp_path / "config.json"
    cfg.write_text("{}", encoding="utf-8")
    config = V2Config.default()
    config.runtime.computer_use_desktop_enabled = True
    monkeypatch.setattr(computer_desktop, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(computer_desktop, "get_config_path", lambda: cfg)
    monkeypatch.setattr(computer_desktop.V2Config, "load", lambda *a, **kw: config)
    monkeypatch.setattr(computer_desktop, "_protected_origins", lambda *_: [])
    monkeypatch.setattr(computer_desktop, "_policy_revision_generation", 0)
    policy = state_path.with_name(computer_desktop.DESKTOP_POLICY_FILE)
    upstream = FakeUpstream()
    upstream.block = asyncio.Event()
    tool = "get_avibe_desktop_state" if exit_kind == "no_input" else "avibe_desktop_input"
    upstream.blocked_tools = {tool}
    server = ComputerUseServer(
        state_path=state_path,
        status_reader=lambda: ComputerUseStatus("ready", None, state),
        upstream_factory=lambda _state: asyncio.sleep(0, result=upstream),
    )
    controller = SimpleNamespace(
        computer_use_server=server,
        command_handler=SimpleNamespace(handle_stop=AsyncMock(return_value=True)),
        _session_id_from_context=lambda ctx: ctx.platform_specific["agent_session_id"],
        _get_session_key=lambda ctx: "avibe::ses-a",
        _get_turn_sink_key=lambda ctx: "avibe::ses-a",
        set_agent_status=lambda *_: None,
    )
    manager = session_turns.SessionTurnManager(controller)
    manager.flush_queue = AsyncMock(return_value=False)
    context = MessageContext("user", "channel", platform="avibe", platform_specific={"agent_session_id": "ses-a"})
    assert manager.register_agent_initiated_turn(context)
    turn = manager.in_flight["ses-a"]
    args = {"session": " ses-a "}
    if exit_kind != "no_input":
        args.update(frame_id="frame-1", action={"kind": "type", "text": "中🦀"})
    pending = asyncio.create_task(server.call_tool(tool, args))
    release_write = threading.Event()
    try:
        await _wait_until(lambda: pending.done() or upstream.inflight_by_tool.get(tool))
        assert not pending.done(), pending.result()
        before = json.loads(policy.read_text())
        assert before["revision"] == ".".join(map(str, before["configuration_stamp"]))
        assert not server.interrupt_desktop_input("ses-b")
        original_write = computer_desktop._write_policy
        writes = []
        loop_thread = threading.get_ident()

        def record_write(path, data):
            writes.append(threading.get_ident())
            if exit_kind == "write_failure":
                release_write.wait(5)
                raise OSError("fixture write failure")
            original_write(path, data)

        monkeypatch.setattr(computer_desktop, "_write_policy", record_write)
        if exit_kind == "turn_end":
            manager.get_turn_sink("avibe::ses-a")["done_event"].set()
            await asyncio.wait_for(turn.task, 2)
        elif exit_kind == "archive":
            manager.mark_session_non_admitting("ses-a")
        elif exit_kind == "archive_commit":
            await manager.run_session_lifecycle("ses-a", lambda: asyncio.sleep(0))
        elif exit_kind == "archive_rollback":
            with pytest.raises(OSError):
                await manager.run_session_lifecycle("ses-a", AsyncMock(side_effect=OSError))
            assert not turn.computer_use_admission_closed
        elif exit_kind == "cancel":
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
        else:
            stopped = await asyncio.wait_for(manager._cancel_legacy_turn("ses-a", turn), 2)
            assert stopped["ok"]
            await asyncio.gather(turn.task, return_exceptions=True)
        if exit_kind == "write_failure":
            await _wait_until(lambda: writes)
            release_write.set()
        await server.close()  # drains any background policy write, never the Stop caller
        if exit_kind in {"no_input", "archive_rollback"}:
            assert writes == []
            return
        assert writes and loop_thread not in writes
        after = json.loads(policy.read_text())
        if exit_kind == "write_failure":
            assert after == before
            return
        assert after["revision"] != before["revision"]
        assert after["configuration_stamp"] == before["configuration_stamp"]
        upstream.block.set()
        await asyncio.gather(pending, return_exceptions=True)
        assert not server.interrupt_desktop_input("ses-a")
        assert await asyncio.to_thread(computer_desktop.publish_desktop_policy, state_path)
        assert json.loads(policy.read_text()) == after
    finally:
        release_write.set()
        upstream.block.set()
        await asyncio.gather(pending, return_exceptions=True)
        turn.task.cancel()
        await asyncio.gather(turn.task, return_exceptions=True)
        await server.close()


@pytest.mark.asyncio
async def test_desktop_switch_is_checked_at_the_driver_pipe(tmp_path: Path, monkeypatch) -> None:
    state_path, state = _state(
        tmp_path, snapshot_source=Path("desktop/cua-driver/desktop-control/tools-v0.31.0.json")
    )
    stdout = asyncio.StreamReader()

    class ReplyingStdin(_TestStdin):
        def write(self, payload: bytes) -> None:
            super().write(payload)
            request = json.loads(payload)
            stdout.feed_data(json.dumps({
                "jsonrpc": "2.0", "id": request["id"],
                "result": {"content": [], "structuredContent": {"ok": True}},
            }).encode() + b"\n")

    stdin = ReplyingStdin()
    upstream = JsonRpcUpstream(_TransportProcess(stdout, stdin=stdin))  # type: ignore[arg-type]
    enabled = True
    monkeypatch.setattr(computer_server, "desktop_control_enabled", lambda: enabled)
    monkeypatch.setattr(computer_server, "publish_desktop_policy", lambda _path: True)
    server = ComputerUseServer(
        state_path=state_path,
        status_reader=lambda: ComputerUseStatus("ready", None, state),
        upstream_factory=lambda _state: asyncio.sleep(0, result=upstream),
    )

    def observe():
        return server.call_tool("get_avibe_desktop_state", {"session": "ses-instance"})

    try:
        assert not (await observe()).get("isError")
        writes = list(stdin.writes)
        assert json.loads(writes[-1])["params"]["name"] == "get_avibe_desktop_state"
        async with upstream._write_lock:
            pending = asyncio.create_task(observe())
            # The request passed both outer locks and is now waiting to write.
            await _wait_until(lambda: bool(upstream._pending))
            enabled = False
        result = await asyncio.wait_for(pending, 2)
        assert result["structuredContent"] == {
            "code": "desktop_mode_disabled", "dispatched": False, "params": {},
        }
        assert stdin.writes == writes
        assert upstream.alive and not upstream._pending
    finally:
        await upstream.close()


@pytest.mark.asyncio
async def test_desktop_drag_forwards_when_enabled_and_blocks_when_disabled(
    tmp_path: Path, monkeypatch
) -> None:
    enabled = True
    monkeypatch.setattr(computer_server, "desktop_control_enabled", lambda: enabled)
    monkeypatch.setattr(computer_server, "publish_desktop_policy", lambda _path: True)
    state_path, state = _state(
        tmp_path, snapshot_source=Path("desktop/cua-driver/desktop-control/tools-v0.31.0.json")
    )
    upstream = FakeUpstream()
    server = ComputerUseServer(
        state_path=state_path,
        status_reader=lambda: ComputerUseStatus("ready", None, state),
        upstream_factory=lambda _state: asyncio.sleep(0, result=upstream),
    )
    drag_action = {
        "kind": "drag",
        "from": {"display_id": 1, "x": 3, "y": 4},
        "to": {"display_id": 2, "x": 5, "y": 6},
        "button": "left",
        "steps": 12,
        "duration_ms": 300,
    }
    forwarded = await server.call_tool(
        "avibe_desktop_input",
        {"session": "ses-owner", "frame_id": "frame-1", "action": drag_action},
        handle_descriptor=None,
    )
    assert not forwarded.get("isError")
    tool_calls = [(params["name"], params["arguments"]) for method, params in upstream.calls if method == "tools/call"]
    assert tool_calls == [
        ("start_session", {"session": "ses-owner"}),
        ("avibe_desktop_input", {"session": "ses-owner", "frame_id": "frame-1", "action": drag_action}),
    ]

    enabled = False
    refused = await server.call_tool(
        "avibe_desktop_input",
        {"session": "ses-owner", "frame_id": "frame-2", "action": drag_action},
        handle_descriptor=None,
    )
    assert refused["isError"] is True
    assert refused["structuredContent"] == {
        "code": "desktop_mode_disabled",
        "dispatched": False,
        "params": {},
    }
    assert len(upstream.calls) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "action",
    [
        {
            "kind": "drag",
            "from": {"display_id": 1, "x": float("inf"), "y": 4},
            "to": {"display_id": 2, "x": 5, "y": 6},
        },
        {
            "kind": "drag",
            "from": {"display_id": 1, "x": 3, "y": 4},
            "to": {"display_id": 2, "x": 5, "y": float("-inf")},
        },
        {
            "kind": "drag",
            "from": {"display_id": 1, "x": float("nan"), "y": 4},
            "to": {"display_id": 2, "x": 5, "y": 6},
        },
        {
            "kind": "click",
            "point": {"display_id": 1, "x": float("inf"), "y": 10},
        },
    ],
)
async def test_desktop_input_rejects_non_finite_coordinates_before_dispatch(
    tmp_path: Path, monkeypatch, action: dict[str, object]
) -> None:
    monkeypatch.setattr(computer_server, "desktop_control_enabled", lambda: True)
    state_path, _ = _state(
        tmp_path, snapshot_source=Path("desktop/cua-driver/desktop-control/tools-v0.31.0.json")
    )

    def unexpected_driver_lookup():
        pytest.fail("non-finite desktop input attempted to look up the driver")

    server = ComputerUseServer(
        state_path=state_path,
        status_reader=unexpected_driver_lookup,
    )
    refused = await server.call_tool(
        "avibe_desktop_input",
        {"session": "ses-owner", "frame_id": "frame-1", "action": action},
        handle_descriptor=None,
    )
    assert refused["isError"] is True
    assert refused["structuredContent"] == {
        "code": "invalid_arguments",
        "dispatched": False,
        "params": {},
    }


@pytest.mark.asyncio
async def test_desktop_input_rejects_deeply_nested_non_finite_action_without_recursion_error(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(computer_server, "desktop_control_enabled", lambda: True)
    state_path, _ = _state(
        tmp_path, snapshot_source=Path("desktop/cua-driver/desktop-control/tools-v0.31.0.json")
    )

    def unexpected_driver_lookup():
        pytest.fail("deeply nested non-finite desktop input attempted to look up the driver")

    nested: Any = float("inf")
    for _ in range(1500):
        nested = [nested]

    server = ComputerUseServer(
        state_path=state_path,
        status_reader=unexpected_driver_lookup,
    )
    refused = await server.call_tool(
        "avibe_desktop_input",
        {"session": "ses-owner", "frame_id": "frame-1", "action": {"kind": "drag", "extra": nested}},
        handle_descriptor=None,
    )
    assert refused["isError"] is True
    assert refused["structuredContent"] == {
        "code": "invalid_arguments",
        "dispatched": False,
        "params": {},
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("snapshot_source, windows, count", [
    (Path("tests/fixtures/computer_use/released-tools-v0.31.0-28.json"), False, 28),
    (Path("tests/fixtures/computer_use/released-tools-v0.31.0-29.json"), False, 29),
    (Path("tests/fixtures/computer_use/delivered-tools-v0.31.0-29.json"), False, 29),
    (Path("desktop/cua-driver/legacy/tools-windows-v0.31.0.json"), True, 29),
    (Path("desktop/cua-driver/menu/tools-v0.31.0.json"), True, 29),
])
async def test_legacy_and_windows_snapshots_never_forward_menu(
    tmp_path, monkeypatch, snapshot_source, windows, count,
):
    monkeypatch.setattr("core.computer_server._windows_host", lambda: windows)
    state_path, state = _state(tmp_path, snapshot_source=snapshot_source)
    upstream = FakeUpstream()
    server = ComputerUseServer(
        state_path=state_path,
        status_reader=lambda: ComputerUseStatus("ready", None, state),
        upstream_factory=lambda _state: asyncio.sleep(0, result=upstream),
    )
    expected = set(COMPUTER_USE_TOOL_NAMES)
    if count == 28:
        expected.remove("bring_to_front")
    assert {tool["name"] for tool in await server.tools()} == expected
    for tool in ("invoke_menu", "unreviewed_upstream_tool"):
        result = await server.call_tool(
            tool, {"session": "ses-menu", "pid": 41, "window_id": 9, "path": ["File"]},
        )
        expected_code = (
            "unknown_tool"
            if windows or tool == "unreviewed_upstream_tool"
            else "desktop_older_than_service"
        )
        expected_params = {"tool": tool} if expected_code == "unknown_tool" else {}
        assert result["structuredContent"] == {
            "code": expected_code,
            "dispatched": False,
            "params": expected_params,
        }
    assert upstream.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("profile", ["desktop-control", "file-picker"])
async def test_file_picker_native_surface_stays_private(tmp_path, macos_menu_host, profile):
    state_path, state = _state(
        tmp_path, snapshot_source=Path(f"desktop/cua-driver/{profile}/tools-v0.31.0.json"),
    )
    upstream = FakeUpstream()
    server = ComputerUseServer(
        state_path=state_path,
        status_reader=lambda: ComputerUseStatus("ready", None, state),
        upstream_factory=lambda _state: asyncio.sleep(0, result=upstream),
    )
    assert "select_file" not in {tool["name"] for tool in await server.tools()}
    target = {"session": "ses-picker", "pid": 41, "window_id": 9}
    result = await server.call_tool("select_file", {**target, "path": "/fixture.txt"})
    assert result["structuredContent"]["code"] == "unknown_tool"
    for tree, screenshot in [(False, False), (True, False), (False, True), (True, True)]:
        result = await server.call_tool("get_window_state", {
            **target, "query": "avibe:file-picker-settlement:v1",
            "include_accessibility_tree": tree, "include_screenshot": screenshot,
        })
        assert result["structuredContent"]["code"] == "invalid_arguments"
        assert result["structuredContent"]["dispatched"] is False
    assert not upstream.calls


def test_snapshot_loader_rejects_changed_or_unapproved_bytes(tmp_path: Path) -> None:
    """The server owns the final digest check before advertising tools."""

    state_path, _state_value = _state(tmp_path)
    payload = json.loads(state_path.read_text(encoding="utf-8"))
    snapshot_path = Path(payload["tool_snapshot"]["path"])
    snapshot_path.write_text(snapshot_path.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="digest"):
        ComputerUseServer(state_path=state_path)


@pytest.mark.parametrize(
    ("platform_snapshot", "released_digest"),
    [
        ("legacy/tools-v0.31.0.json", "45e30d82b6744d334029fae30b350a9e611fe5fe6f90b403126f6a4d819dc456"),
        ("legacy/tools-windows-v0.31.0.json", "20bfe2c6c205c22e35465706736704f5f8effbab88a1e79357646f556d9a5cad"),
    ],
)
@pytest.mark.asyncio
async def test_adopted_desktop_keeps_exact_released_surface(tmp_path, platform_snapshot, released_digest):
    """The Legacy profile ships the byte-for-byte released Mac/Windows snapshot."""
    from core.computer_use import COMPUTER_USE_APPROVED_TOOL_SNAPSHOTS

    baseline = COMPUTER_USE_APPROVED_TOOL_SNAPSHOTS[released_digest]
    assert len(baseline) == 29
    released = Path("desktop/cua-driver") / platform_snapshot
    assert hashlib.sha256(released.read_bytes()).hexdigest() == released_digest
    state_path, _ = _state(tmp_path, snapshot_source=released)
    assert {tool["name"] for tool in await ComputerUseServer(state_path=state_path).tools()} == baseline


@pytest.mark.asyncio
async def test_old_desktop_reports_when_service_owns_a_missing_tool(tmp_path: Path) -> None:
    state_path, state = _state(tmp_path, snapshot_source=Path("desktop/cua-driver/legacy/tools-v0.31.0.json"))
    upstream = FakeUpstream()
    upstream.blocked_tools = set()
    server = ComputerUseServer(
        state_path=state_path,
        status_reader=lambda: ComputerUseStatus("ready", None, state),
        upstream_factory=lambda _state: asyncio.sleep(0, result=upstream),
    )

    older = await server.call_tool(
        "set_agent_cursor_theme", {"session": "ses-old", "theme_id": "cua.default"}
    )
    assert older["structuredContent"] == {
        "code": "desktop_older_than_service",
        "dispatched": False,
        "params": {},
    }
    unknown = await server.call_tool("tool_that_does_not_exist", {"session": "ses-old"})
    assert unknown["structuredContent"] == {
        "code": "unknown_tool",
        "dispatched": False,
        "params": {"tool": "tool_that_does_not_exist"},
    }
    current_dir = tmp_path / "current"
    current_dir.mkdir()
    current_path, current_state = _state(
        current_dir,
        snapshot_source=Path("desktop/cua-driver/desktop-control/tools-v0.31.0.json"),
    )
    current = ComputerUseServer(
        state_path=current_path,
        status_reader=lambda: ComputerUseStatus("ready", None, current_state),
        upstream_factory=lambda _state: asyncio.sleep(0, result=FakeUpstream()),
    )
    assert (
        await current.call_tool(
            "set_agent_cursor_theme", {"session": "ses-current", "theme_id": "cua.default"}
        )
    ).get("isError") is not True
    assert upstream.calls == []


_CUA = Path("desktop/cua-driver")
_MAC_LEGACY_29 = _CUA / "legacy/tools-v0.31.0.json"
_MAC_MENU_30 = _CUA / "menu/tools-v0.31.0.json"
_MAC_CURRENT = _CUA / "tools-v0.31.0.json"
_WIN_LEGACY_29 = _CUA / "legacy/tools-windows-v0.31.0.json"
_WIN_CURRENT = _CUA / "tools-windows-v0.31.0.json"


def _shipped_names(source: Path) -> set[str]:
    return {tool["name"] for tool in json.loads(source.read_bytes())["tools"]}


def _session_tools(source: Path) -> set[str]:
    return {
        tool["name"]
        for tool in json.loads(source.read_bytes())["tools"]
        if "session" in tool["inputSchema"].get("properties", {})
    }


def _generation_switching_server(tmp_path: Path, first: Path):
    """One live server whose Desktop rewrites the genuine state file in place."""

    holder: dict[str, Any] = {}
    state_path, holder["state"] = _state(tmp_path, snapshot_source=first)
    upstreams: list[FakeUpstream] = []
    on_connect: list[Callable[[], None]] = []

    def publish(source: Path) -> None:
        generation = holder["state"].generation + 1
        _, holder["state"] = _state(tmp_path, generation=generation, snapshot_source=source)

    async def factory(state: ComputerUseState) -> FakeUpstream:
        assert state == holder["state"]
        upstream = FakeUpstream()
        upstream.blocked_tools = set()
        upstreams.append(upstream)
        if on_connect:
            # Desktop switches while this proxy is still being reconnected.
            on_connect.pop(0)()
        return upstream

    server = ComputerUseServer(
        state_path=state_path,
        status_reader=lambda: ComputerUseStatus("ready", None, holder["state"]),
        upstream_factory=factory,
    )

    async def listed() -> set[str]:
        reply = await server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        return {tool["name"] for tool in reply["result"]["tools"]}

    return server, upstreams, publish, listed, on_connect


def _forwarded(upstreams: list[FakeUpstream]) -> list[tuple[int, str, dict[str, Any]]]:
    return [
        (index, params["name"], params["arguments"])
        for index, upstream in enumerate(upstreams)
        for _method, params in upstream.calls
    ]


@pytest.mark.asyncio
async def test_live_server_follows_shipped_mac_snapshots_in_place(
    tmp_path: Path,
    macos_menu_host,
) -> None:
    """29 -> menu 30 -> current 32 -> 29 on one server, discovery and admission alike."""

    server, upstreams, publish, listed, on_connect = _generation_switching_server(
        tmp_path, _MAC_LEGACY_29
    )
    menu = {"session": "ses-a", "pid": 41, "window_id": 9, "path": ["File"]}
    display = {"session": "ses-a", "theme_id": "cua.default"}

    async def admits(tool: str, arguments: dict[str, Any], source: Path) -> None:
        before = len(_forwarded(upstreams))
        result = await server.call_tool(tool, arguments)
        assert result.get("structuredContent", {}).get("code") != "unknown_tool", result
        sent = [call for call in _forwarded(upstreams)[before:] if call[1] == tool]
        assert len(sent) == 1
        # The session flag comes from the snapshot of the generation that sent it.
        assert ("session" in sent[0][2]) == (tool in _session_tools(source))

    async def refuses(
        tool: str,
        arguments: dict[str, Any],
        expected_code: str = "unknown_tool",
    ) -> None:
        before = len(_forwarded(upstreams))
        result = await server.call_tool(tool, arguments)
        expected_params = {"tool": tool} if expected_code == "unknown_tool" else {}
        assert result["structuredContent"] == {
            "code": expected_code,
            "dispatched": False,
            "params": expected_params,
        }
        assert all(call[1] != tool for call in _forwarded(upstreams)[before:])

    assert await listed() == _shipped_names(_MAC_LEGACY_29) == set(COMPUTER_USE_TOOL_NAMES)
    await refuses("invoke_menu", menu, "desktop_older_than_service")
    await refuses("set_agent_cursor_theme", display, "desktop_older_than_service")
    assert upstreams == []

    publish(_MAC_MENU_30)
    assert await listed() == _shipped_names(_MAC_MENU_30) == set(COMPUTER_USE_MACOS_TOOL_NAMES)
    await server.call_tool("get_window_state", {"session": "ses-a", "pid": 41, "window_id": 9})
    await admits("invoke_menu", menu, _MAC_MENU_30)
    await refuses("set_agent_cursor_theme", display, "desktop_older_than_service")

    publish(_MAC_CURRENT)
    assert await listed() == _shipped_names(_MAC_CURRENT)
    assert len(await listed()) == 32
    await admits("set_agent_cursor_theme", display, _MAC_CURRENT)

    # Back to 29 while the dead proxy reconnects: the admitted 32-surface
    # attempt is retried and refused against 29, never sent to either proxy.
    upstreams[-1].alive = False
    on_connect.append(lambda: publish(_MAC_LEGACY_29))
    connected = len(upstreams)
    await refuses("set_agent_cursor_theme", display, "desktop_older_than_service")
    assert len(upstreams) == connected + 1 and upstreams[-1].calls == []
    assert await listed() == set(COMPUTER_USE_TOOL_NAMES)
    await server.call_tool("get_window_state", {"session": "ses-a", "pid": 41, "window_id": 9})
    await refuses("invoke_menu", menu, "desktop_older_than_service")
    await admits("list_sessions", {"session": "ses-a"}, _MAC_LEGACY_29)


@pytest.mark.asyncio
async def test_live_server_follows_shipped_windows_snapshots_without_menu(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """Windows legacy 29 <-> current 31 on one server; invoke_menu stays refused."""

    monkeypatch.setattr("core.computer_server._windows_host", lambda: True)
    server, upstreams, publish, listed, _on_connect = _generation_switching_server(
        tmp_path, _WIN_LEGACY_29
    )
    menu = {"session": "ses-w", "pid": 41, "window_id": 9, "path": ["File"]}

    async def code(tool: str, arguments: dict[str, Any]) -> str | None:
        return (await server.call_tool(tool, arguments)).get("structuredContent", {}).get("code")

    for source in (_WIN_LEGACY_29, _WIN_CURRENT, _WIN_LEGACY_29, _WIN_CURRENT):
        if source is not _WIN_LEGACY_29 or upstreams:
            publish(source)
        assert await listed() == _shipped_names(source)
        assert "invoke_menu" not in await listed()
        assert await code("invoke_menu", menu) == "unknown_tool"
        current = source is _WIN_CURRENT
        assert (
            await code("set_agent_cursor_theme", {"session": "ses-w", "theme_id": "cua.default"})
            == "desktop_older_than_service"
        ) is not current
        assert (await code("list_apps", {"session": "ses-w"})) is None
    assert len(await listed()) == 31
    assert all(call[1] != "invoke_menu" for call in _forwarded(upstreams))
    assert [call[1] for call in _forwarded(upstreams) if call[1] == "set_agent_cursor_theme"] == [
        "set_agent_cursor_theme", "set_agent_cursor_theme",
    ]


@pytest.mark.asyncio
async def test_live_server_fails_closed_on_unapproved_published_snapshot(
    tmp_path: Path,
    macos_menu_host,
) -> None:
    server, upstreams, publish, listed, _on_connect = _generation_switching_server(
        tmp_path, _MAC_CURRENT
    )
    assert len(await listed()) == 32
    unapproved = tmp_path / "unapproved.json"
    payload = json.loads(_MAC_CURRENT.read_bytes())
    payload["tools"][0]["description"] = "changed"
    unapproved.write_text(json.dumps(payload), encoding="utf-8")
    publish(unapproved)

    assert await listed() == set()
    refused = await server.call_tool("list_apps", {"session": "ses-a"})
    assert refused["structuredContent"] == {
        "code": "computer_use_unavailable",
        "dispatched": False,
        "params": {"reason": "snapshot_invalid", "status": "unavailable"},
    }
    assert upstreams == []


@pytest.mark.asyncio
@pytest.mark.parametrize("windows", [False, True])
async def test_cursor_visibility_is_never_an_agent_tool(
    tmp_path: Path,
    monkeypatch,
    windows: bool,
) -> None:
    """The user-owned cursor switch is absent from MCP discovery and every call.

    The current snapshots no longer ship it, so publish a copy that still does
    and approve its exact bytes. A later driver pair that re-adds the tool
    therefore cannot make it Agent-callable.
    """

    monkeypatch.setattr("core.computer_server._windows_host", lambda: windows)
    source = _WIN_CURRENT if windows else _MAC_CURRENT
    with_tool = tmp_path / "with-cursor-enabled.json"
    payload = json.loads(source.read_bytes())
    payload["tools"].append({
        "name": "set_agent_cursor_enabled",
        "description": "Show or hide the Agent cursor.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "enabled": {"type": "boolean"},
                "session": {"type": "string"},
            },
            "required": ["enabled"],
        },
    })
    with_tool.write_text(json.dumps(payload), encoding="utf-8")
    digest = hashlib.sha256(with_tool.read_bytes()).hexdigest()
    shipped = set(_shipped_names(source))
    monkeypatch.setattr(
        computer_server,
        "COMPUTER_USE_APPROVED_TOOL_SNAPSHOTS",
        {**COMPUTER_USE_APPROVED_TOOL_SNAPSHOTS, digest: frozenset(shipped | {"set_agent_cursor_enabled"})},
    )
    state_path, state = _state(tmp_path, snapshot_source=with_tool)
    assert state.tool_snapshot.sha256 == digest
    upstream = FakeUpstream()
    server = ComputerUseServer(
        state_path=state_path,
        status_reader=lambda: ComputerUseStatus("ready", None, state),
        upstream_factory=lambda _state: asyncio.sleep(0, result=upstream),
    )
    tool = "set_agent_cursor_enabled"

    reply = await server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert tool not in {item["name"] for item in reply["result"]["tools"]}

    for arguments in (
        {"session": "ses-a", "enabled": False},
        {"session": "ses-a"},
    ):
        result = await server.call_tool(tool, arguments)
        assert result["structuredContent"] == {
            "code": "unknown_tool", "dispatched": False, "params": {"tool": tool},
        }
    mcp = await server.handle({
        "jsonrpc": "2.0",
        "id": 2,
        "method": "tools/call",
        "params": {"name": tool, "arguments": {"session": "ses-a", "enabled": True}},
    })
    assert mcp["result"]["structuredContent"]["code"] == "unknown_tool"
    assert upstream.calls == []


@pytest.mark.asyncio
async def test_session_display_argument_allowlist_covers_mcp_and_direct_calls(
    tmp_path: Path,
    macos_menu_host,
) -> None:
    """get_session_state and set_agent_cursor_theme reject extra fields everywhere.

    The trusted session is supplied by the caller and is not one of the fields.
    A legacy tool keeps every argument it already accepted.
    """

    state_path, state = _state(tmp_path, snapshot_source=_MAC_CURRENT)
    upstream = FakeUpstream()
    server = ComputerUseServer(
        state_path=state_path,
        status_reader=lambda: ComputerUseStatus("ready", None, state),
        upstream_factory=lambda _state: asyncio.sleep(0, result=upstream),
    )

    async def rejected(name: str, arguments: dict[str, Any], *, mcp: bool) -> None:
        if mcp:
            reply = await server.handle({
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            })
            result = reply["result"]
        else:
            result = await server.call_tool(name, arguments)
        assert result["structuredContent"]["code"] == "invalid_arguments"
        assert result["structuredContent"]["dispatched"] is False

    for mcp in (False, True):
        await rejected("get_session_state", {"session": "ses-a", "verbose": True}, mcp=mcp)
        await rejected(
            "set_agent_cursor_theme",
            {"session": "ses-a", "theme_id": "plain", "motion": "off"},
            mcp=mcp,
        )
    assert upstream.calls == []

    theme = await server.call_tool(
        "set_agent_cursor_theme",
        {"session": "ses-a", "theme_id": "plain", "reduced_motion": True},
    )
    assert theme.get("isError") is not True
    state_call = await server.call_tool("get_session_state", {"session": "ses-a"})
    assert state_call.get("isError") is not True
    legacy = await server.call_tool(
        "list_apps", {"session": "ses-a", "include_background": True}
    )
    assert legacy.get("isError") is not True
    assert [params["name"] for _method, params in upstream.calls] == [
        "start_session", "set_agent_cursor_theme", "health_report", "list_apps",
    ]
    assert upstream.calls[-1][1]["arguments"]["include_background"] is True


@pytest.mark.asyncio
async def test_snapshot_discovery_and_reload_never_block_the_event_loop(
    tmp_path: Path,
    monkeypatch,
    macos_menu_host,
) -> None:
    """A slow snapshot read cannot stall other tasks on the same loop."""

    state_path, current = _state(tmp_path, snapshot_source=_MAC_CURRENT)
    gate = threading.Event()
    original = computer_server._load_snapshot

    def slow_load(state: ComputerUseState) -> Any:
        # Both discovery and admission reload a changed generation here.
        assert gate.wait(timeout=5)
        return original(state)

    server = ComputerUseServer(
        state_path=state_path,
        status_reader=lambda: ComputerUseStatus("ready", None, current),
        upstream_factory=lambda _state: asyncio.sleep(0, result=FakeUpstream()),
    )
    monkeypatch.setattr(computer_server, "_load_snapshot", slow_load)
    _, published = _state(tmp_path, generation=2, snapshot_source=_MAC_LEGACY_29)
    current = published

    async def reloads_while_loop_keeps_running(reload) -> set[str]:
        pending = asyncio.create_task(reload())
        await asyncio.sleep(0.05)
        assert not pending.done()
        loop = asyncio.get_running_loop()
        pulsed_at = loop.time()
        await asyncio.sleep(0)
        assert loop.time() - pulsed_at < 0.5
        gate.set()
        return await pending

    def names(result: Any) -> set[str]:
        return {tool["name"] for tool in result["result"]["tools"]}

    async def discover() -> dict[str, Any]:
        return await server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})

    # Discovery takes the state read off the loop.
    discovered = await reloads_while_loop_keeps_running(discover)
    assert names(discovered) == set(COMPUTER_USE_TOOL_NAMES)

    # Admission reloads a cold surface off the loop too: the tool belonged to
    # the previous generation, so nothing short of the new snapshot refuses it.
    gate.clear()
    published = _state(tmp_path, generation=3, snapshot_source=_MAC_CURRENT)[1]
    current = published
    allowed = await reloads_while_loop_keeps_running(
        lambda: server.call_tool("get_session_state", {"session": "ses-a"})
    )
    assert allowed.get("isError") is not True


@pytest.mark.asyncio
async def test_released_snapshot_without_activation_keeps_computer_use_available(
    tmp_path: Path,
) -> None:
    """A newer Runtime adopted by an older desktop shell degrades to no activation."""

    state_path, state = _state(
        tmp_path,
        snapshot_source=_RELEASED_SNAPSHOT_WITHOUT_ACTIVATION,
    )
    upstream = FakeUpstream()
    upstream.blocked_tools = set()
    server = ComputerUseServer(
        state_path=state_path,
        status_reader=lambda: ComputerUseStatus("ready", None, state),
        upstream_factory=lambda _state: asyncio.sleep(0, result=upstream),
    )

    assert {tool["name"] for tool in await server.tools()} == (
        {tool["name"] for tool in json.loads(_RELEASED_SNAPSHOT_WITHOUT_ACTIVATION.read_bytes())["tools"]}
    )
    listed = await server.call_tool("list_apps", {"session": "ses-a"})
    assert not listed.get("isError")
    activated = await server.call_tool(
        "bring_to_front",
        {"session": "ses-a", "pid": 7, "window_id": 9},
    )
    assert activated["structuredContent"] == {
        "code": "desktop_older_than_service",
        "dispatched": False,
        "params": {},
    }
    assert [params["name"] for _method, params in upstream.calls] == [
        "start_session",
        "list_apps",
    ]


@pytest.mark.parametrize(
    ("status", "reason"),
    [
        ("off", "never_enabled"),
        ("off", "toggle_off"),
        ("needs_permission", "accessibility"),
        ("needs_permission", "screen_recording"),
        ("starting", None),
        ("error", "spawn_failed"),
        ("stopped", None),
        ("needs_runtime", "runtime_unavailable"),
        ("unavailable", "shell_not_running"),
        ("unavailable", "daemon_unreachable"),
    ],
)
@pytest.mark.asyncio
async def test_non_ready_call_names_status_and_never_spawns_upstream(
    tmp_path: Path,
    status: str,
    reason: str | None,
) -> None:
    """Every non-ready state is returned per call without creating a proxy."""

    state_path, _state_value = _state(tmp_path)
    starts = 0

    async def factory(_state_value):
        nonlocal starts
        starts += 1
        return FakeUpstream()

    server = ComputerUseServer(
        state_path=state_path,
        status_reader=lambda: ComputerUseStatus(status, reason),
        upstream_factory=factory,
    )
    result = await server.call_tool("list_apps", {"session": "ses-a"})
    assert result["isError"] is True
    payload = json.loads(result["content"][0]["text"])
    assert payload == {
        "code": "computer_use_unavailable",
        "dispatched": False,
        "params": {
            "reason": reason,
            "status": status,
        },
    }
    assert starts == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    (
        "descriptor",
        "tool",
        "arguments",
        "apps",
        "windows",
        "expected_code",
        "expected_tools",
    ),
    [
        (
            {
                "kind": "app",
                "pid": 41,
                "bundle_id": "com.apple.mail",
                "name": None,
            },
            "kill_app",
            {"pid": 41, "session": "ses-script"},
            [
                {
                    "pid": 41,
                    "bundle_id": "com.apple.notes",
                    "name": "Notes",
                }
            ],
            [],
            "stale_app_handle",
            ["start_session", "list_apps"],
        ),
        (
            {
                "kind": "app",
                "pid": 41,
                "bundle_id": "com.apple.mail",
                "name": None,
            },
            "list_windows",
            {"pid": 41, "session": "ses-script"},
            [
                {
                    "pid": 57,
                    "bundle_id": "com.apple.mail",
                    "name": "Mail",
                }
            ],
            [],
            "stale_app_handle",
            ["start_session", "list_apps"],
        ),
        (
            {
                "kind": "window",
                "pid": 41,
                "window_id": 9,
                "app": {
                    "kind": "app",
                    "pid": 41,
                    "bundle_id": "com.apple.mail",
                    "name": None,
                },
            },
            "click",
            {"pid": 41, "window_id": 9, "x": 1, "y": 1, "session": "ses-script"},
            [
                {
                    "pid": 41,
                    "bundle_id": "com.apple.mail",
                    "name": "Mail",
                }
            ],
            [
                {
                    "pid": 57,
                    "window_id": 9,
                    "app_name": "Mail",
                }
            ],
            "stale_window_handle",
            ["start_session", "list_windows"],
        ),
        (
            {
                "kind": "window",
                "pid": 41,
                "window_id": 9,
                "app": {
                    "kind": "app",
                    "pid": 41,
                    "bundle_id": "com.apple.mail",
                    "name": None,
                },
            },
            "click",
            {"pid": 41, "window_id": 9, "x": 1, "y": 1, "session": "ses-script"},
            [],
            [],
            "stale_window_handle",
            ["start_session", "list_windows"],
        ),
        (
            {
                "kind": "window",
                "pid": 41,
                "window_id": 9,
                "app": {
                    "kind": "app",
                    "pid": 41,
                    "bundle_id": "com.apple.mail",
                    "name": None,
                },
            },
            "bring_to_front",
            {"pid": 41, "window_id": 9, "session": "ses-script"},
            [],
            [{"pid": 41, "window_id": 10, "app_name": "Mail"}],
            "stale_window_handle",
            ["start_session", "list_windows"],
        ),
    ],
)
async def test_script_handle_descriptors_are_validated_before_the_action(
    tmp_path: Path,
    descriptor: dict[str, Any],
    tool: str,
    arguments: dict[str, Any],
    apps: list[dict[str, Any]],
    windows: list[dict[str, Any]],
    expected_code: str,
    expected_tools: list[str],
) -> None:
    state_path, state = _state(tmp_path)

    class HandleUpstream(FakeUpstream):
        async def request(
            self,
            method: str,
            params: Mapping[str, Any],
        ) -> dict[str, Any]:
            assert method == "tools/call"
            copied = json.loads(json.dumps(params))
            self.calls.append((method, copied))
            name = params["name"]
            if name == "list_apps":
                structured = {"apps": apps}
            elif name == "list_windows":
                structured = {"windows": windows}
            else:
                structured = {"effect": "confirmed", "route": "system_api"}
            return {
                "jsonrpc": "2.0",
                "id": 1,
                "result": {
                    "content": [],
                    "structuredContent": structured,
                },
            }

    upstream = HandleUpstream()
    server = ComputerUseServer(
        state_path=state_path,
        status_reader=lambda: ComputerUseStatus("ready", None, state),
        upstream_factory=lambda _state: asyncio.sleep(0, result=upstream),
    )

    result = await server.call_tool(
        tool,
        arguments,
        handle_descriptor=descriptor,
    )

    assert result["structuredContent"]["code"] == expected_code
    assert [params["name"] for _method, params in upstream.calls] == expected_tools


@pytest.mark.asyncio
async def test_current_script_window_descriptor_is_not_forwarded_to_driver(
    tmp_path: Path,
) -> None:
    state_path, state = _state(tmp_path)

    class HandleUpstream(FakeUpstream):
        async def request(
            self,
            method: str,
            params: Mapping[str, Any],
        ) -> dict[str, Any]:
            assert method == "tools/call"
            copied = json.loads(json.dumps(params))
            self.calls.append((method, copied))
            name = params["name"]
            if name == "list_apps":
                structured = {
                    "apps": [
                        {
                            "pid": 41,
                            "bundle_id": "com.apple.mail",
                            "name": "Mail",
                        }
                    ]
                }
            elif name == "list_windows":
                structured = {
                    "windows": [
                        {
                            "pid": 41,
                            "window_id": 9,
                            "app_name": "Mail",
                        }
                    ]
                }
            else:
                structured = {"pid": 41, "window_id": 9, "elements": []}
            return {
                "jsonrpc": "2.0",
                "id": 1,
                "result": {
                    "content": [],
                    "structuredContent": structured,
                },
            }

    upstream = HandleUpstream()
    server = ComputerUseServer(
        state_path=state_path,
        status_reader=lambda: ComputerUseStatus("ready", None, state),
        upstream_factory=lambda _state: asyncio.sleep(0, result=upstream),
    )
    descriptor = {
        "kind": "window",
        "pid": 41,
        "window_id": 9,
        "app": {
            "kind": "app",
            "pid": 41,
            "bundle_id": "com.apple.mail",
            "name": None,
        },
    }

    result = await server.call_tool(
        "get_window_state",
        {"pid": 41, "window_id": 9, "session": "ses-script"},
        handle_descriptor=descriptor,
    )

    assert result.get("isError") is not True
    assert [params["name"] for _method, params in upstream.calls] == [
        "start_session",
        "get_window_state",
    ]
    assert upstream.calls[-1][1]["arguments"] == {
        "pid": 41,
        "window_id": 9,
        "session": "ses-script",
    }


_MAIL_WINDOW_DESCRIPTOR = {
    "kind": "window",
    "pid": 41,
    "window_id": 9,
    "app": {
        "kind": "app",
        "pid": 41,
        "bundle_id": "com.apple.mail",
        "name": None,
    },
}


class _WindowHandleUpstream(FakeUpstream):
    """Driver double for one live Mail window that may close or fail to read."""

    def __init__(self) -> None:
        super().__init__()
        self.window_open = True
        self.observation_error: dict[str, Any] | None = None
        self.observation_override: dict[str, Any] | None = None

    async def request(
        self,
        method: str,
        params: Mapping[str, Any],
    ) -> dict[str, Any]:
        assert method == "tools/call"
        self.calls.append((method, json.loads(json.dumps(params))))
        name = params["name"]
        result: dict[str, Any]
        if name == "list_apps":
            result = {
                "content": [],
                "structuredContent": {
                    "apps": [
                        {"pid": 41, "bundle_id": "com.apple.mail", "name": "Mail"}
                    ]
                },
            }
        elif name == "list_windows":
            windows = (
                [{"pid": 41, "window_id": 9, "app_name": "Mail"}]
                if self.window_open
                else []
            )
            result = {"content": [], "structuredContent": {"windows": windows}}
        elif name == "get_window_state" and self.observation_error is not None:
            result = {
                "content": [],
                "structuredContent": self.observation_error,
                "isError": True,
            }
        elif name == "get_window_state":
            result = {
                "content": [],
                "structuredContent": {
                    "pid": 41,
                    "window_id": 9,
                    "elements": [{"element_token": "s1:2", "role": "AXButton"}],
                    **(self.observation_override or {}),
                },
            }
        else:
            result = {
                "content": [],
                "structuredContent": {"effect": "unverifiable"},
            }
        return {"jsonrpc": "2.0", "id": 1, "result": result}


def _window_handle_server(
    tmp_path: Path,
) -> tuple[ComputerUseServer, _WindowHandleUpstream]:
    state_path, state = _state(tmp_path)
    upstream = _WindowHandleUpstream()
    server = ComputerUseServer(
        state_path=state_path,
        status_reader=lambda: ComputerUseStatus("ready", None, state),
        upstream_factory=lambda _state: asyncio.sleep(0, result=upstream),
    )
    return server, upstream


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", sorted(_WINDOW_HANDLE_TOOLS - {"select_file"}))
async def test_window_handle_calls_never_scan_applications(
    tmp_path: Path,
    tool: str,
    monkeypatch,
) -> None:
    """A current window handle costs at most one pid-scoped window lookup."""

    if tool == "invoke_menu":
        monkeypatch.setattr("core.computer_server._windows_host", lambda: False)
    server, upstream = _window_handle_server(tmp_path)
    observed = await server.call_tool(
        "get_window_state",
        {"pid": 41, "window_id": 9, "session": "ses-script"},
        handle_descriptor=_MAIL_WINDOW_DESCRIPTOR,
    )
    assert observed.get("isError") is not True
    upstream.calls.clear()

    result = await server.call_tool(
        tool,
        {"pid": 41, "window_id": 9, "session": "ses-script"},
        handle_descriptor=_MAIL_WINDOW_DESCRIPTOR,
    )

    assert result.get("isError") is not True, result
    names = [params["name"] for _method, params in upstream.calls]
    assert "list_apps" not in names
    assert names.count("list_windows") <= 1
    assert names[-1] == tool
    discovery = [params for _method, params in upstream.calls if params["name"] == "list_windows"]
    assert all(params["arguments"]["pid"] == 41 for params in discovery)


@pytest.mark.asyncio
async def test_element_click_hot_path_validates_its_window_once(
    tmp_path: Path,
) -> None:
    """The SDK's resolve-then-act pair performs exactly one discovery call."""

    server, upstream = _window_handle_server(tmp_path)

    observed = await server.call_tool(
        "get_window_state",
        {
            "pid": 41,
            "window_id": 9,
            "include_screenshot": False,
            "session": "ses-script",
        },
        handle_descriptor=_MAIL_WINDOW_DESCRIPTOR,
    )
    clicked = await server.call_tool(
        "click",
        {"pid": 41, "window_id": 9, "element_token": "s1:2", "session": "ses-script"},
        handle_descriptor=_MAIL_WINDOW_DESCRIPTOR,
    )

    assert observed.get("isError") is not True
    assert clicked.get("isError") is not True
    assert [params["name"] for _method, params in upstream.calls] == [
        "start_session",
        "get_window_state",
        "list_windows",
        "click",
    ]


@pytest.mark.asyncio
async def test_closed_window_observation_reports_a_stale_handle(
    tmp_path: Path,
) -> None:
    server, upstream = _window_handle_server(tmp_path)
    upstream.window_open = False
    upstream.observation_error = {
        "code": "window_id_not_found",
        "detail": "window_id 9 is not a live window",
    }

    result = await server.call_tool(
        "get_window_state",
        {"pid": 41, "window_id": 9, "session": "ses-script"},
        handle_descriptor=_MAIL_WINDOW_DESCRIPTOR,
    )

    assert result["isError"] is True
    assert result["structuredContent"] == {
        "code": "stale_window_handle",
        "dispatched": False,
        "params": {"pid": 41, "window_id": 9},
    }
    assert [params["name"] for _method, params in upstream.calls] == [
        "start_session",
        "get_window_state",
        "list_windows",
    ]
    # A refused observation never authorizes input on the window.
    clicked = await server.call_tool(
        "click",
        {"pid": 41, "window_id": 9, "x": 1, "y": 1, "session": "ses-script"},
        handle_descriptor=_MAIL_WINDOW_DESCRIPTOR,
    )
    assert clicked["structuredContent"]["code"] == "stale_window_handle"
    assert clicked["structuredContent"]["dispatched"] is False
    assert [params["name"] for _method, params in upstream.calls][-1] == "list_windows"


@pytest.mark.asyncio
async def test_failed_observation_of_a_live_window_keeps_the_driver_error(
    tmp_path: Path,
) -> None:
    server, upstream = _window_handle_server(tmp_path)
    upstream.observation_error = {
        "code": "ax_timeout",
        "detail": "the application did not answer",
    }

    result = await server.call_tool(
        "get_window_state",
        {"pid": 41, "window_id": 9, "session": "ses-script"},
        handle_descriptor=_MAIL_WINDOW_DESCRIPTOR,
    )

    assert result["isError"] is True
    assert result["structuredContent"]["code"] == "ax_timeout"
    assert [params["name"] for _method, params in upstream.calls] == [
        "start_session",
        "get_window_state",
        "list_windows",
    ]


@pytest.mark.asyncio
async def test_daemon_generation_and_child_exit_each_replace_proxy_once(
    tmp_path: Path,
) -> None:
    """The backend-facing server survives both independent lifecycle changes."""

    state_path, first_state = _state(tmp_path)
    current = first_state
    upstreams: list[FakeUpstream] = []

    async def factory(_state_value):
        upstream = FakeUpstream()
        upstreams.append(upstream)
        return upstream

    server = ComputerUseServer(
        state_path=state_path,
        status_reader=lambda: ComputerUseStatus("ready", None, current),
        upstream_factory=factory,
    )
    await server.call_tool("list_apps", {"session": "ses-a"})
    await server.call_tool("list_apps", {"session": "ses-a"})
    assert len(upstreams) == 1
    assert [params["name"] for _method, params in upstreams[0].calls] == [
        "start_session",
        "list_apps",
        "list_apps",
    ]

    current = ComputerUseState(
        **{
            **first_state.__dict__,
            "generation": 2,
        }
    )
    await server.call_tool("list_apps", {"session": "ses-a"})
    assert len(upstreams) == 2
    assert [params["name"] for _method, params in upstreams[1].calls] == [
        "start_session",
        "list_apps",
    ]

    upstreams[-1].alive = False
    await server.call_tool("list_apps", {"session": "ses-a"})
    assert len(upstreams) == 3
    assert [params["name"] for _method, params in upstreams[2].calls] == [
        "start_session",
        "list_apps",
    ]


def test_result_folding_preserves_images_and_moves_structured_content() -> None:
    """Codex must receive image blocks even when upstream also returns structure."""

    result = _fold_tool_result(
        {
            "result": {
                "content": [{"type": "image", "data": "png", "mimeType": "image/png"}],
                "structuredContent": {"answer": 42},
                "outputSchema": {"type": "object"},
            }
        }
    )
    assert result["content"][0]["type"] == "image"
    assert result["content"][-1]["type"] == "text"
    assert '"answer":42' in result["content"][-1]["text"]
    assert result["structuredContent"] == {"answer": 42}
    assert "outputSchema" not in result


@pytest.mark.parametrize("code, params", [
    ("capture_failed", {"scope": "window"}),
    ("protected_window", {"pid": 41, "window_id": 9, "reason": "administrator"}),
    ("protected_window", {"reason": "higher_integrity"}),
    ("unverified_window", {"pid": 41, "window_id": 9}),
    ("desktop_unavailable", {}),
    ("administrator_runtime_refused", {}),
])
def test_result_folding_preserves_driver_error_code_params_and_detail(code, params) -> None:
    result = _fold_tool_result(
        {
            "result": {
                "content": [{"type": "text", "text": "fallback driver text"}],
                "structuredContent": {
                    "code": code,
                    "params": params,
                    "message": "Driver refusal diagnostic",
                },
                "isError": True,
            }
        }
    )

    payload = json.loads(result["content"][0]["text"])
    assert payload == {
        "code": code,
        "detail": "Driver refusal diagnostic",
        "message": "Driver refusal diagnostic",
        "params": params,
    }
    assert result["structuredContent"] == payload


@pytest.mark.parametrize(("code", "count"), [("desktop_mode_disabled", 4), ("desktop_input_failed", 0)])
def test_desktop_type_failure_without_refresh_keeps_progress_in_error_params(code, count) -> None:
    result = _fold_tool_result(
        {"result": {"isError": True, "structuredContent": {"code": code, "characters_sent": count}}},
        tool_name="avibe_desktop_input",
    )
    assert result["structuredContent"] == {"code": code, "params": {"characters_sent": count}}


def test_result_folding_keeps_the_driver_not_dispatched_marker() -> None:
    result = _fold_tool_result(
        {
            "result": {
                "content": [],
                "structuredContent": {
                    "code": "background_unavailable",
                    "dispatched": False,
                    "params": {},
                },
                "isError": True,
            }
        }
    )

    payload = json.loads(result["content"][0]["text"])
    assert payload == {
        "code": "background_unavailable",
        "dispatched": False,
        "params": {},
    }
    assert result["structuredContent"] == payload


def test_result_folding_preserves_bounded_detail_inside_driver_params() -> None:
    result = _fold_tool_result(
        {
            "result": {
                "content": [{"type": "text", "text": "fallback driver text"}],
                "structuredContent": {
                    "code": "capture_failed",
                    "params": {
                        "detail": "api_key=supersecretvalue123456\ncapture failed",
                        "scope": "window",
                    },
                },
                "isError": True,
            }
        }
    )

    payload = json.loads(result["content"][0]["text"])
    assert payload == {
        "code": "capture_failed",
        "detail": "api_key=[redacted] capture failed",
        "message": "api_key=[redacted] capture failed",
        "params": {
            "detail": "api_key=[redacted] capture failed",
            "scope": "window",
        },
    }
    assert "supersecretvalue123456" not in result["content"][0]["text"]
    assert result["structuredContent"] == payload


def test_result_folding_preserves_real_driver_exit_code_and_content_detail() -> None:
    result = _fold_tool_result(
        {
            "result": {
                "content": [
                    {
                        "type": "text",
                        "text": "window ownership lookup failed in the driver",
                    }
                ],
                "structuredContent": {
                    "exit_code": 1,
                    "code": "tool_invocation_failed",
                },
                "isError": True,
            }
        }
    )

    payload = json.loads(result["content"][0]["text"])
    assert payload == {
        "code": "tool_invocation_failed",
        "detail": "window ownership lookup failed in the driver",
        "message": "window ownership lookup failed in the driver",
        "params": {"exit_code": 1},
    }
    assert result["structuredContent"] == payload


def test_result_folding_uses_bounded_content_text_for_unstructured_driver_errors() -> None:
    result = _fold_tool_result(
        {
            "result": {
                "content": [
                    {"type": "text", "text": "driver detail\nwith \x00 controls"},
                ],
                "isError": True,
            },
        },
        tool_name="get_window_state",
    )

    payload = json.loads(result["content"][0]["text"])
    assert payload == {
        "code": "upstream_tool_error",
        "detail": "driver detail with controls",
        "message": "driver detail with controls",
        "params": {"tool": "get_window_state"},
    }
    assert result["structuredContent"] == payload


def test_result_folding_preserves_json_rpc_error_code_and_detail() -> None:
    result = _fold_tool_result(
        {
            "error": {
                "code": -32001,
                "message": "driver rejected request",
                "data": {"reason": "window no longer exists"},
            }
        }
    )

    payload = json.loads(result["content"][0]["text"])
    assert payload == {
        "code": "upstream_error",
        "detail": "driver rejected request",
        "message": "driver rejected request",
        "params": {"rpc_code": -32001},
    }
    assert result["structuredContent"] == payload


def test_diagnostic_text_is_bounded_and_single_line() -> None:
    result = _fold_tool_result(
        {
            "result": {
                "content": [
                    {"type": "text", "text": "\x1b[31m" + ("x" * 3_000)},
                ],
                "isError": True,
            }
        }
    )

    payload = json.loads(result["content"][0]["text"])
    detail = payload["detail"]
    assert payload["message"] == detail
    assert len(detail) == 2048
    assert "\n" not in detail
    assert "\x1b" not in detail
    assert detail.endswith("...")


def test_driver_error_detail_redacts_credential_material() -> None:
    result = _fold_tool_result(
        {
            "result": {
                "content": [
                    {
                        "type": "text",
                        "text": "capture failed with api_key=supersecretvalue123456",
                    },
                ],
                "structuredContent": {
                    "code": "capture_failed",
                    "params": {"scope": "window"},
                },
                "isError": True,
            }
        }
    )

    payload = json.loads(result["content"][0]["text"])
    assert payload == {
        "code": "capture_failed",
        "detail": "capture failed with api_key=[redacted]",
        "message": "capture failed with api_key=[redacted]",
        "params": {"scope": "window"},
    }
    assert result["structuredContent"] == payload
    assert "supersecretvalue123456" not in result["content"][0]["text"]


def test_driver_error_detail_redacts_before_flattening_lines() -> None:
    result = _fold_tool_result(
        {
            "result": {
                "content": [
                    {
                        "type": "text",
                        "text": "api_key=supersecretvalue123456\ncapture failed",
                    },
                ],
                "isError": True,
            }
        }
    )

    payload = json.loads(result["content"][0]["text"])
    assert payload["detail"] == "api_key=[redacted] capture failed"
    assert "supersecretvalue123456" not in result["content"][0]["text"]


@pytest.mark.asyncio
async def test_upstream_stderr_and_malformed_json_are_logged(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("WARNING", logger="core.computer_server")
    upstream = JsonRpcUpstream(
        _TransportProcess(
            _LinesStream([b"{not-json\n"]),
            stdin=_TestStdin(),
            stderr=_LinesStream([b"driver stderr detail\n"]),
        )
    )

    await asyncio.gather(upstream._reader_task, upstream._stderr_task)
    assert "malformed JSON" in caplog.text
    assert "driver stderr detail" in caplog.text
    await upstream.close()


@pytest.mark.asyncio
async def test_upstream_diagnostic_logging_is_line_bounded(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("WARNING", logger="core.computer_server")
    malformed = [f"malformed-{index:02d}\\n".encode() for index in range(25)]
    stderr = [f"stderr-{index:02d}\\n".encode() for index in range(25)]
    upstream = JsonRpcUpstream(
        _TransportProcess(
            _LinesStream(malformed),
            stdin=_TestStdin(),
            stderr=_LinesStream(stderr),
        )
    )

    await asyncio.gather(upstream._reader_task, upstream._stderr_task)
    assert "malformed-19" in caplog.text
    assert "malformed-20" not in caplog.text
    assert "stderr-19" in caplog.text
    assert "stderr-20" not in caplog.text
    assert caplog.text.count("further lines suppressed") == 2
    await upstream.close()


@pytest.mark.asyncio
async def test_upstream_stderr_log_redacts_credential_material(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("WARNING", logger="core.computer_server")
    upstream = JsonRpcUpstream(
        _TransportProcess(
            _EofStream(),
            stdin=_TestStdin(),
            stderr=_LinesStream(
                [b"request failed with Authorization: Bearer tokenvalue1234\n"]
            ),
        )
    )

    await asyncio.gather(upstream._reader_task, upstream._stderr_task)
    assert "Authorization: Bearer [redacted]" in caplog.text
    assert "tokenvalue1234" not in caplog.text
    await upstream.close()


@pytest.mark.asyncio
async def test_upstream_reader_exception_is_logged_and_preserved_for_pending_request(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("WARNING", logger="core.computer_server")
    upstream = JsonRpcUpstream(
        _TransportProcess(_RaisingStream(), stdin=_TestStdin())
    )
    with pytest.raises(UpstreamUnavailable, match="stream reader failed"):
        await upstream.request("tools/call", {"name": "list_apps"})

    assert "computer-use upstream reader failed" in caplog.text
    assert "stream reader failed with details" in caplog.text
    await upstream.close()


@pytest.mark.asyncio
async def test_upstream_reader_exception_redacts_detail_from_result_and_log(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class _SecretRaisingStream:
        async def readline(self) -> bytes:
            raise RuntimeError("reader failed with api_key=supersecretvalue123456")

    caplog.set_level("WARNING", logger="core.computer_server")
    upstream = JsonRpcUpstream(
        _TransportProcess(_SecretRaisingStream(), stdin=_TestStdin())
    )
    with pytest.raises(UpstreamUnavailable) as caught:
        await upstream.request("tools/call", {"name": "list_apps"})

    assert "api_key=[redacted]" in str(caught.value)
    assert "supersecretvalue123456" not in str(caught.value)
    assert "api_key=[redacted]" in caplog.text
    assert "supersecretvalue123456" not in caplog.text
    await upstream.close()


@pytest.mark.asyncio
async def test_call_tool_preserves_upstream_unavailable_detail_and_logs(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("WARNING", logger="core.computer_server")
    state_path, state = _state(tmp_path)
    upstream = FakeUpstream()
    upstream.fail_transport = True
    server = ComputerUseServer(
        state_path=state_path,
        status_reader=lambda: ComputerUseStatus("ready", None, state),
        upstream_factory=lambda _state: asyncio.sleep(0, result=upstream),
    )

    result = await server.call_tool("list_apps", {"session": "ses-a"})
    payload = json.loads(result["content"][0]["text"])
    assert payload == {
        "code": "upstream_unavailable",
        "detail": "transport failed",
        "message": "transport failed",
        "dispatched": False,
        "params": {},
    }
    assert "transport failed" in caplog.text


@pytest.mark.asyncio
async def test_post_forward_upstream_failure_does_not_claim_not_dispatched(
    tmp_path: Path,
) -> None:
    state_path, state = _state(tmp_path)
    upstream = FakeUpstream()
    server = ComputerUseServer(
        state_path=state_path,
        status_reader=lambda: ComputerUseStatus("ready", None, state),
        upstream_factory=lambda _state: asyncio.sleep(0, result=upstream),
    )

    started = await server.call_tool("start_session", {"session": "ses-a"})
    assert started.get("isError") is not True

    upstream.fail_transport = True
    result = await server.call_tool("list_apps", {"session": "ses-a"})
    payload = result["structuredContent"]

    assert payload["code"] == "upstream_unavailable"
    assert "dispatched" not in payload


@pytest.mark.asyncio
async def test_real_stdio_proxy_preserves_large_window_state_response(
    tmp_path: Path,
) -> None:
    state_path, state = _state(tmp_path)
    _write_fake_mcp_proxy(Path(state.proxy_executable))
    server = ComputerUseServer(
        state_path=state_path,
        status_reader=lambda: ComputerUseStatus("ready", None, state),
    )

    try:
        result = await server.call_tool(
            "get_window_state",
            {
                "session": "ses-large-window",
                "pid": 97470,
                "window_id": 6286,
            },
        )
    finally:
        await server.close()

    assert result.get("isError") is not True
    image = next(item for item in result["content"] if item.get("type") == "image")
    assert len(image["data"]) == 1_200_000
    payload = result["structuredContent"]
    assert payload["pid"] == 97470
    assert payload["window_id"] == 6286
    assert payload["element_count"] == 330
    assert len(payload["elements"]) == 330
    assert len(payload["tree_markdown"]) > 165_000
    assert payload["screenshot_width"] == 1568
    assert payload["screenshot_height"] == 1442


@pytest.mark.asyncio
async def test_real_stdio_proxy_preserves_driver_failure_detail(
    tmp_path: Path,
) -> None:
    state_path, state = _state(tmp_path)
    _write_fake_mcp_proxy(Path(state.proxy_executable))
    server = ComputerUseServer(
        state_path=state_path,
        status_reader=lambda: ComputerUseStatus("ready", None, state),
    )

    try:
        result = await server.call_tool(
            "get_window_state",
            {
                "session": "ses-driver-error",
                "pid": 97470,
                "window_id": 6285,
            },
        )
    finally:
        await server.close()

    payload = json.loads(result["content"][0]["text"])
    assert payload == {
        "code": "tool_invocation_failed",
        "detail": "simulated owner lookup failure from the driver",
        "message": "simulated owner lookup failure from the driver",
        "params": {"exit_code": 1},
    }


@pytest.mark.asyncio
async def test_one_sessions_calls_are_serial_and_end_releases_after_queue(
    tmp_path: Path,
) -> None:
    """A queued end_session cannot overtake an in-flight call for that session."""

    state_path, state = _state(tmp_path)
    upstream = FakeUpstream()
    upstream.block = asyncio.Event()
    server = ComputerUseServer(
        state_path=state_path,
        status_reader=lambda: ComputerUseStatus("ready", None, state),
        upstream_factory=lambda _state: asyncio.sleep(0, result=upstream),
    )
    session_lock = _ObservedLock()
    server._session_locks["ses-a"] = session_lock
    first = asyncio.create_task(
        server.call_tool("list_apps", {"session": "ses-a"})
    )
    await _wait_until(lambda: upstream.inflight_by_tool.get("list_apps"))
    ending = asyncio.create_task(
        server.call_tool("end_session", {"session": "ses-a"})
    )
    await _wait_until(lambda: session_lock.contended)
    assert not ending.done()
    assert upstream.inflight == 1
    upstream.block.set()
    await first
    await ending
    assert upstream.max_inflight == 1
    names = [params["name"] for _method, params in upstream.calls]
    assert names == ["start_session", "list_apps", "end_session"]


@pytest.mark.asyncio
async def test_named_sessions_start_independently_and_revive_after_end(
    tmp_path: Path,
) -> None:
    """Each Avibe session receives its own Cua lifecycle and end is revivable."""

    state_path, state = _state(tmp_path)
    upstream = FakeUpstream()
    server = ComputerUseServer(
        state_path=state_path,
        status_reader=lambda: ComputerUseStatus("ready", None, state),
        upstream_factory=lambda _state: asyncio.sleep(0, result=upstream),
    )

    await server.call_tool("list_apps", {"session": "ses-a"})
    await server.call_tool("end_session", {"session": "ses-a"})
    await server.call_tool("list_apps", {"session": "ses-b"})
    await server.call_tool("end_session", {"session": "ses-b"})
    await server.call_tool("list_apps", {"session": "ses-a"})

    calls = [
        (params["name"], params["arguments"].get("session"))
        for _method, params in upstream.calls
    ]
    assert calls == [
        ("start_session", "ses-a"),
        ("list_apps", "ses-a"),
        ("end_session", "ses-a"),
        ("start_session", "ses-b"),
        ("list_apps", "ses-b"),
        ("end_session", "ses-b"),
        ("start_session", "ses-a"),
        ("list_apps", "ses-a"),
    ]


@pytest.mark.asyncio
async def test_driver_idle_retired_session_is_started_again_once(
    tmp_path: Path,
) -> None:
    """A Session idle past the driver TTL keeps working instead of dying."""

    state_path, state = _state(tmp_path)
    upstream = DriverSessionUpstream()
    server = ComputerUseServer(
        state_path=state_path,
        status_reader=lambda: ComputerUseStatus("ready", None, state),
        upstream_factory=lambda _state: asyncio.sleep(0, result=upstream),
    )

    first = await server.call_tool("list_apps", {"session": "ses-a"})
    upstream.expire_idle("ses-a")
    second = await server.call_tool("list_apps", {"session": "ses-a"})
    third = await server.call_tool("list_apps", {"session": "ses-a"})

    assert first.get("isError") is not True
    assert second.get("isError") is not True
    assert third.get("isError") is not True
    names = [params["name"] for _method, params in upstream.calls]
    assert names == [
        "start_session",
        "list_apps",
        "list_apps",
        "start_session",
        "list_apps",
        "list_apps",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("tool, action", [
    ("click", {"x": 1, "y": 2}),
    ("invoke_menu", {"path": ["File", "Save…"]}),
])
async def test_driver_retired_session_drops_observations_before_input(
    tmp_path: Path,
    macos_menu_host,
    tool,
    action,
) -> None:
    """The driver retires the ended episode's tokens, so input must re-observe."""

    state_path, state = _state(tmp_path)
    upstream = DriverSessionUpstream()
    server = ComputerUseServer(
        state_path=state_path,
        status_reader=lambda: ComputerUseStatus("ready", None, state),
        upstream_factory=lambda _state: asyncio.sleep(0, result=upstream),
    )
    target = {"session": "ses-a", "pid": 7, "window_id": 9}
    await server.call_tool("get_window_state", target)
    before = await server.call_tool(tool, {**target, **action})
    upstream.expire_idle("ses-a")
    refused = await server.call_tool(tool, {**target, **action})
    await server.call_tool("get_window_state", target)
    after = await server.call_tool(tool, {**target, **action})

    assert before.get("isError") is not True
    assert refused["structuredContent"]["code"] == "observe_first"
    assert refused["structuredContent"]["dispatched"] is False
    assert after.get("isError") is not True
    names = [params["name"] for _method, params in upstream.calls]
    assert names == [
        "start_session",
        "get_window_state",
        tool,
        tool,
        "start_session",
        "get_window_state",
        tool,
    ]


@pytest.mark.asyncio
async def test_driver_session_refused_after_fresh_start_is_not_dispatched(
    tmp_path: Path,
) -> None:
    """Revival is bounded to one start, and the final refusal is unambiguous."""

    state_path, state = _state(tmp_path)
    upstream = DriverSessionUpstream(revivable=False)
    server = ComputerUseServer(
        state_path=state_path,
        status_reader=lambda: ComputerUseStatus("ready", None, state),
        upstream_factory=lambda _state: asyncio.sleep(0, result=upstream),
    )

    await server.call_tool("list_apps", {"session": "ses-a"})
    upstream.expire_idle("ses-a")
    refused = await server.call_tool("list_apps", {"session": "ses-a"})

    assert refused["isError"] is True
    assert refused["structuredContent"]["code"] == "tool_invocation_failed"
    assert refused["structuredContent"]["dispatched"] is False
    assert refused["structuredContent"]["detail"].startswith("session has ended;")
    names = [params["name"] for _method, params in upstream.calls]
    assert names == [
        "start_session",
        "list_apps",
        "list_apps",
        "start_session",
        "list_apps",
    ]


@pytest.mark.asyncio
async def test_in_tool_session_ended_refusal_also_starts_the_session_again(
    tmp_path: Path,
) -> None:
    """The driver's in-tool admission refusal has a second, unstructured shape."""

    state_path, state = _state(tmp_path)
    upstream = DriverSessionUpstream()
    server = ComputerUseServer(
        state_path=state_path,
        status_reader=lambda: ComputerUseStatus("ready", None, state),
        upstream_factory=lambda _state: asyncio.sleep(0, result=upstream),
    )
    refusals = 0
    base_request = upstream.request

    async def request(method: str, params: Mapping[str, Any]) -> dict[str, Any]:
        nonlocal refusals
        if params.get("name") == "list_windows" and refusals == 0:
            refusals += 1
            upstream.calls.append((method, json.loads(json.dumps(params))))
            return {
                "jsonrpc": "2.0",
                "id": 1,
                "result": {
                    "content": [{"type": "text", "text": "session has ended"}],
                    "isError": True,
                    "structuredContent": {
                        "status": "refused",
                        "refusal": {
                            "code": "session_ended",
                            "message": "session has ended",
                        },
                    },
                },
            }
        return await base_request(method, params)

    upstream.request = request  # type: ignore[method-assign]
    await server.call_tool("list_apps", {"session": "ses-a"})
    result = await server.call_tool("list_windows", {"session": "ses-a"})

    assert result.get("isError") is not True
    names = [params["name"] for _method, params in upstream.calls]
    assert names == [
        "start_session",
        "list_apps",
        "list_windows",
        "start_session",
        "list_windows",
    ]


@pytest.mark.asyncio
async def test_end_session_if_active_releases_without_starting_unknown_session(
    tmp_path: Path,
) -> None:
    state_path, state = _state(tmp_path)
    upstream = FakeUpstream()
    server = ComputerUseServer(
        state_path=state_path,
        status_reader=lambda: ComputerUseStatus("ready", None, state),
        upstream_factory=lambda _state: asyncio.sleep(0, result=upstream),
    )

    idle = await server.end_session_if_active("ses-never-used")
    await server.call_tool("list_apps", {"session": "ses-a"})
    ended = await server.end_session_if_active("ses-a")

    assert idle["isError"] is False
    assert ended.get("isError") is not True
    assert "ses-a" not in server._sessions
    names = [params["name"] for _method, params in upstream.calls]
    assert names == ["start_session", "list_apps", "end_session"]


@pytest.mark.asyncio
async def test_retire_session_releases_session_state_and_lock(tmp_path: Path) -> None:
    """Terminal archive cleanup drops both registries without starting unknown sessions."""

    state_path, state = _state(tmp_path)
    upstream = FakeUpstream()
    server = ComputerUseServer(
        state_path=state_path,
        status_reader=lambda: ComputerUseStatus("ready", None, state),
        upstream_factory=lambda _state: asyncio.sleep(0, result=upstream),
    )

    unknown = await server.retire_session("ses-never-used")
    assert unknown.get("isError") is not True
    assert "ses-never-used" not in server._session_locks

    server._session_locks["ses-idle"] = asyncio.Lock()
    server._sessions["ses-idle"] = _SessionState()
    idle = await server.retire_session("ses-idle")
    assert idle.get("isError") is not True
    assert "ses-idle" not in server._sessions
    assert "ses-idle" not in server._session_locks

    await server.call_tool("list_apps", {"session": "ses-a"})
    assert "ses-a" in server._sessions
    assert "ses-a" in server._session_locks

    retired = await server.retire_session("ses-a")

    assert retired.get("isError") is not True
    assert "ses-a" not in server._sessions
    assert "ses-a" not in server._session_locks
    assert [params["name"] for _method, params in upstream.calls] == [
        "start_session",
        "list_apps",
        "end_session",
    ]


@pytest.mark.asyncio
async def test_retire_session_reclaims_state_created_by_admitted_call(
    tmp_path: Path,
) -> None:
    """Archive cleanup waits for an admitted call that has not created state yet."""

    state_path, state = _state(tmp_path)
    upstream = FakeUpstream()
    status_entered = threading.Event()
    release_status = threading.Event()

    def status_reader() -> ComputerUseStatus:
        status_entered.set()
        assert release_status.wait(5)
        return ComputerUseStatus("ready", None, state)

    server = ComputerUseServer(
        state_path=state_path,
        status_reader=status_reader,
        upstream_factory=lambda _state: asyncio.sleep(0, result=upstream),
    )
    call = asyncio.create_task(server.call_tool("list_apps", {"session": "ses-a"}))
    await _wait_until(status_entered.is_set)
    assert "ses-a" in server._session_locks
    assert "ses-a" not in server._sessions

    cleanup = asyncio.create_task(server.retire_session("ses-a"))
    await asyncio.sleep(0)
    release_status.set()
    called = await call
    retired = await cleanup

    assert called.get("isError") is not True
    assert retired.get("isError") is not True
    assert "ses-a" not in server._sessions
    assert "ses-a" not in server._session_locks


@pytest.mark.asyncio
@pytest.mark.parametrize("replace_lock", [False, True])
async def test_late_retire_cleanup_preserves_newer_session_identity(
    tmp_path: Path,
    replace_lock: bool,
) -> None:
    """A delayed archive cleanup cannot remove a replacement state or lock."""

    state_path, state = _state(tmp_path)
    upstream = FakeUpstream()
    server = ComputerUseServer(
        state_path=state_path,
        status_reader=lambda: ComputerUseStatus("ready", None, state),
        upstream_factory=lambda _state: asyncio.sleep(0, result=upstream),
    )
    await server.call_tool("list_apps", {"session": "ses-a"})
    old_lock = server._session_locks["ses-a"]
    entered = asyncio.Event()
    release = asyncio.Event()

    async def delayed_end_session(_session: str) -> dict[str, Any]:
        entered.set()
        await release.wait()
        return {"isError": False, "content": []}

    server.end_session_if_active = delayed_end_session  # type: ignore[method-assign]
    cleanup = asyncio.create_task(server.retire_session("ses-a"))
    await entered.wait()

    new_lock = asyncio.Lock() if replace_lock else old_lock
    new_state = _SessionState()
    server._session_locks["ses-a"] = new_lock
    server._sessions["ses-a"] = new_state
    release.set()
    retired = await cleanup

    assert retired.get("isError") is not True
    assert server._session_locks["ses-a"] is new_lock
    assert server._sessions["ses-a"] is new_state


@pytest.mark.asyncio
async def test_explicit_start_forwards_options_and_normalized_session(
    tmp_path: Path,
) -> None:
    """The public start tool reaches the driver instead of fabricating success."""

    state_path, state = _state(tmp_path)
    upstream = FakeUpstream()
    server = ComputerUseServer(
        state_path=state_path,
        status_reader=lambda: ComputerUseStatus("ready", None, state),
        upstream_factory=lambda _state: asyncio.sleep(0, result=upstream),
    )
    result = await server.call_tool(
        "start_session",
        {
            "session": "  ses-a  ",
            "capture_scope": "window",
            "cursor_theme": {
                "theme_id": "high-contrast",
                "reduced_motion": "on",
            },
        },
    )

    assert not result.get("isError")
    assert [
        (params["name"], params["arguments"])
        for _method, params in upstream.calls
    ] == [
        (
            "start_session",
            {
                "session": "ses-a",
                "capture_scope": "window",
                "cursor_theme": {
                    "theme_id": "high-contrast",
                    "reduced_motion": "on",
                },
            },
        )
    ]
    session_state = server._sessions["ses-a"]
    assert session_state.active_proxy_serial == upstream.serial
    assert session_state.active_daemon_key == state.daemon_key


@pytest.mark.asyncio
async def test_session_label_is_normalized_before_forwarding(
    tmp_path: Path,
) -> None:
    """Whitespace around one public label cannot create a second driver session."""

    state_path, state = _state(tmp_path)
    upstream = FakeUpstream()
    server = ComputerUseServer(
        state_path=state_path,
        status_reader=lambda: ComputerUseStatus("ready", None, state),
        upstream_factory=lambda _state: asyncio.sleep(0, result=upstream),
    )

    await server.call_tool("list_apps", {"session": "  ses-a  "})
    assert [
        params["arguments"].get("session")
        for _method, params in upstream.calls
    ] == ["ses-a", "ses-a"]


@pytest.mark.asyncio
async def test_window_input_requires_observation_of_the_exact_target(
    tmp_path: Path,
) -> None:
    """Input reaches the driver only for an exact window observed in this Session."""

    state_path, state = _state(tmp_path)
    upstream = FakeUpstream()
    server = ComputerUseServer(
        state_path=state_path,
        status_reader=lambda: ComputerUseStatus("ready", None, state),
        upstream_factory=lambda _state: asyncio.sleep(0, result=upstream),
    )

    first = await server.call_tool(
        "click",
        {"session": "ses-a", "pid": 7, "window_id": 9, "x": 1, "y": 2},
    )
    assert "observe_first" in first["content"][0]["text"]

    raw_before_observation = await server.call_tool(
        "click",
        {
            "session": "ses-a",
            "pid": 7,
            "window_id": 9,
            "x": 1,
            "y": 2,
            "click_mode": "raw",
        },
    )
    assert "observe_first" in raw_before_observation["content"][0]["text"]
    assert not any(
        params["arguments"].get("click_mode") == "raw"
        for _method, params in upstream.calls
    )

    observed = await server.call_tool(
        "get_window_state",
        {"session": "ses-a", "pid": 7, "window_id": 9},
    )
    assert not observed.get("isError")
    token = observed["structuredContent"]["elements"][0]["element_token"]
    token_clicked = await server.call_tool(
        "click",
        {"session": "ses-a", "element_token": token, "x": 1, "y": 2},
    )
    assert not token_clicked.get("isError")
    unknown_token = await server.call_tool(
        "click",
        {"session": "ses-a", "element_token": "unknown-token", "x": 1, "y": 2},
    )
    unknown_payload = json.loads(unknown_token["content"][0]["text"])
    assert unknown_payload["code"] == "observe_first"
    assert unknown_payload["dispatched"] is False
    clicked = await server.call_tool(
        "click",
        {"session": "ses-a", "pid": 7, "window_id": 9, "x": 1, "y": 2},
    )
    assert not clicked.get("isError")

    raw_after_observation = await server.call_tool(
        "click",
        {
            "session": "ses-a",
            "pid": 7,
            "window_id": 9,
            "x": 1,
            "y": 2,
            "click_mode": "raw",
        },
    )
    assert not raw_after_observation.get("isError")
    assert upstream.calls[-1][1]["arguments"]["click_mode"] == "raw"


_FOCUS_CHANGING_INPUT = [
    ("click", {"x": 1, "y": 2, "delivery_mode": "foreground"}),
    ("click", {"x": 1, "y": 2, "modifier": ["cmd"], "delivery_mode": "foreground"}),
    ("double_click", {"x": 1, "y": 2, "delivery_mode": "foreground"}),
    ("right_click", {"x": 1, "y": 2, "delivery_mode": "foreground"}),
    ("drag", {"from_x": 1, "from_y": 2, "to_x": 3, "to_y": 4, "delivery_mode": "foreground"}),
    ("scroll", {"direction": "down", "delivery_mode": "foreground"}),
    ("type_text", {"text": "hello", "delivery_mode": "foreground"}),
    ("press_key", {"key": "return", "delivery_mode": "foreground"}),
    ("press_key", {"key": "l", "modifiers": ["cmd"]}),
    ("press_key", {"key": "g", "modifiers": ["meta", "shift"]}),
    ("hotkey", {"keys": ["cmd", "l"], "delivery_mode": "foreground"}),
    ("hotkey", {"keys": ["command", "shift", "g"]}),
    ("hotkey", {"keys": "meta+1"}),
    ("hotkey", {"keys": ["⌘", "9"]}),
    ("hotkey", {"keys": ["cmd", "shift", "["]}),
    ("hotkey", {"keys": ["cmd", "]"]}),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("tool", "extra"), _FOCUS_CHANGING_INPUT)
async def test_focus_changing_input_reaches_the_driver_unchanged(
    tmp_path: Path,
    tool: str,
    extra: dict[str, Any],
) -> None:
    """Foreground delivery and focus-changing chords are ordinary input.

    They keep every target obligation of background input (exact window,
    observe-first) and add no refusal or consent step of their own.
    """

    state_path, state = _state(tmp_path)
    upstream = FakeUpstream()
    server = ComputerUseServer(
        state_path=state_path,
        status_reader=lambda: ComputerUseStatus("ready", None, state),
        upstream_factory=lambda _state: asyncio.sleep(0, result=upstream),
    )
    arguments = {"session": "ses-a", "pid": 7, "window_id": 9, **extra}

    unobserved = await server.call_tool(tool, arguments)
    assert unobserved["structuredContent"] == {
        "code": "observe_first",
        "dispatched": False,
        "params": {},
    }
    assert not any(params["name"] == tool for _method, params in upstream.calls)

    observed = await server.call_tool(
        "get_window_state",
        {"session": "ses-a", "pid": 7, "window_id": 9},
    )
    assert not observed.get("isError")
    result = await server.call_tool(tool, arguments)

    assert not result.get("isError"), result
    method, forwarded = upstream.calls[-1]
    assert method == "tools/call"
    assert forwarded == {"name": tool, "arguments": arguments}


@pytest.mark.asyncio
async def test_window_activation_forwards_one_exact_window_without_observation(
    tmp_path: Path,
) -> None:
    """Activation is not input: it needs an exact window but no prior observation."""

    state_path, state = _state(tmp_path)
    upstream = FakeUpstream()
    server = ComputerUseServer(
        state_path=state_path,
        status_reader=lambda: ComputerUseStatus("ready", None, state),
        upstream_factory=lambda _state: asyncio.sleep(0, result=upstream),
    )

    for arguments in ({"pid": 7}, {"window_id": 9}, {"pid": True, "window_id": 9}):
        refused = await server.call_tool(
            "bring_to_front",
            {"session": "ses-a", **arguments},
        )
        assert refused["structuredContent"]["code"] == "window_target_required"
        assert refused["structuredContent"]["dispatched"] is False
    assert not any(params["name"] == "bring_to_front" for _method, params in upstream.calls)

    activated = await server.call_tool(
        "bring_to_front",
        {"session": "ses-a", "pid": 7, "window_id": 9},
    )

    assert not activated.get("isError"), activated
    assert [params["name"] for _method, params in upstream.calls] == [
        "start_session",
        "bring_to_front",
    ]
    assert upstream.calls[-1][1]["arguments"] == {
        "session": "ses-a",
        "pid": 7,
        "window_id": 9,
    }


@pytest.mark.asyncio
async def test_window_activation_shares_the_exact_window_lock(
    tmp_path: Path,
) -> None:
    """Activation cannot interleave with another Session's input to that window."""

    state_path, state = _state(tmp_path)
    upstream = FakeUpstream()
    upstream.block = asyncio.Event()
    upstream.blocked_tools = {"click"}
    server = ComputerUseServer(
        state_path=state_path,
        status_reader=lambda: ComputerUseStatus("ready", None, state),
        upstream_factory=lambda _state: asyncio.sleep(0, result=upstream),
        target_lock_manager=_TargetLockManager(wait_seconds=0.01),
    )
    observed = await server.call_tool(
        "get_window_state",
        {"session": "ses-a", "pid": 7, "window_id": 9},
    )
    assert not observed.get("isError")
    click = asyncio.create_task(
        server.call_tool(
            "click",
            {"session": "ses-a", "pid": 7, "window_id": 9, "x": 1, "y": 2},
        )
    )
    await _wait_until(lambda: upstream.inflight_by_tool.get("click"))

    same_window = await server.call_tool(
        "bring_to_front",
        {"session": "ses-b", "pid": 7, "window_id": 9},
    )
    other_window = await server.call_tool(
        "bring_to_front",
        {"session": "ses-b", "pid": 7, "window_id": 10},
    )

    assert same_window["structuredContent"]["code"] == "target_busy"
    assert same_window["structuredContent"]["dispatched"] is False
    assert not other_window.get("isError")
    assert [
        params["arguments"]["window_id"]
        for _method, params in upstream.calls
        if params["name"] == "bring_to_front"
    ] == [10]
    upstream.block.set()
    assert not (await click).get("isError")


@pytest.mark.asyncio
async def test_pidless_zoom_preserves_observation_for_exact_window_input(
    tmp_path: Path,
) -> None:
    """A zoom that resolves its pid from the driver keeps the legacy wildcard observation."""

    state_path, state = _state(tmp_path)
    upstream = FakeUpstream()
    server = ComputerUseServer(
        state_path=state_path,
        status_reader=lambda: ComputerUseStatus("ready", None, state),
        upstream_factory=lambda _state: asyncio.sleep(0, result=upstream),
    )

    zoomed = await server.call_tool(
        "zoom",
        {
            "session": "ses-a",
            "window_id": 9,
            "x1": 0,
            "y1": 0,
            "x2": 100,
            "y2": 100,
        },
    )
    assert not zoomed.get("isError")
    clicked = await server.call_tool(
        "click",
        {"session": "ses-a", "pid": 7, "window_id": 9, "x": 1, "y": 2},
    )
    assert not clicked.get("isError")


def test_raw_click_mode_is_admitted_only_for_exact_background_pixel_click() -> None:
    valid_raw_click = {
        "click_mode": "raw",
        "pid": 7,
        "window_id": 9,
        "x": 1,
        "y": 2,
    }

    _validate_input("click", valid_raw_click)
    _validate_input(
        "click",
        {**valid_raw_click, "delivery_mode": "background"},
    )
    with pytest.raises(ComputerServerError, match="only for the click tool"):
        _validate_input("get_window_state", {"click_mode": "raw"})
    with pytest.raises(ComputerServerError, match="exact pid"):
        _validate_input(
            "click",
            {
                **valid_raw_click,
                "modifier": ["cmd"],
            },
        )
    for delivery_mode in (None, "foreground", "future-mode"):
        with pytest.raises(ComputerServerError, match="background left-click"):
            _validate_input(
                "click",
                {**valid_raw_click, "delivery_mode": delivery_mode},
            )
    with pytest.raises(ComputerServerError, match="auto.*raw"):
        _validate_input("click", {"click_mode": "semantic"})


@pytest.mark.asyncio
async def test_proxy_replacement_clears_observations(tmp_path: Path) -> None:
    """A fresh upstream proxy cannot reuse observations from the old process."""

    state_path, state = _state(tmp_path)
    upstreams: list[FakeUpstream] = []

    async def factory(_state):
        upstream = FakeUpstream()
        upstreams.append(upstream)
        return upstream

    server = ComputerUseServer(
        state_path=state_path,
        status_reader=lambda: ComputerUseStatus("ready", None, state),
        upstream_factory=factory,
    )
    await server.call_tool(
        "get_window_state",
        {"session": "ses-a", "pid": 7, "window_id": 9},
    )
    upstreams[0].alive = False
    await server.call_tool("list_apps", {"session": "ses-a"})
    stale = await server.call_tool(
        "click",
        {"session": "ses-a", "pid": 7, "window_id": 9, "x": 1, "y": 2},
    )
    assert "observe_first" in stale["content"][0]["text"]


@pytest.mark.asyncio
async def test_transport_failure_discards_an_alive_proxy_and_its_observations(
    tmp_path: Path,
) -> None:
    """A broken reader cannot be reused merely because its process is alive."""

    state_path, state = _state(tmp_path)
    upstreams: list[FakeUpstream] = []

    async def factory(_state):
        upstream = FakeUpstream()
        upstreams.append(upstream)
        return upstream

    server = ComputerUseServer(
        state_path=state_path,
        status_reader=lambda: ComputerUseStatus("ready", None, state),
        upstream_factory=factory,
    )
    await server.call_tool(
        "get_window_state",
        {"session": "ses-a", "pid": 7, "window_id": 9},
    )
    upstreams[0].fail_transport = True
    failed = await server.call_tool("list_apps", {"session": "ses-a"})
    assert "upstream_unavailable" in failed["content"][0]["text"]
    assert upstreams[0].close_calls == 1
    assert not upstreams[0].alive

    upstreams[0].fail_transport = False
    recovered = await server.call_tool("list_apps", {"session": "ses-a"})
    assert not recovered.get("isError")
    assert len(upstreams) == 2
    stale = await server.call_tool(
        "click",
        {"session": "ses-a", "pid": 7, "window_id": 9, "x": 1, "y": 2},
    )
    assert "observe_first" in stale["content"][0]["text"]


@pytest.mark.asyncio
async def test_late_failure_from_old_proxy_preserves_new_proxy_observations(
    tmp_path: Path,
) -> None:
    """A late real call failure cannot invalidate a replacement it no longer owns."""

    state_path, first_state = _state(tmp_path)
    current = first_state
    upstreams: list[FakeUpstream] = []

    async def factory(_state):
        upstream = FakeUpstream()
        if not upstreams:
            upstream.block = asyncio.Event()
        upstreams.append(upstream)
        return upstream

    server = ComputerUseServer(
        state_path=state_path,
        status_reader=lambda: ComputerUseStatus("ready", None, current),
        upstream_factory=factory,
    )
    old_call = asyncio.create_task(
        server.call_tool("list_apps", {"session": "ses-a"})
    )
    await _wait_until(
        lambda: upstreams and upstreams[0].inflight_by_tool.get("list_apps")
    )
    old = upstreams[0]
    old.fail_after_unblock = True

    current = ComputerUseState(**{**first_state.__dict__, "generation": 2})
    observed = await server.call_tool(
        "get_window_state",
        {"session": "ses-b", "pid": 7, "window_id": 9},
    )
    assert not observed.get("isError")
    replacement = upstreams[1]

    assert old.block is not None
    old.block.set()
    failed = await old_call
    assert "upstream_unavailable" in failed["content"][0]["text"]

    assert server._upstream is replacement
    assert replacement.alive
    clicked = await server.call_tool(
        "click",
        {"session": "ses-b", "pid": 7, "window_id": 9, "x": 1, "y": 2},
    )
    assert not clicked.get("isError")


@pytest.mark.asyncio
async def test_new_server_process_requires_observation_again(tmp_path: Path) -> None:
    """Observation state is intentionally process-local and starts empty."""

    state_path, state = _state(tmp_path)
    first_upstream = FakeUpstream()
    first = ComputerUseServer(
        state_path=state_path,
        status_reader=lambda: ComputerUseStatus("ready", None, state),
        upstream_factory=lambda _state: asyncio.sleep(0, result=first_upstream),
    )
    await first.call_tool(
        "get_window_state",
        {"session": "ses-a", "pid": 7, "window_id": 9},
    )
    await first.call_tool("end_session", {"session": "ses-a"})

    second_upstream = FakeUpstream()
    second = ComputerUseServer(
        state_path=state_path,
        status_reader=lambda: ComputerUseStatus("ready", None, state),
        upstream_factory=lambda _state: asyncio.sleep(0, result=second_upstream),
    )
    result = await second.call_tool(
        "click",
        {"session": "ses-a", "pid": 7, "window_id": 9, "x": 1, "y": 2},
    )
    assert "observe_first" in result["content"][0]["text"]


@pytest.mark.asyncio
async def test_post_proxy_creation_revalidates_generation_before_forwarding(
    tmp_path: Path,
) -> None:
    """A proxy created from stale D is discarded before any user tool reaches it."""

    state_path, initial = _state(tmp_path)
    current = initial
    upstreams: list[FakeUpstream] = []

    def status_reader() -> ComputerUseStatus:
        return ComputerUseStatus("ready", None, current)

    async def factory(_state: ComputerUseState) -> FakeUpstream:
        nonlocal current
        upstream = FakeUpstream()
        upstreams.append(upstream)
        if len(upstreams) == 1:
            current = ComputerUseState(
                **{**initial.__dict__, "generation": initial.generation + 1}
            )
        return upstream

    server = ComputerUseServer(
        state_path=state_path,
        status_reader=status_reader,
        upstream_factory=factory,
    )

    result = await server.call_tool("list_apps", {"session": "ses-a"})

    assert not result.get("isError")
    assert len(upstreams) == 2
    assert upstreams[0].calls == []
    assert upstreams[0].close_calls == 1
    assert [params["name"] for _method, params in upstreams[1].calls] == [
        "start_session",
        "list_apps",
    ]


@pytest.mark.asyncio
async def test_admission_retries_generation_change_exactly_once(
    tmp_path: Path,
) -> None:
    """Two consecutive generation changes stop after one bounded retry."""

    state_path, current = _state(tmp_path)
    upstreams: list[FakeUpstream] = []

    def status_reader() -> ComputerUseStatus:
        return ComputerUseStatus("ready", None, current)

    async def factory(_state: ComputerUseState) -> FakeUpstream:
        nonlocal current
        upstream = FakeUpstream()
        upstreams.append(upstream)
        current = ComputerUseState(
            **{**current.__dict__, "generation": current.generation + 1}
        )
        return upstream

    server = ComputerUseServer(
        state_path=state_path,
        status_reader=status_reader,
        upstream_factory=factory,
    )

    result = await server.call_tool("list_apps", {"session": "ses-a"})

    assert result["isError"]
    assert "daemon_generation_changed" in result["content"][0]["text"]
    assert len(upstreams) == 2
    assert all(upstream.calls == [] for upstream in upstreams)
    assert all(upstream.close_calls == 1 for upstream in upstreams)


@pytest.mark.parametrize(
    ("arguments", "code"),
    [
        ({"target": {"kind": "desktop"}}, "window_target_required"),
        ({"target": {"kind": "window", "pid": 7}}, "window_target_required"),
        (
            {"target": {"kind": "window", "pid": 7, "window_id": 9, "display_id": 2}},
            "window_target_required",
        ),
        ({"target": "window"}, "window_target_required"),
        ({"scope": "desktop"}, "window_target_required"),
        ({"scope": "other"}, "window_target_required"),
        ({"scope": None}, "window_target_required"),
        ({"pid": 7}, "window_target_required"),
        ({"element_token": None}, "window_target_required"),
        ({"element_token": ""}, "window_target_required"),
        ({"pid": True, "window_id": 9}, "window_target_required"),
        ({"pid": 7, "window_id": True}, "window_target_required"),
        (
            {
                "target": {"kind": "desktop"},
                "delivery_mode": "foreground",
            },
            "window_target_required",
        ),
    ],
)
def test_input_rejects_non_window_and_unknown_target_shapes(
    arguments: dict[str, Any],
    code: str,
) -> None:
    """The macOS input boundary accepts only an exact window target."""

    with pytest.raises(ComputerServerError) as raised:
        _validate_input("click", arguments)
    assert raised.value.code == code


@pytest.mark.asyncio
async def test_observations_are_not_serialized_across_sessions(tmp_path: Path) -> None:
    """Read-only window observations can run concurrently."""

    state_path, state = _state(tmp_path)
    upstream = FakeUpstream()
    upstream.block = asyncio.Event()
    upstream.blocked_tools = {"get_window_state"}
    server = ComputerUseServer(
        state_path=state_path,
        status_reader=lambda: ComputerUseStatus("ready", None, state),
        upstream_factory=lambda _state: asyncio.sleep(0, result=upstream),
    )

    first = asyncio.create_task(
        server.call_tool(
            "get_window_state",
            {"session": "ses-a", "pid": 7, "window_id": 9},
        )
    )
    second = asyncio.create_task(
        server.call_tool(
            "get_window_state",
            {"session": "ses-b", "pid": 7, "window_id": 9},
        )
    )
    await _wait_until(lambda: upstream.max_inflight >= 2)
    assert upstream.max_inflight == 2
    upstream.block.set()
    assert not (await first).get("isError")
    assert not (await second).get("isError")


@pytest.mark.asyncio
async def test_target_lock_wait_revalidates_generation_before_dispatch(
    tmp_path: Path,
) -> None:
    """A daemon restart while waiting cannot send the waiting action to the old proxy."""

    state_path, initial = _state(tmp_path)
    current = initial
    upstreams: list[FakeUpstream] = []
    target_locks = _ObservedTargetLocks(wait_seconds=5.0)

    async def factory(_state: ComputerUseState) -> FakeUpstream:
        upstream = FakeUpstream()
        if not upstreams:
            upstream.block = asyncio.Event()
            upstream.blocked_tools = {"clipboard_write"}
        upstreams.append(upstream)
        return upstream

    server = ComputerUseServer(
        state_path=state_path,
        status_reader=lambda: ComputerUseStatus("ready", None, current),
        upstream_factory=factory,
        target_lock_manager=target_locks,
    )
    first = asyncio.create_task(
        server.call_tool(
            "clipboard_write",
            {"session": "ses-a", "text": "first"},
        )
    )
    await _wait_until(
        lambda: upstreams and upstreams[0].inflight_by_tool.get("clipboard_write")
    )
    second = asyncio.create_task(
        server.call_tool(
            "clipboard_write",
            {"session": "ses-b", "text": "second"},
        )
    )
    await _wait_until(lambda: target_locks.refusals)

    current = ComputerUseState(
        **{**initial.__dict__, "generation": initial.generation + 1}
    )
    old = upstreams[0]
    assert old.block is not None
    old.block.set()
    first_result = await first
    second_result = await second

    assert first_result.get("isError") is not True
    assert second_result.get("isError") is not True, second_result
    assert len(upstreams) == 2
    assert old.close_calls == 1
    old_actions = [
        params["arguments"]["text"]
        for _method, params in old.calls
        if params["name"] == "clipboard_write"
    ]
    new_actions = [
        params["arguments"]["text"]
        for _method, params in upstreams[1].calls
        if params["name"] == "clipboard_write"
    ]
    assert old_actions == ["first"]
    assert new_actions == ["second"]


@pytest.mark.asyncio
async def test_different_window_mutations_run_concurrently(tmp_path: Path) -> None:
    """Different window targets do not wait on one another."""

    state_path, state = _state(tmp_path)
    upstream = FakeUpstream()
    server = ComputerUseServer(
        state_path=state_path,
        status_reader=lambda: ComputerUseStatus("ready", None, state),
        upstream_factory=lambda _state: asyncio.sleep(0, result=upstream),
    )
    for session, window_id in (("ses-a", 9), ("ses-b", 10)):
        observed = await server.call_tool(
            "get_window_state",
            {"session": session, "pid": 7, "window_id": window_id},
        )
        assert not observed.get("isError")

    upstream.block = asyncio.Event()
    upstream.blocked_tools = {"click"}
    first = asyncio.create_task(
        server.call_tool(
            "click",
            {"session": "ses-a", "pid": 7, "window_id": 9, "x": 1, "y": 2},
        )
    )
    second = asyncio.create_task(
        server.call_tool(
            "click",
            {"session": "ses-b", "pid": 7, "window_id": 10, "x": 1, "y": 2},
        )
    )
    await _wait_until(lambda: upstream.max_inflight >= 2)
    assert upstream.max_inflight == 2
    upstream.block.set()
    assert not (await first).get("isError")
    assert not (await second).get("isError")


@pytest.mark.asyncio
async def test_same_window_lock_waits_then_releases_to_the_next_session(
) -> None:
    """A target lock waits for release, then admits the next operation."""

    manager = _ObservedTargetLocks(wait_seconds=5.0)
    arguments = {"pid": 7, "window_id": 9}
    first = await manager.acquire("click", arguments)
    second_task = asyncio.create_task(manager.acquire("click", arguments))
    await _wait_until(lambda: manager.refusals)
    assert not second_task.done()
    await first.__aexit__(None, None, None)
    second = await second_task
    await second.__aexit__(None, None, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("waiting_tool, action", [
    ("click", {"x": 3, "y": 4}),
    ("invoke_menu", {"path": ["File", "Save…"]}),
])
async def test_target_lock_timeout_returns_target_busy_without_dispatch(
    tmp_path: Path,
    macos_menu_host,
    waiting_tool,
    action,
) -> None:
    """A bounded lock wait returns a retryable, pre-dispatch error."""

    state_path, state = _state(tmp_path)
    upstream = FakeUpstream()
    upstream.block = asyncio.Event()
    upstream.blocked_tools = {"click"}
    server = ComputerUseServer(
        state_path=state_path,
        status_reader=lambda: ComputerUseStatus("ready", None, state),
        upstream_factory=lambda _state: asyncio.sleep(0, result=upstream),
        target_lock_manager=_TargetLockManager(wait_seconds=0.01),
    )
    for session in ("ses-a", "ses-b"):
        observed = await server.call_tool(
            "get_window_state",
            {"session": session, "pid": 7, "window_id": 9},
        )
        assert not observed.get("isError")

    first = asyncio.create_task(
        server.call_tool(
            "click",
            {"session": "ses-a", "pid": 7, "window_id": 9, "x": 1, "y": 2},
        )
    )
    await _wait_until(lambda: upstream.inflight_by_tool.get("click"))
    # Bounded: without the target lock this click would block on the upstream.
    second = await asyncio.wait_for(
        server.call_tool(
            waiting_tool,
            {"session": "ses-b", "pid": 7, "window_id": 9, **action},
        ),
        timeout=5,
    )
    payload = json.loads(second["content"][0]["text"])
    assert payload["code"] == "target_busy"
    assert payload["dispatched"] is False
    assert sum(params["name"] == "click" for _method, params in upstream.calls) == 1
    if waiting_tool == "invoke_menu":
        assert not any(params["name"] == waiting_tool for _method, params in upstream.calls)
    upstream.block.set()
    assert not (await first).get("isError")
    next_result = await server.call_tool(
        waiting_tool, {"session": "ses-b", "pid": 7, "window_id": 9, **action},
    )
    assert not next_result.get("isError")


@pytest.mark.asyncio
async def test_force_quit_conflicts_with_window_lock_for_same_pid(
    tmp_path: Path,
) -> None:
    """Killing a process waits behind every mutation lock for its windows."""

    state_path, state = _state(tmp_path)
    upstream = FakeUpstream()
    upstream.block = asyncio.Event()
    upstream.blocked_tools = {"click"}
    server = ComputerUseServer(
        state_path=state_path,
        status_reader=lambda: ComputerUseStatus("ready", None, state),
        upstream_factory=lambda _state: asyncio.sleep(0, result=upstream),
        target_lock_manager=_TargetLockManager(wait_seconds=0.01),
    )
    for session in ("ses-a", "ses-b"):
        observed = await server.call_tool(
            "get_window_state",
            {"session": session, "pid": 7, "window_id": 9},
        )
        assert not observed.get("isError")

    click = asyncio.create_task(
        server.call_tool(
            "click",
            {"session": "ses-a", "pid": 7, "window_id": 9, "x": 1, "y": 2},
        )
    )
    await _wait_until(lambda: upstream.inflight_by_tool.get("click"))
    killed = await server.call_tool("kill_app", {"session": "ses-b", "pid": 7})
    payload = json.loads(killed["content"][0]["text"])
    assert payload["code"] == "target_busy"
    assert payload["dispatched"] is False
    assert not any(params["name"] == "kill_app" for _method, params in upstream.calls)
    upstream.block.set()
    assert not (await click).get("isError")


@pytest.mark.asyncio
async def test_clipboard_writes_are_serialized(tmp_path: Path) -> None:
    """Clipboard writes share one target lock across sessions."""

    state_path, state = _state(tmp_path)
    upstream = FakeUpstream()
    upstream.block = asyncio.Event()
    upstream.blocked_tools = {"clipboard_write"}
    target_locks = _ObservedTargetLocks()
    server = ComputerUseServer(
        state_path=state_path,
        status_reader=lambda: ComputerUseStatus("ready", None, state),
        upstream_factory=lambda _state: asyncio.sleep(0, result=upstream),
        target_lock_manager=target_locks,
    )
    first = asyncio.create_task(
        server.call_tool(
            "clipboard_write",
            {"session": "ses-a", "text": "first"},
        )
    )
    await _wait_until(lambda: upstream.inflight_by_tool.get("clipboard_write"))
    second = asyncio.create_task(
        server.call_tool(
            "clipboard_write",
            {"session": "ses-b", "text": "second"},
        )
    )
    await _wait_until(lambda: target_locks.refusals)
    assert sum(
        params["name"] == "clipboard_write"
        for _method, params in upstream.calls
    ) == 1
    upstream.block.set()
    assert not (await first).get("isError")
    assert not (await second).get("isError")
    assert upstream.max_inflight_by_tool["clipboard_write"] == 1


def test_legacy_lease_files_are_removed_on_server_start(tmp_path: Path) -> None:
    """Released lease artifacts are ignored and cleaned up best-effort."""

    state_path, _state_value = _state(tmp_path)
    (tmp_path / "computer-lease.json").write_text(
        '{"holder":"old-session","epoch":4}',
        encoding="utf-8",
    )
    (tmp_path / "computer-lease.lock").write_bytes(b"legacy")

    ComputerUseServer(state_path=state_path)

    assert not (tmp_path / "computer-lease.json").exists()
    assert not (tmp_path / "computer-lease.lock").exists()


@pytest.mark.asyncio
async def test_action_after_other_session_action_uses_driver_stale_token_result(
    tmp_path: Path,
) -> None:
    """The driver, rather than the Controller, rejects a token stale after another action."""

    state_path, state = _state(tmp_path)
    upstream = FakeUpstream()
    target_locks = _ObservedTargetLocks()
    server = ComputerUseServer(
        state_path=state_path,
        status_reader=lambda: ComputerUseStatus("ready", None, state),
        upstream_factory=lambda _state: asyncio.sleep(0, result=upstream),
        target_lock_manager=target_locks,
    )
    for session in ("ses-a", "ses-b"):
        observed = await server.call_tool(
            "get_window_state",
            {"session": session, "pid": 7, "window_id": 9},
        )
        assert not observed.get("isError")
        if session == "ses-a":
            token_a = observed["structuredContent"]["elements"][0]["element_token"]
        else:
            token_b = observed["structuredContent"]["elements"][0]["element_token"]

    upstream.block = asyncio.Event()
    upstream.blocked_tools = {"click"}
    upstream.stale_element_tokens.add(token_b)
    first_task = asyncio.create_task(
        server.call_tool(
            "click",
            {
                "session": "ses-a",
                "pid": 7,
                "window_id": 9,
                "element_token": token_a,
                "x": 1,
                "y": 2,
            },
        )
    )
    await _wait_until(lambda: upstream.inflight_by_tool.get("click"))
    stale_task = asyncio.create_task(
        server.call_tool(
            "click",
            {
                "session": "ses-b",
                "pid": 7,
                "window_id": 9,
                "element_token": token_b,
                "x": 3,
                "y": 4,
            },
        )
    )
    await _wait_until(lambda: target_locks.refusals)
    upstream.block.set()
    first = await first_task
    stale = await stale_task
    assert not first.get("isError")
    payload = json.loads(stale["content"][0]["text"])
    assert payload["code"] == "stale_element_token"
    assert payload["dispatched"] is False
    assert sum(
        params["name"] == "click"
        for _method, params in upstream.calls
    ) == 2


@pytest.mark.asyncio
async def test_upstream_eof_before_request_registration_fails_promptly() -> None:
    """A completed reader is never treated as a live transport."""

    upstream = JsonRpcUpstream(_TransportProcess(_EofStream()))  # type: ignore[arg-type]
    await asyncio.sleep(0)

    assert not upstream.alive
    with pytest.raises(UpstreamUnavailable, match="reader"):
        await upstream.request("tools/call", {"name": "list_apps"})

    await upstream.close()


@pytest.mark.asyncio
async def test_upstream_request_has_a_bounded_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A silent but live child cannot hold a target lock indefinitely."""

    monkeypatch.setattr(
        "core.computer_server._UPSTREAM_REQUEST_TIMEOUT_SECONDS",
        0.01,
    )
    upstream = JsonRpcUpstream(  # type: ignore[arg-type]
        _TransportProcess(_BlockedStream())
    )

    with pytest.raises(UpstreamUnavailable, match="180 second"):
        await upstream.request("tools/call", {"name": "list_apps"})

    await upstream.close()


@pytest.mark.asyncio
async def test_upstream_request_deadline_covers_a_blocked_drain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The request bound starts before writing bytes to a stalled child."""

    monkeypatch.setattr(
        "core.computer_server._UPSTREAM_REQUEST_TIMEOUT_SECONDS",
        0.01,
    )
    stdin = _BlockingStdin()
    upstream = JsonRpcUpstream(  # type: ignore[arg-type]
        _TransportProcess(_BlockedStream(), stdin=stdin)
    )

    with pytest.raises(UpstreamUnavailable, match="180 second"):
        await upstream.request("tools/call", {"name": "list_apps"})

    assert len(stdin.writes) == 1
    assert upstream._pending == {}
    await upstream.close()


@pytest.mark.asyncio
async def test_upstream_request_deadline_covers_queued_writers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every caller waiting for the shared write lock has its own full deadline."""

    monkeypatch.setattr(
        "core.computer_server._UPSTREAM_REQUEST_TIMEOUT_SECONDS",
        0.02,
    )
    stdin = _BlockingStdin()
    upstream = JsonRpcUpstream(  # type: ignore[arg-type]
        _TransportProcess(_BlockedStream(), stdin=stdin)
    )

    loop = asyncio.get_running_loop()
    first_started = loop.time()
    first = asyncio.create_task(
        upstream.request("tools/call", {"name": "list_apps"})
    )
    await _wait_until(lambda: stdin.writes)
    assert len(stdin.writes) == 1
    second_started = loop.time()
    second = asyncio.create_task(
        upstream.request("tools/call", {"name": "list_windows"})
    )

    results = await asyncio.wait_for(
        asyncio.gather(first, second, return_exceptions=True),
        timeout=0.2,
    )

    assert all(
        isinstance(result, UpstreamUnavailable)
        and "180 second" in str(result)
        for result in results
    )
    finished = loop.time()
    assert finished - first_started < 0.2
    assert finished - second_started < 0.2
    assert 1 <= len(stdin.writes) <= 2
    assert upstream._pending == {}
    await upstream.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("platform_name", ["posix", "nt"])
async def test_proxy_command_disables_telemetry_updates_and_window_timeout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    platform_name: str,
) -> None:
    """Every proxy child receives the fixed embedded environment contract."""

    _state_path, state = _state(tmp_path)
    captured: dict[str, Any] = {}

    class FakeStream:
        async def readline(self) -> bytes:
            return b""

    class FakeStdin:
        def close(self) -> None:
            return None

        async def wait_closed(self) -> None:
            return None

    class FakeProcess:
        returncode = None
        stdin = FakeStdin()
        stdout = FakeStream()
        stderr = FakeStream()

        async def wait(self) -> int:
            self.returncode = 0
            return 0

        def kill(self) -> None:
            self.returncode = -9

    async def fake_exec(*args: Any, **kwargs: Any) -> FakeProcess:
        captured["args"] = args
        captured["kwargs"] = kwargs
        return FakeProcess()

    async def fake_request(
        self: JsonRpcUpstream,
        method: str,
        params: Mapping[str, Any],
    ) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": 1, "result": {}}

    async def fake_notify(
        self: JsonRpcUpstream,
        method: str,
        params: Mapping[str, Any],
    ) -> None:
        return None

    import os
    from types import SimpleNamespace
    import core.computer_server as server_module

    monkeypatch.setattr(server_module, "os", SimpleNamespace(name=platform_name, environ=os.environ))
    monkeypatch.setenv("SystemRoot", r"C:\WindowsFixture")
    monkeypatch.setenv("CUA_DRIVER_WINDOW_CHANGE_TIMEOUT_MS", "1")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "provider-secret-sentinel")
    monkeypatch.setenv("AVIBE_CALLER_AUTHORIZATION", "caller-secret-sentinel")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(JsonRpcUpstream, "request", fake_request)
    monkeypatch.setattr(JsonRpcUpstream, "notify", fake_notify)

    upstream = await JsonRpcUpstream.start(state)
    env = captured["kwargs"]["env"]
    if platform_name == "nt":
        assert captured["kwargs"]["creationflags"] == 0x08000000
        assert env["SystemRoot"] == r"C:\WindowsFixture"
        assert "PATH" not in env
    else:
        assert "creationflags" not in captured["kwargs"]
    assert captured["args"] == (
        state.proxy_executable,
        "mcp",
        "--embedded",
        "--socket",
        state.socket_path,
        "--host-bundle-id",
        state.host_bundle_id,
    )
    assert env["CUA_DRIVER_EMBEDDED"] == "1"
    assert env["CUA_DRIVER_RS_TELEMETRY_ENABLED"] == "0"
    assert env["CUA_DRIVER_RS_UPDATE_CHECK"] == "0"
    assert "CUA_DRIVER_WINDOW_CHANGE_TIMEOUT_MS" not in env
    assert "ANTHROPIC_API_KEY" not in env
    assert "AVIBE_CALLER_AUTHORIZATION" not in env
    assert set(env).issubset(
        ({"SystemRoot", "WINDIR", "USERPROFILE", "APPDATA", "LOCALAPPDATA"} if platform_name == "nt" else set()) | {
            "CUA_DRIVER_EMBEDDED",
            "CUA_DRIVER_RS_TELEMETRY_ENABLED",
            "CUA_DRIVER_RS_UPDATE_CHECK",
            "HOME",
            "LANG",
            "LC_ALL",
            "LC_CTYPE",
            "PATH",
            "TEMP",
            "TMP",
            "TMPDIR",
        }
    )
    await upstream.close()


@pytest.mark.parametrize("code", [
    "app_dialog_unresolved", "off_space_or_ax_unresolved",
])
@pytest.mark.parametrize("nested", [False, True])
def test_ownership_refusal_preserves_driver_evidence(code, nested):
    """CU-TRANSPORT-01: normalize driver envelopes without losing diagnostics."""
    refusal = {
        "code": code,
        "reason": "current-space AX ownership unresolved",
        "diagnostics": {"ax_windows": {"status": "empty", "count": 0}},
    }
    effect = "refused"
    envelope = {"effect": effect, "pid": 41, "window_id": 9}
    envelope.update({"refusal": refusal} if nested else refusal)
    result = _fold_tool_result({"result": {
        "isError": True,
        "structuredContent": envelope,
        "content": [{"type": "text", "text": "Raw driver diagnostic"}],
    }}, tool_name="click")
    payload = result["structuredContent"]
    assert payload["code"] == code
    assert payload["params"]["pid"] == 41
    assert payload["params"]["window_id"] == 9
    assert payload["params"]["effect"] == effect
    evidence = payload["params"]["refusal"] if nested else payload["params"]
    assert evidence["reason"] == refusal["reason"]
    assert evidence["diagnostics"] == refusal["diagnostics"]
    if code != "off_space_or_ax_unresolved":
        assert payload["detail"] == (
            "Computer Use cannot confirm why this window is unavailable or whether input would reach it. Check the window manually, then observe it again."
        )
        assert payload["params"]["driver_detail"] == refusal["reason"]
    else:
        assert payload["detail"] == refusal["reason"]
    # A diagnostic code alone cannot assert that no actuator ran.
    assert "dispatched" not in payload
    assert json.loads(result["content"][0]["text"]) == payload


@pytest.mark.parametrize("kind, owner", [
    ("system_privacy", "macOS privacy dialog"),
    ("credential", "macOS credential dialog"),
    ("unknown", "Unclassified dialog"),
    ("app_dialog", "Fixture"),
])
def test_positive_dialog_diagnostic_is_content_free(kind, owner):
    raw = {"owner": "Fixture" if kind == "app_dialog" else "private owner", "kind": kind,
           "next_action": "human_action_required", "title": "private title",
           "buttons": ["private label"], "screenshot": "private image", "element_token": "private token"}
    observation = {"pid": 41, "window_id": 9, "elements": [{"element_token": "private token"}],
                   "capture_id": "private capture", "blocked_by_dialog": raw}
    result = _fold_tool_result({"result": {"content": [{"type": "image", "data": "private image"}],
                              "structuredContent": observation}}, tool_name="get_window_state")
    payload = result["structuredContent"]
    assert payload["observation_only"] is True
    assert payload["elements"] == []
    assert payload["blocked_by_dialog"] == {"owner": owner, "kind": kind, "title": None,
        "buttons": None, "screenshot": None, "next_action": "human_action_required"}
    assert "private" not in json.dumps(result)
    assert "capture_id" not in payload
    assert all(item["type"] != "image" for item in result["content"])

    refused = _fold_tool_result({"result": {"isError": True, "structuredContent": {
        "code": "app_dialog_unresolved", "effect": "refused", "blocked_by_dialog": raw},
        "content": []}}, tool_name="click")
    assert refused["structuredContent"]["params"]["blocked_by_dialog"] == payload["blocked_by_dialog"]
    assert refused["structuredContent"]["code"] == "app_dialog_unresolved"
    assert "dispatched" not in refused["structuredContent"]
    assert "private" not in json.dumps(refused)


@pytest.mark.asyncio
async def test_blocked_observation_retires_previous_input_admission(tmp_path):
    server, upstream = _window_handle_server(tmp_path)
    target = {"session": "ses-script", "pid": 41, "window_id": 9}
    await server.call_tool("get_window_state", target)
    upstream.observation_override = {"blocked_by_dialog": {
        "owner": "Fixture", "kind": "app_dialog", "next_action": "human_action_required"}}
    blocked = await server.call_tool("get_window_state", target)
    assert blocked["structuredContent"]["observation_only"] is True
    assert blocked["structuredContent"]["elements"] == []
    for address in ({"element_token": "s1:2"}, {"x": 10, "y": 10}):
        result = await server.call_tool("click", {**target, **address})
        assert result["structuredContent"]["code"] == "observe_first"
        assert result["structuredContent"]["dispatched"] is False
    assert all(call[1]["name"] != "click" for call in upstream.calls)
    await server.close()


@pytest.mark.parametrize("tool", ["click", "invoke_menu"])
def test_ownership_refusal_diagnostics_remain_redacted(tool):
    result = _fold_tool_result({"result": {
        "isError": True,
        "structuredContent": {
            "refusal": {
                "code": "app_dialog_unresolved",
                "reason": "api_key=supersecretvalue123456\nAX lookup failed",
                "diagnostics": {"errors": ["api_key=supersecretvalue123456"]},
            },
            "execution": {"native_error": "api_key=supersecretvalue123456"},
            "restoration": {"errors": ["api_key=supersecretvalue123456"]},
            "params": {"diagnostics": {"error": "api_key=supersecretvalue123456"}} if tool == "invoke_menu" else {},
        },
    }}, tool_name=tool)
    serialized = json.dumps(result)
    assert "supersecretvalue123456" not in serialized
    assert "[redacted]" in serialized
    payload = result["structuredContent"]
    if tool == "invoke_menu":
        assert "[redacted]" in payload["params"]["execution"]["native_error"]
        assert "[redacted]" in payload["params"]["restoration"]["errors"][0]
        assert "[redacted]" in payload["params"]["diagnostics"]["error"]
        assert "dispatched" not in payload
        assert "effect" not in payload["params"]


@pytest.mark.asyncio
async def test_invoke_menu_requires_exact_observed_window_in_this_session(tmp_path, macos_menu_host):
    """The new command must enter the existing observation and session owner."""
    server, upstream = _window_handle_server(tmp_path)
    arguments = {"session": "ses-menu", "pid": 41, "window_id": 9, "path": ["File", "Save…"]}
    missing_session = await server.call_tool("invoke_menu", {**arguments, "session": ""})
    assert missing_session["structuredContent"]["code"] == "session_required"
    invalid_window = await server.call_tool("invoke_menu", {**arguments, "window_id": 0})
    assert invalid_window["structuredContent"]["code"] == "window_target_required"
    assert invalid_window["structuredContent"]["dispatched"] is False
    assert upstream.calls == []
    first = await server.call_tool("invoke_menu", arguments, handle_descriptor=_MAIL_WINDOW_DESCRIPTOR)
    assert first["structuredContent"]["code"] == "observe_first"
    assert first["structuredContent"]["dispatched"] is False
    for observation in (
        {"session": "another-session", "pid": 41, "window_id": 9},
        {"session": "ses-menu", "pid": 41, "window_id": 10},
        {"session": "ses-menu", "pid": 42, "window_id": 9},
    ):
        await server.call_tool("get_window_state", observation)
        result = await server.call_tool("invoke_menu", arguments)
        assert result["structuredContent"]["code"] == "observe_first"
    assert not any(p["name"] == "invoke_menu" for _, p in upstream.calls)
    await server.call_tool("get_window_state", {"session": "ses-menu", "pid": 41, "window_id": 9})
    result = await server.call_tool("invoke_menu", arguments, handle_descriptor=_MAIL_WINDOW_DESCRIPTOR)
    assert not result.get("isError"), result
    assert [p["arguments"] for _, p in upstream.calls if p["name"] == "invoke_menu"] == [arguments]


@pytest.mark.asyncio
@pytest.mark.parametrize("changed_target", [{"pid": 42}, {"window_id": 10}])
async def test_invoke_menu_descriptor_mismatch_is_rejected_before_io(tmp_path, macos_menu_host, changed_target):
    server, upstream = _window_handle_server(tmp_path)
    result = await server.call_tool(
        "invoke_menu",
        {"session": "ses-menu", "pid": 41, "window_id": 9, "path": ["File"], **changed_target},
        handle_descriptor=_MAIL_WINDOW_DESCRIPTOR,
    )
    assert result["structuredContent"]["code"] == "invalid_computer_script_descriptor"
    assert result["structuredContent"]["dispatched"] is False
    assert upstream.calls == []


@pytest.mark.asyncio
async def test_invoke_menu_closed_handle_is_checked_before_command(tmp_path, macos_menu_host):
    server, upstream = _window_handle_server(tmp_path)
    arguments = {"session": "ses-menu", "pid": 41, "window_id": 9}
    await server.call_tool("get_window_state", arguments, handle_descriptor=_MAIL_WINDOW_DESCRIPTOR)
    upstream.window_open = False
    upstream.calls.clear()
    result = await server.call_tool(
        "invoke_menu", {**arguments, "path": ["File", "Save…"]},
        handle_descriptor=_MAIL_WINDOW_DESCRIPTOR,
    )
    assert result["structuredContent"]["code"] == "stale_window_handle"
    assert result["structuredContent"]["dispatched"] is False
    assert [p["name"] for _, p in upstream.calls] == ["list_windows"]


@pytest.mark.parametrize("arguments", [
    {"path": ["File"]},
    {"pid": 41, "path": ["File"]},
    {"window_id": 9, "path": ["File"]},
    {"pid": 41, "window_id": 0, "path": ["File"]},
    {"element_token": "s1:2", "path": ["File"]},
    {"target": {"kind": "window", "pid": 41, "window_id": 9}, "path": ["File"]},
    {"pid": 41, "window_id": 9, "element_token": "another-window-token", "path": ["File"]},
    {"pid": 41, "window_id": 9, "target": {"kind": "window", "pid": 42, "window_id": 10}, "path": ["File"]},
])
def test_invoke_menu_cannot_substitute_token_or_nested_target_for_exact_input(arguments):
    with pytest.raises(ComputerServerError, match="pid and window_id"):
        _validate_input("invoke_menu", arguments)


@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("dispatched", [None, False])
def test_invoke_menu_folding_preserves_level_choices_execution_and_restoration(nested, dispatched):
    diagnostics = {
        "reason": "path_not_found", "failing_depth": 1, "available_titles": ["Open…", "Save…"],
        "list_complete": False, "native_error": "AX error -25200",
    }
    refusal = {"code": "menu_path_unavailable", "message": "native failure"}
    execution = {
        "preparation_attempts": 1, "navigation_attempts": 1, "navigation_accepted": 1,
        "final_command_attempts": 0, "final_command_accepted": 0,
    }
    restoration = {
        "prior_pid": 50, "prior_window_id": 12, "exact_window_attempted": True,
        "exact_window_ready": False, "exact_window_error": "AX restore failed",
        "app_activation_attempted": True, "app_activation_accepted": False, "app_activation_error": None,
    }
    envelope = {
        "status": "refused", "execution": execution,
        "restoration": restoration, "diagnostics": diagnostics,
    }
    envelope.update({"refusal": refusal} if nested else refusal)
    if dispatched is False:
        envelope["dispatched"] = False
    result = _fold_tool_result({"result": {
        "isError": True, "structuredContent": envelope, "content": [],
    }}, tool_name="invoke_menu")
    payload = result["structuredContent"]
    assert payload["code"] == "menu_path_unavailable"
    assert payload["detail"] == "native failure"
    params = payload["params"]
    assert params["execution"] == execution
    assert params["restoration"] == restoration
    assert params["status"] == "refused"
    assert "effect" not in params
    assert params["diagnostics"] == diagnostics
    assert ("dispatched" in payload) is (dispatched is False)
    assert json.loads(result["content"][0]["text"]) == payload


@pytest.mark.asyncio
async def test_released_runtime_cannot_pin_a_provisional_pair_while_the_shell_settles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A released rc Runtime builds and caches its server from whatever pair is published.

    While the shell settles an unmarked Runtime's version it publishes the
    session-display-v1 pair, which no released Runtime approves: construction
    fails (released Controllers then answer 503 and cache nothing), and the
    next call after settlement loads the selected menu pair.
    """
    from core import computer_server
    from core.computer_use import COMPUTER_USE_MACOS_TOOL_NAMES, COMPUTER_USE_TOOL_NAMES

    released_rc = {
        "3fe24ebf57c56f778e91cdba2ec77d4c3882e68477acb4919c6d3a25374eba97": frozenset(COMPUTER_USE_MACOS_TOOL_NAMES),
        "45e30d82b6744d334029fae30b350a9e611fe5fe6f90b403126f6a4d819dc456": frozenset(COMPUTER_USE_TOOL_NAMES),
    }
    monkeypatch.setattr(computer_server, "COMPUTER_USE_APPROVED_TOOL_SNAPSHOTS", released_rc)
    pending_dir, settled_dir = tmp_path / "pending", tmp_path / "settled"
    pending_dir.mkdir()
    settled_dir.mkdir()
    pending_path, _ = _state(pending_dir, snapshot_source=Path("desktop/cua-driver/tools-v0.31.0.json"))
    with pytest.raises(RuntimeError, match="not approved"):
        ComputerUseServer(state_path=pending_path)
    settled_path, _ = _state(settled_dir, snapshot_source=Path("desktop/cua-driver/menu/tools-v0.31.0.json"))
    assert {tool["name"] for tool in await ComputerUseServer(state_path=settled_path).tools()} == set(
        COMPUTER_USE_MACOS_TOOL_NAMES
    )


_LEGACY_SESSION_FIELDS = frozenset({
    "desktop_capture_authorized",
    "desktop_unlocked",
    "capture_scope",
    "effective_scope",
    "escalation_reason",
    "escalation_detail",
})


@pytest.mark.asyncio
async def test_observe_session_macos_reports_single_truth_without_driver_escalation_fields(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    macos_menu_host,
) -> None:
    state_path, state = _state(
        tmp_path,
        snapshot_source=Path("desktop/cua-driver/desktop-control/tools-v0.31.0.json"),
    )
    upstream = FakeUpstream()
    current_status = ComputerUseStatus("ready", None, state)
    switch_on = True
    console = "unlocked"
    monkeypatch.setattr(computer_server, "desktop_control_enabled", lambda: switch_on)
    monkeypatch.setattr(computer_server, "desktop_control_disabled_reason", lambda: "full_desktop_switch")
    monkeypatch.setattr(computer_server, "macos_console_state", lambda: console)

    server = ComputerUseServer(
        state_path=state_path,
        status_reader=lambda: current_status,
        upstream_factory=lambda _state: asyncio.sleep(0, result=upstream),
    )

    # 1. Fully ready: switch ON, both macOS TCC grants passing, console unlocked.
    ready = await server.call_tool("get_session_state", {"session": "ses-mac"})
    assert ready.get("isError") is not True
    sc = ready["structuredContent"]
    assert sc == {
        "session": "ses-mac",
        "platform": "macos",
        "computer_use": "ready",
        "window_control_available": True,
        "whole_desktop_available": True,
        "whole_desktop_observe_available": True,
        "whole_desktop_input_available": True,
        "whole_desktop_switch": "on",
        "screen_unlocked": True,
        "permissions": {"accessibility": True, "screen_recording": True},
        "missing": [],
    }
    assert _LEGACY_SESSION_FIELDS.isdisjoint(sc)
    assert "available now" in ready["content"][0]["text"]
    assert [p["name"] for _, p in upstream.calls] == ["health_report"]

    # 2. Switch OFF while ready: window control still available, whole desktop blocked only by switch.
    switch_on = False
    off_switch = await server.call_tool("get_session_state", {"session": "ses-mac"})
    sc = off_switch["structuredContent"]
    assert sc["window_control_available"] is True
    assert sc["whole_desktop_available"] is False
    assert sc["whole_desktop_switch"] == "off"
    assert sc["permissions"] == {"accessibility": True, "screen_recording": True}
    assert sc["missing"] == ["full_desktop_switch"]
    assert _LEGACY_SESSION_FIELDS.isdisjoint(sc)

    # 3. Live driver health_report shows Screen Recording revoked (neither observe nor input).
    switch_on = True
    upstream.tcc_screen_recording = "fail"
    revoked_sr = await server.call_tool("get_session_state", {"session": "ses-mac"})
    sc = revoked_sr["structuredContent"]
    assert sc["window_control_available"] is False
    assert sc["whole_desktop_available"] is False
    assert sc["whole_desktop_observe_available"] is False
    assert sc["whole_desktop_input_available"] is False
    assert sc["permissions"] == {"accessibility": True, "screen_recording": False}
    assert sc["missing"] == ["screen_recording"]

    # 3b. Live driver health_report shows Accessibility revoked while Screen Recording stays granted:
    # viewing still works, but input/control does not; full readiness is False and Screen Recording is not blamed.
    upstream.tcc_screen_recording = "pass"
    upstream.tcc_accessibility = "fail"
    revoked_ax = await server.call_tool("get_session_state", {"session": "ses-mac"})
    sc = revoked_ax["structuredContent"]
    assert sc["window_control_available"] is False
    assert sc["whole_desktop_available"] is False
    assert sc["whole_desktop_observe_available"] is True
    assert sc["whole_desktop_input_available"] is False
    assert sc["permissions"] == {"accessibility": False, "screen_recording": True}
    assert sc["missing"] == ["accessibility"]
    assert "observation is available, but desktop input is not available" in revoked_ax["content"][0]["text"]

    # 4. Screen locked on macOS blocks both observe session AND real whole-desktop calls.
    upstream.tcc_accessibility = "pass"
    upstream.tcc_screen_recording = "pass"
    console = "locked"
    locked = await server.call_tool("get_session_state", {"session": "ses-mac"})
    sc = locked["structuredContent"]
    assert sc["screen_unlocked"] is False
    assert sc["window_control_available"] is False
    assert sc["whole_desktop_available"] is False
    assert sc["missing"] == ["screen_locked"]
    locked_observe = await server.call_tool("get_avibe_desktop_state", {"session": "ses-mac"})
    assert locked_observe["isError"] is True
    assert locked_observe["structuredContent"]["code"] == "desktop_unavailable"

    # 5. Computer Use off or needs_permission reports exact missing item without false permissions.
    console = "unlocked"
    upstream_calls_before = len(upstream.calls)
    current_status = ComputerUseStatus("off", "toggle_off", state)
    turned_off = await server.call_tool("get_session_state", {"session": "ses-mac"})
    sc = turned_off["structuredContent"]
    assert sc["computer_use"] == "off"
    assert sc["window_control_available"] is False
    assert sc["whole_desktop_available"] is False
    assert sc["permissions"] == {"accessibility": None, "screen_recording": None}
    assert sc["missing"] == ["computer_use_switch"]
    assert len(upstream.calls) == upstream_calls_before

    current_status = ComputerUseStatus("needs_permission", "accessibility", state)
    needs_ax = await server.call_tool("get_session_state", {"session": "ses-mac"})
    sc = needs_ax["structuredContent"]
    assert sc["permissions"] == {"accessibility": False, "screen_recording": None}
    assert sc["missing"] == ["accessibility"]

    current_status = ComputerUseStatus("needs_permission", "screen_recording", state)
    needs_sr = await server.call_tool("get_session_state", {"session": "ses-mac"})
    sc = needs_sr["structuredContent"]
    assert sc["permissions"] == {"accessibility": True, "screen_recording": False}
    assert sc["missing"] == ["screen_recording"]


@pytest.mark.asyncio
async def test_observe_session_windows_omits_permissions_and_reports_lock_elevation_and_switch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(computer_server, "_windows_host", lambda: True)
    state_path, state = _state(
        tmp_path,
        snapshot_source=Path("desktop/cua-driver/desktop-control/tools-windows-v0.31.0.json"),
    )
    upstream = FakeUpstream()
    current_status = ComputerUseStatus("ready", None, state)
    switch_on = True
    monkeypatch.setattr(computer_server, "desktop_control_enabled", lambda: switch_on)
    monkeypatch.setattr(computer_server, "desktop_control_disabled_reason", lambda: "full_desktop_switch")
    monkeypatch.setattr(computer_server, "windows_console_state", lambda: "unlocked")

    server = ComputerUseServer(
        state_path=state_path,
        status_reader=lambda: current_status,
        upstream_factory=lambda _state: asyncio.sleep(0, result=upstream),
    )

    # 1. Windows ready + switch ON: available now, no permissions object, no upstream call needed.
    ready = await server.call_tool("get_session_state", {"session": "ses-win"})
    sc = ready["structuredContent"]
    assert sc == {
        "session": "ses-win",
        "platform": "windows",
        "computer_use": "ready",
        "window_control_available": True,
        "whole_desktop_available": True,
        "whole_desktop_observe_available": True,
        "whole_desktop_input_available": True,
        "whole_desktop_switch": "on",
        "screen_unlocked": True,
        "missing": [],
    }
    assert "permissions" not in sc
    assert _LEGACY_SESSION_FIELDS.isdisjoint(sc)
    assert upstream.calls == []

    # 2. Switch OFF.
    switch_on = False
    off_switch = await server.call_tool("get_session_state", {"session": "ses-win"})
    sc = off_switch["structuredContent"]
    assert sc["window_control_available"] is True
    assert sc["whole_desktop_available"] is False
    assert sc["missing"] == ["full_desktop_switch"]

    # 3. Windows session locked / disconnected / elevated runtime.
    switch_on = True
    for reason, expected_missing, expected_unlocked in (
        ("session_locked", ["screen_locked"], False),
        ("session_unavailable", ["desktop_unavailable"], False),
        ("elevated_runtime", ["administrator_runtime_refused"], None),
    ):
        current_status = ComputerUseStatus("unavailable", reason, state)
        result = await server.call_tool("get_session_state", {"session": "ses-win"})
        sc = result["structuredContent"]
        assert "permissions" not in sc
        assert sc["window_control_available"] is False
        assert sc["whole_desktop_available"] is False
        assert sc["screen_unlocked"] is expected_unlocked
        assert sc["missing"] == expected_missing

    # 4. Windows starting/error with lock/elevation reason must not duplicate the blocker.
    for status_name in ("starting", "error"):
        current_status = ComputerUseStatus(status_name, "session_locked", state)
        result = await server.call_tool("get_session_state", {"session": "ses-win"})
        sc = result["structuredContent"]
        assert "session_locked" not in sc["missing"]
        assert "screen_locked" in sc["missing"]
        if status_name == "starting":
            assert "starting" in sc["missing"]
            assert "still starting" in result["content"][0]["text"]


@pytest.mark.asyncio
async def test_observe_session_never_renders_bare_internal_reason_codes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    macos_menu_host,
) -> None:
    from core.computer_cli import _COMPUTER_REASON_I18N_KEYS

    state_path, state = _state(
        tmp_path,
        snapshot_source=Path("desktop/cua-driver/desktop-control/tools-v0.31.0.json"),
    )
    monkeypatch.setattr(computer_server, "desktop_control_enabled", lambda: True)
    monkeypatch.setattr(computer_server, "macos_console_state", lambda: "unlocked")

    all_reasons = sorted({
        *_COMPUTER_REASON_I18N_KEYS,
        "state_unverified",
        "lock_unverified",
        "pipe_unverified",
        "unknown_future_fault",
    })
    for reason in all_reasons:
        status_kind = (
            "needs_permission"
            if reason in {"accessibility", "screen_recording"}
            else "needs_runtime"
            if reason in {"runtime_unavailable", "desktop_runtime_unavailable", "runtime_too_old"}
            else "off"
            if reason in {"never_enabled", "toggle_off"}
            else "error"
        )
        server = ComputerUseServer(
            state_path=state_path,
            status_reader=lambda s=status_kind, r=reason: ComputerUseStatus(s, r, state),
            upstream_factory=lambda _state: asyncio.sleep(0, result=FakeUpstream()),
        )
        result = await server.call_tool("get_session_state", {"session": "ses-reasons"})
        summary = result["content"][0]["text"]
        assert f"Blocked by: {reason}." not in summary, f"bare code leaked for {reason}: {summary}"
        if reason in {"ax_capability", "capture_failed", "unknown_future_fault"}:
            assert "not a missing permission" in summary or "not a permission finding" in summary
