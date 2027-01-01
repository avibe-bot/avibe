"""Managed file selection against an approved synthetic driver on test-owned state."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
import errno
import hashlib
import json
import os
from pathlib import Path
import select
import stat
import subprocess
import sys
import threading
from unittest.mock import AsyncMock

import pytest

from core import computer_file_selection as selection, computer_script_interactions, computer_server
from core.computer_use import ComputerUseStatus
from tests.test_computer_js_kernel import NODE, SESSION, _harness
from tests.test_computer_server import (
    _state, _snapshot, _wait_until, _WindowHandleUpstream, driver_session_ended_refusal,
)

pytestmark = pytest.mark.skipif(os.name == "nt", reason="Managed file selection uses POSIX file descriptors")

_TARGET = {"pid": 41, "window_id": 9}
_PICKER = {"sheet_id": 14, "host_pid": 71, "host_window_id": 15, "space_id": 3}
_HANDOFF = {"status": "handoff_unverified", "effect": "unverifiable", "committed": True, "panel_closed": True}


class _PickerDriver(_WindowHandleUpstream):
    def __init__(self, policy_path: Path):
        super().__init__()
        self.policy_path = policy_path
        self.picker = dict(_PICKER)
        self.open = True
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.release.set()
        self.selection_outcome = None
        self.readback = [{"role": "AXStaticText", "label": "Ready", "element_token": "new-token"}]
        self.after_probe = None
        self.last_policy = None
        self.readable = False
        self.settlement = "idle"
        self.after_settlement_probe = None
        self.ended_sessions = set()

    async def request(self, method, params):
        name, args = params["name"], params["arguments"]
        settlement = (
            name == "get_window_state"
            and args.get("query") == computer_server.FILE_SELECTION_SETTLEMENT_QUERY
            and args.get("include_accessibility_tree") is False and args.get("include_screenshot") is False
            and set(args) == {"session", "pid", "window_id", "include_accessibility_tree", "include_screenshot", "query"}
        )
        if args.get("session") in self.ended_sessions and not settlement:
            return driver_session_ended_refusal(name, args["session"])
        if name not in {"select_file", "get_window_state"}:
            return await super().request(method, params)
        self.calls.append((method, params))
        if name == "get_window_state":
            if settlement:
                assert not self.policy_path.exists()
                assert args["include_accessibility_tree"] is False and args["include_screenshot"] is False
                if self.after_settlement_probe:
                    self.after_settlement_probe()
                return {"result": {"structuredContent": {"file_selection_check": self.settlement}}}
            if args.get("query", "").startswith("avibe:dialog-probe:v1:"):
                return {"result": {"structuredContent": {"dialog_check": "blocked" if self.open else "clear"}}}
            if self.open:
                data = {"blocked_by_dialog": {
                    "kind": "app_dialog", "owner": "Mail", "next_action": "human_action_required",
                    "identity": {"pid": 41, "window_id": 14, "space_id": 3}, "file_picker": self.picker,
                }, "observation_only": True, "elements": [{"element_token": "blocked-native-token"}]}
                if self.readable:
                    data = {"file_picker": self.picker, "elements": self.readback, "screenshot_file_path": "/test/render.png"}
                if self.after_probe:
                    self.after_probe()
            else:
                data = {"elements": self.readback}
            return {"result": {"structuredContent": {**_TARGET, **data}}}
        assert set(args) == {"session", "path", "pid", "window_id", "file_identity", "policy_revision", "picker"}
        assert args["picker"] == _PICKER
        info = Path(args["path"]).stat()
        assert args["file_identity"] == {"device": str(info.st_dev), "inode": str(info.st_ino)}
        assert stat.S_IMODE(self.policy_path.stat().st_mode) == 0o600
        self.last_policy = json.loads(self.policy_path.read_bytes())
        assert set(self.last_policy) == {
            "version", "expires_at_unix_ms", "session", "pid", "window_id", "picker", "file_identity", "revision",
        }
        for key in ("session", "pid", "window_id", "picker", "file_identity"):
            assert self.last_policy[key] == args[key]
        assert self.last_policy["revision"] == args["policy_revision"]
        self.entered.set()
        await self.release.wait()
        if isinstance(self.selection_outcome, Exception):
            raise self.selection_outcome
        if self.selection_outcome:
            return self.selection_outcome
        if not self.policy_path.exists():
            return {"result": {"isError": True, "structuredContent": {
                "code": "file_selection_interrupted", "stage": "before_open", "committed": False, "panel_closed": True,
            }}}
        self.open = False
        return {"result": {"structuredContent": _HANDOFF}}


@pytest.fixture
def selection_root(tmp_path, monkeypatch):
    home = tmp_path.resolve() / "home"
    downloads = home / "Downloads"
    downloads.mkdir(parents=True)
    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("AVIBE_HOME", str(state))
    sample = downloads / "fixture.txt"
    sample.write_text("synthetic bytes", encoding="utf-8")
    return sample, state


def _server(monkeypatch, root, *, with_picker=True):
    _sample, state_dir = root
    state_dir = state_dir.resolve()
    if with_picker:
        source = state_dir / "test-snapshot.json"
        snapshot = _snapshot()
        snapshot["tools"].append({
            "name": "select_file", "inputSchema": {"type": "object", "properties": {"session": {"type": "string"}}},
        })
        content = json.dumps(snapshot).encode()
        source.write_bytes(content)
        digest = hashlib.sha256(content).hexdigest()
        monkeypatch.setitem(computer_server.COMPUTER_USE_APPROVED_TOOL_SNAPSHOTS, digest, frozenset(
            tool["name"] for tool in snapshot["tools"]
        ))
        state_path, state = _state(state_dir, snapshot_source=source)
    else:
        state_path, state = _state(state_dir)
    monkeypatch.setattr(computer_server, "file_selection_supported", lambda: True)
    # PR1 also adds the native name to the existing agent-forbidden inventory.
    # Managed dispatch remains usable only through PR2's private capability.
    monkeypatch.setattr(
        computer_server, "COMPUTER_USE_AGENT_FORBIDDEN_TOOLS",
        computer_server.COMPUTER_USE_AGENT_FORBIDDEN_TOOLS | {"select_file"},
    )
    policy = state_path.with_name(selection.SELECT_FILE_POLICY)
    holder = {"state": state, "driver": _PickerDriver(policy)}
    server = computer_server.ComputerUseServer(
        state_path=state_path,
        status_reader=lambda: ComputerUseStatus("ready", None, holder["state"]),
        upstream_factory=lambda _state: asyncio.sleep(0, result=holder["driver"]),
        target_lock_manager=computer_server._TargetLockManager(wait_seconds=0.07),
    )
    return server, holder, policy


def _attempt(session=SESSION, **changes):
    return selection.FileSelection(session, "turn-1", lambda: True, **changes)


def _arguments(root, session=SESSION):
    return {**_TARGET, "session": session, "path": str(root[0])}


def _audit(policy):
    return [json.loads(line) for line in policy.with_name("select-file-audit.jsonl").read_text().splitlines()]


@pytest.mark.asyncio
async def test_private_proof_single_handoff_and_redacted_audit(monkeypatch, selection_root):
    server, holder, policy = _server(monkeypatch, selection_root)
    args = _arguments(selection_root)
    advertised = {tool["name"] for tool in await server.tools()}
    assert {"get_window_state", "click", "list_apps"} <= advertised and "select_file" not in advertised
    standalone = await server.handle({"id": 1, "method": "tools/call", "params": {"name": "select_file", "arguments": args}})
    assert standalone["result"]["structuredContent"]["code"] == "unknown_tool"
    assert (await server.call_tool("select_file", args))["structuredContent"]["code"] == "unknown_tool"
    forged = await server.select_file({**args, "picker": _PICKER}, _attempt())
    assert forged["structuredContent"]["code"] == "invalid_arguments"
    observed = await server.call_tool("get_window_state", {**_TARGET, "session": SESSION})
    blocked = observed["structuredContent"]["blocked_by_dialog"]
    assert blocked["selectable_file_picker"] and "file_picker" not in blocked
    assert "blocked-native-token" not in json.dumps(observed)
    result = await server.select_file(args, _attempt())
    assert result["structuredContent"] == _HANDOFF
    assert not policy.exists()
    calls = [entry[1]["name"] for entry in holder["driver"].calls]
    assert calls[-2:] == ["get_window_state", "select_file"]
    audit = _audit(policy)
    assert len(audit) == 2
    assert "root" not in audit[-1] and audit[-1]["outcome"] == "handoff_unverified"
    assert audit[-1]["turn"] == "turn-1" and audit[-1]["pid"] == _TARGET["pid"]
    assert audit[-1]["path_sha256"] == hashlib.sha256(args["path"].encode()).hexdigest()
    assert args["path"] not in json.dumps(audit) and "synthetic bytes" not in json.dumps(audit)
    assert not server._sessions[SESSION].observed_windows
    await server.close()


@pytest.mark.parametrize("include_tree,include_screenshot", [(True, True), (False, False), (False, True)])
@pytest.mark.asyncio
async def test_public_callers_cannot_invoke_the_settlement_probe(monkeypatch, selection_root, include_tree, include_screenshot):
    server, holder, _ = _server(monkeypatch, selection_root)
    args = {
        **_TARGET, "session": SESSION, "query": computer_server.FILE_SELECTION_SETTLEMENT_QUERY,
        "include_accessibility_tree": include_tree, "include_screenshot": include_screenshot,
    }
    response = await server.handle({
        "id": 1, "method": "tools/call", "params": {"name": "get_window_state", "arguments": args},
    })
    assert response["result"]["structuredContent"]["code"] == "invalid_arguments"
    assert not holder["driver"].calls
    await server.close()


@pytest.mark.parametrize("case", ["old_driver", "unknown_picker", "wrong_space", "different_sheet", "new_generation"])
@pytest.mark.asyncio
async def test_refuses_without_live_exact_picker_and_file_policy(monkeypatch, selection_root, case):
    server, holder, policy = _server(monkeypatch, selection_root, with_picker=case != "old_driver")
    driver = holder["driver"]
    if case == "old_driver":
        normal = await server.call_tool("list_windows", {"session": SESSION, "pid": _TARGET["pid"]})
        assert normal["structuredContent"]["windows"][0]["window_id"] == _TARGET["window_id"]
        assert "select_file" not in {tool["name"] for tool in await server.tools()}
    elif case == "unknown_picker":
        driver.picker = None
    elif case == "wrong_space":
        driver.picker["space_id"] = 4
    elif case == "different_sheet":
        driver.picker["sheet_id"] = _TARGET["window_id"]
    elif case == "new_generation":
        driver.after_probe = lambda: holder.update(state=replace(holder["state"], generation=2))
    result = await server.select_file(_arguments(selection_root), _attempt())
    assert result["structuredContent"]["dispatched"] is False
    assert not policy.exists()
    assert "select_file" not in [entry[1]["name"] for entry in driver.calls]
    assert len(_audit(policy)) == 1
    await server.close()


@pytest.mark.parametrize("interrupt", ["caller", "turn", "script"])
@pytest.mark.asyncio
async def test_revocation_holds_window_and_global_leases_through_native_settlement(monkeypatch, selection_root, interrupt):
    server, holder, policy = _server(monkeypatch, selection_root)
    driver = holder["driver"]
    driver.release.clear()
    request = asyncio.create_task(server.select_file(_arguments(selection_root), _attempt(script_token="bound")))
    await asyncio.wait_for(driver.entered.wait(), 3)
    assert policy.exists()
    if interrupt == "caller":
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request
    elif interrupt == "turn":
        assert server.interrupt_desktop_input(SESSION)
    else:
        server.interrupt_file_selection_for_script("unrelated")
        assert policy.exists()
        server.interrupt_file_selection_for_script("bound")
    await _wait_until(lambda: not policy.exists())
    concurrent = await server.select_file({**_arguments(selection_root, "other"), "window_id": 10}, _attempt("other"))
    assert concurrent["structuredContent"]["code"] == "file_selection_admission_busy"
    new_action = await server.call_tool("bring_to_front", {**_TARGET, "session": "another"})
    assert new_action["structuredContent"]["code"] == "target_busy"
    driver.release.set()
    await asyncio.gather(*server._selection_tasks)
    if interrupt != "caller":
        assert (await request)["structuredContent"]["params"]["committed"] is False
    assert [row["outcome"] for row in _audit(policy)] == ["file_selection_interrupted"]
    await server.close()


@pytest.mark.asyncio
async def test_transport_loss_blocks_replacement_until_daemon_generation_changes(monkeypatch, selection_root):
    server, holder, policy = _server(monkeypatch, selection_root)
    holder["driver"].selection_outcome = computer_server.UpstreamUnavailable(f"interrupted at {selection_root[0]}")
    first = await server.select_file(_arguments(selection_root), _attempt())
    assert first["structuredContent"]["params"]["committed"] is None
    assert "dispatched" not in first["structuredContent"] and str(selection_root[0]) not in json.dumps(first)
    holder["driver"] = replacement = _PickerDriver(policy)
    replacement.settlement = "busy"
    second = await server.select_file(_arguments(selection_root), _attempt())
    assert second["structuredContent"]["code"] == "file_selection_settlement_pending"
    assert not replacement.entered.is_set()
    fenced = await server.call_tool("bring_to_front", {**_TARGET, "session": "another"})
    assert fenced["structuredContent"]["code"] == "target_busy"
    holder["state"] = replace(holder["state"], generation=holder["state"].generation + 1)
    holder["driver"] = _PickerDriver(policy)
    assert (await server.select_file(_arguments(selection_root), _attempt()))["structuredContent"] == _HANDOFF
    await server.close()


@pytest.mark.parametrize("name", ["../outside", "./fixture.txt", "dir", "link", "linked", "via-link/fixture.txt", "fifo"])
def test_file_admission_denies_traversal_and_unsafe_objects(selection_root, name):
    fixture = selection_root[0]
    root = fixture.parent
    (root / "dir").mkdir()
    (root / "link").symlink_to(fixture)
    (root / "via-link").symlink_to(root, target_is_directory=True)
    (root / "linked").write_text("test")
    os.link(root / "linked", root / "hardlink")
    os.mkfifo(root / "fifo")
    with pytest.raises(selection.FileSelectionRefused, match="file_path_denied"):
        with selection.open_selection(selection.selection_path_parts(f"{root}/{name}")):
            pytest.fail("unsafe entry opened")


@pytest.mark.skipif(NODE is None, reason="Node.js is required")
@pytest.mark.parametrize("callback,expected", [
    ('o => o.elements[0].label === "Ready" && !Object.hasOwn(o.elements[0], "element_token") ? "ready" : "unknown"', "confirmed"),
    ('() => "denied"', "handoff_unverified"),
    ('() => "unknown"', "handoff_unverified"),
    ('() => { throw Error("app readback failed"); }', "handoff_unverified"),
    (None, "handoff_unverified"),
])
@pytest.mark.asyncio
async def test_sdk_confirms_only_readback_of_the_original_window(monkeypatch, selection_root, callback, expected):
    server, holder, policy = _server(monkeypatch, selection_root)
    deliver = AsyncMock(return_value="notice")
    options = f", {{readBack: {callback}}}" if callback else ""
    code = f"""
      const app = await computer.app({{bundleId: "com.apple.mail"}});
      const win = await app.window({{windowId: 9}});
      const blocked = await win.observe();
      if (!blocked.blocked_by_dialog?.selectable_file_picker) throw Error("no file picker");
      await win.selectFile({json.dumps(str(selection_root[0]))}{options});
    """
    async with _harness(driver=server, emit_agent_message=deliver) as harness:
        result = await harness.js(code)
        assert result["ok"], result
        assert result["result"]["status"] == expected
        assert not server._sessions[SESSION].element_token_windows
    deliver.assert_not_awaited()
    assert len([entry for entry in holder["driver"].calls if entry[1]["name"] == "select_file"]) == 1
    assert len(_audit(policy)) == 1
    await server.close()


@pytest.mark.asyncio
async def test_native_partial_commit_is_returned_and_never_replayed(monkeypatch, selection_root):
    server, holder, policy = _server(monkeypatch, selection_root)
    private_path = str(selection_root[0])
    holder["driver"].selection_outcome = {"result": {"isError": True, "structuredContent": {
        "code": "file_picker_clearance_unknown", "stage": "verify_panel_closed", "committed": True,
        "panel_closed": None, "message": f"error while reading {private_path}", "file_identity": private_path,
    }}}
    result = await server.select_file(_arguments(selection_root), _attempt())
    content = result["structuredContent"]
    assert "dispatched" not in content
    assert content["params"] == {"stage": "verify_panel_closed", "committed": True, "panel_closed": None}
    assert private_path not in json.dumps(result)
    assert not policy.exists()
    audit, = _audit(policy)
    assert audit["committed"] is True and audit["stage"] == "verify_panel_closed"
    assert sum(entry[1]["name"] == "select_file" for entry in holder["driver"].calls) == 1
    await server.close()


@pytest.mark.asyncio
async def test_cli_route_admits_only_the_live_turn_and_revokes_on_disconnect(monkeypatch, selection_root):
    server, holder, policy = _server(monkeypatch, selection_root)
    driver = holder["driver"]
    async with _harness(driver=server) as harness:
        body = {"caller_session_id": SESSION, "tool": "select_file", "arguments": {
            **_TARGET, "path": str(selection_root[0]),
        }}
        denied = await harness.client.post("/internal/computer-use", json={**body, "caller_session_id": "some-other-session"})
        assert denied.json()["error"] == "active_turn_required"
        forged = await harness.client.post("/internal/computer-use", json={
            **body, "arguments": {**body["arguments"], "file_identity": {"inode": "0", "device": "0"}},
        })
        assert forged.json()["error"] == "invalid_arguments"
        assert not driver.calls
        driver.release.clear()
        cli = asyncio.create_task(harness.client.post("/internal/computer-use", json=body))
        try:
            await asyncio.wait_for(driver.entered.wait(), 3)
            assert policy.exists()
            cli.cancel()
            await asyncio.gather(cli, return_exceptions=True)
            async with asyncio.timeout(3):
                while policy.exists():
                    await asyncio.sleep(0.01)
        finally:
            driver.release.set()
            await asyncio.gather(*server._selection_tasks)
        audit, = _audit(policy)
        assert audit["outcome"] == "file_selection_interrupted"
        assert audit["turn"] == "turn-1" and audit["committed"] is False
    await server.close()


@pytest.mark.asyncio
async def test_readable_local_file_admission_does_not_depend_on_settings_name_or_mode(monkeypatch, selection_root):
    sample, state = selection_root
    directory = sample.parents[1] / ".outside-downloads"
    directory.mkdir()
    directory.chmod(0o777)
    file = directory / ".fixture.key"
    file.write_bytes(b"synthetic fixture")
    file.chmod(0o666)
    server, _, policy = _server(monkeypatch, (file, state))
    result = await server.select_file(_arguments((file, state)), _attempt())
    assert result["structuredContent"] == _HANDOFF
    assert file.name not in json.dumps(_audit(policy))
    await server.close()


@pytest.mark.asyncio
async def test_stop_during_slow_policy_publication_never_sends_native_input(monkeypatch, selection_root):
    server, holder, policy = _server(monkeypatch, selection_root)
    entered, release = threading.Event(), threading.Event()
    real_write = selection.write_atomic

    def slow_write(*args, **kwargs):
        entered.set()
        if not release.wait(5):
            raise OSError("test blocked the writer")
        return real_write(*args, **kwargs)

    monkeypatch.setattr(selection, "write_atomic", slow_write)
    pending = asyncio.create_task(server.select_file(_arguments(selection_root), _attempt()))
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        assert server.interrupt_desktop_input(SESSION)
        # The controller can run another session while policy fsync is blocked.
        normal = await asyncio.wait_for(server.call_tool("list_windows", {"session": "other", "pid": 41}), 1)
        assert normal["structuredContent"]["windows"]
        outcome = await asyncio.wait_for(pending, 1)
    finally:
        release.set()
    await _wait_until(lambda: server._file_io_owner is None)
    assert outcome["structuredContent"]["code"] == "file_selection_interrupted"
    assert not holder["driver"].entered.is_set() and not policy.exists()
    assert _audit(policy)[0]["committed"] is False
    await server.close()


@pytest.mark.asyncio
async def test_delayed_policy_cleanup_cannot_unlink_a_newer_revision(selection_root):
    _file, state = selection_root
    state_path = state / "computer-use.json"
    old, newer = _attempt(), _attempt()
    old.bind_loop()
    newer.bind_loop()
    target = {**_TARGET, "session": SESSION}
    identity = {"device": "1", "inode": "2"}
    await asyncio.to_thread(old.publish, state_path, target, _PICKER, identity)
    current = await asyncio.to_thread(newer.publish, state_path, target, _PICKER, identity)
    await old.settle_policy()
    published = state_path.with_name(selection.SELECT_FILE_POLICY)
    assert json.loads(published.read_bytes())["revision"] == current
    await newer.settle_policy()
    assert not published.exists()


@pytest.mark.asyncio
async def test_policy_binds_a_renamed_driver_session_and_audits_its_avibe_session(monkeypatch, selection_root):
    server, holder, policy = _server(monkeypatch, selection_root)

    class ReplacedProxy(_PickerDriver):
        async def request(self, method, params):
            if params["arguments"].get("session") == SESSION and params["name"] in {"start_session", "get_screen_size"}:
                return driver_session_ended_refusal(params["name"], SESSION)
            return await super().request(method, params)

    holder["driver"] = ReplacedProxy(policy)
    result = await server.select_file(_arguments(selection_root), _attempt())
    assert result["structuredContent"] == _HANDOFF
    assert holder["driver"].last_policy["session"].startswith(f"{SESSION}-")
    assert _audit(policy)[0]["session"] == SESSION
    await server.close()


@pytest.mark.asyncio
async def test_stop_during_picker_observation_precedes_all_file_admission(monkeypatch, selection_root):
    server, holder, policy = _server(monkeypatch, selection_root)
    holder["driver"].after_probe = lambda: server.interrupt_desktop_input(SESSION)

    def unexpected(*args):
        pytest.fail("Stop must precede file/audit preflight and publication")

    monkeypatch.setattr(computer_server, "open_selection", unexpected)
    monkeypatch.setattr(selection.FileSelectionAudit, "check_available", unexpected)
    result = await server.select_file(_arguments(selection_root), _attempt())
    assert result["structuredContent"]["code"] == "file_selection_interrupted"
    assert not holder["driver"].entered.is_set() and not policy.exists()
    await server.close()


def test_server_exit_does_not_wait_for_a_stalled_file_open(selection_root):
    # Only a separate interpreter exercises Python's worker join at shutdown.
    # Keep stdin open without writing until the child has exited.
    child = """
import asyncio
import os
from pathlib import Path
import sys
import threading
from pytest import MonkeyPatch
from tests.test_computer_file_selection import _arguments, _attempt, _server, _wait_until

async def main():
    root = tuple(map(Path, sys.argv[1:]))
    with MonkeyPatch.context() as patch:
        server, holder, policy = _server(patch, root)
        entered = threading.Event()
        original = os.open

        def stalled_open(name, *args, **kwargs):
            if name == root[0].name and 'dir_fd' in kwargs:
                entered.set()
                os.read(0, 1)
            return original(name, *args, **kwargs)

        patch.setattr(os, 'open', stalled_open)
        attempt = asyncio.create_task(server.select_file(_arguments(root), _attempt()))
        await _wait_until(entered.is_set)
        await server.close()
        result = await attempt
        assert result['structuredContent']['code'] == 'file_selection_interrupted'
        assert not policy.exists() and not holder['driver'].entered.is_set()
        print('closed', flush=True)

asyncio.run(main())
"""
    with subprocess.Popen(
        [sys.executable, "-c", child, *selection_root],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    ) as process:
        try:
            assert select.select([process.stdout], [], [], 20)[0], "server.close() did not finish"
            assert process.stdout.readline().strip() == "closed"
            assert process.wait(timeout=3) == 0
        finally:
            if process.poll() is None:
                process.kill()


@pytest.mark.parametrize("interrupt", [True, False], ids=["stop", "deadline"])
@pytest.mark.asyncio
async def test_late_file_open_releases_session_and_target_before_worker_returns(monkeypatch, selection_root, interrupt):
    server, holder, policy = _server(monkeypatch, selection_root)
    asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=2))
    entered, finish, closed = threading.Event(), threading.Event(), threading.Event()
    real_open = computer_server.open_selection
    started = []

    @contextmanager
    def delayed_once(parts):
        started.append(parts)
        if entered.is_set():
            with real_open(parts) as identity:
                yield identity
            return
        entered.set()
        try:
            assert finish.wait(8)
            with real_open(parts) as identity:
                yield identity
        finally:
            closed.set()

    monkeypatch.setattr(computer_server, "open_selection", delayed_once)
    if not interrupt:
        monkeypatch.setattr(computer_server, "_FILE_ADMISSION_IO_SECONDS", 0.5)
    pending = asyncio.create_task(server.select_file(_arguments(selection_root), _attempt()))
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        if interrupt:
            assert server.interrupt_desktop_input(SESSION)
        first = await asyncio.wait_for(pending, 2)
        expected = "file_selection_interrupted" if interrupt else "file_selection_admission_timeout"
        assert first["structuredContent"]["code"] == expected
        assert first["structuredContent"]["dispatched"] is False and not policy.exists()
        assert not closed.is_set()
        retries = await asyncio.gather(*(
            server.select_file(_arguments(selection_root, f"retry-{i}"), _attempt(f"retry-{i}"))
            for i in range(8)
        ))
        assert {retry["structuredContent"]["code"] for retry in retries} == {"file_selection_admission_busy"}
        assert all(retry["structuredContent"]["dispatched"] is False for retry in retries)
        assert len(started) == 1
        ordinary = await asyncio.wait_for(
            server.call_tool("list_windows", {"session": SESSION, "pid": 41}), 1,
        )
        assert ordinary["structuredContent"]["windows"]
        action = await server.call_tool("bring_to_front", {**_TARGET, "session": "another"})
        assert not action.get("isError")
    finally:
        finish.set()
    assert await asyncio.to_thread(closed.wait, 3)
    await _wait_until(lambda: server._file_io_owner is None)
    assert not holder["driver"].entered.is_set()
    assert (await server.select_file(_arguments(selection_root), _attempt()))["structuredContent"] == _HANDOFF
    assert [p["name"] for _, p in holder["driver"].calls].count("select_file") == 1
    assert [row["outcome"] for row in _audit(policy)] == [expected, "handoff_unverified"]
    await server.close()


@pytest.mark.asyncio
async def test_file_open_permission_errno_is_readable_and_does_not_echo_path(monkeypatch, selection_root):
    server, holder, _ = _server(monkeypatch, selection_root)
    real_open = os.open

    def denied(path, *args, **kwargs):
        if path == selection_root[0].name:
            raise PermissionError(errno.EACCES, "fixture denial", str(selection_root[0]))
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(selection.os, "open", denied)
    result = await server.select_file(_arguments(selection_root), _attempt())
    assert result["structuredContent"]["code"] == "file_path_permission_denied"
    assert result["structuredContent"]["message"]
    assert str(selection_root[0]) not in json.dumps(result)
    assert "blocked_by_dialog" in result["structuredContent"]["params"]
    assert not holder["driver"].entered.is_set()
    await server.close()


@pytest.mark.parametrize("kind", ["rpc_error", "malformed", "unknown", "transport"])
@pytest.mark.asyncio
async def test_unknown_dispatch_recovers_only_after_verified_revocation_and_idle(monkeypatch, selection_root, kind):
    server, holder, policy = _server(monkeypatch, selection_root)
    driver = holder["driver"]
    operation = _attempt()
    original_remove = selection.FileSelection._remove_policy
    allow_unlink = False

    def remove(self):
        return original_remove(self) if allow_unlink or self is not operation else False

    monkeypatch.setattr(selection.FileSelection, "_remove_policy", remove)
    driver.selection_outcome = {
        "rpc_error": {"error": {"code": -32603, "message": str(selection_root[0])}},
        "malformed": {"result": {"structuredContent": {"committed": True}}},
        "unknown": {"result": {"isError": True, "structuredContent": {
            "code": "select_file_commit_unknown", "stage": "open", "committed": None, "panel_closed": None,
        }}},
        "transport": computer_server.UpstreamUnavailable("lost response"),
    }[kind]
    result = await server.select_file(_arguments(selection_root), operation)
    assert result["isError"] and "dispatched" not in result["structuredContent"]
    assert str(selection_root[0]) not in json.dumps(result) and policy.exists()
    if kind == "transport":
        holder["driver"] = _PickerDriver(policy)
        holder["driver"].ended_sessions.add(driver.last_policy["session"])
    probe_driver = holder["driver"]
    probe_driver.selection_outcome = None
    probe_driver.settlement = "busy"

    def probes():
        return [args for _, call in probe_driver.calls if (args := call["arguments"]).get("query")]

    next_args = _arguments(selection_root, "other")
    held = await server.select_file(next_args, _attempt("other"))
    assert held["structuredContent"]["code"] == "file_selection_settlement_pending" and not probes()
    allow_unlink = True
    held = await server.select_file(next_args, _attempt("other"))
    assert held["structuredContent"]["code"] == "file_selection_settlement_pending"
    first_probe, = probes()
    assert first_probe["session"] == driver.last_policy["session"]
    assert {key: first_probe[key] for key in _TARGET} == _TARGET
    if kind == "transport":
        assert not any(
            call["arguments"].get("session") == first_probe["session"] and call["name"] in {"start_session", "get_screen_size"}
            for _, call in probe_driver.calls
        )
    probe_driver.settlement = "idle"
    assert (await server.select_file(next_args, _attempt("other")))["structuredContent"] == _HANDOFF
    assert [p["name"] for _, p in driver.calls].count("select_file") == (1 if kind == "transport" else 2)
    assert len(probes()) == 2
    await server.close()


@pytest.mark.asyncio
async def test_idle_probe_racing_daemon_replacement_cannot_authorize_on_the_retired_proxy(monkeypatch, selection_root):
    server, holder, policy = _server(monkeypatch, selection_root)
    previous = holder["driver"]
    previous.selection_outcome = {"error": {"code": -32603}}
    initial = await server.select_file(_arguments(selection_root), _attempt())
    assert initial["structuredContent"]["code"] == "file_selection_outcome_unknown"
    previous.selection_outcome = None

    def replace_daemon():
        holder["state"] = replace(holder["state"], generation=holder["state"].generation + 1)
        holder["driver"] = _PickerDriver(policy)

    previous.after_settlement_probe = replace_daemon
    raced = await server.select_file(_arguments(selection_root), _attempt())
    assert raced["structuredContent"]["code"] == "file_selection_settlement_pending"
    assert sum(p["name"] == "select_file" for _, p in previous.calls) == 1
    assert (await server.select_file(_arguments(selection_root), _attempt()))["structuredContent"] == _HANDOFF
    await server.close()


@pytest.mark.asyncio
async def test_admission_from_retired_daemon_cannot_release_new_daemons_busy_reservation(monkeypatch, selection_root):
    server, holder, policy = _server(monkeypatch, selection_root)
    retired = holder["driver"]
    paused, resume = asyncio.Event(), asyncio.Event()
    check_settlement = server._retire_unsettled_file_selection

    async def pause_after_old_key_check(upstream, surface):
        if upstream is retired and not paused.is_set():
            paused.set()
            await resume.wait()
        return await check_settlement(upstream, surface)

    monkeypatch.setattr(server, "_retire_unsettled_file_selection", pause_after_old_key_check)
    old_call = asyncio.create_task(server.call_tool("list_windows", {"session": "old", "pid": 41}))
    try:
        await asyncio.wait_for(paused.wait(), 2)
        holder["state"] = replace(holder["state"], generation=2)
        holder["driver"] = current = _PickerDriver(policy)
        current.settlement = "busy"
        current.selection_outcome = {"error": {"code": -32603}}
        result = await server.select_file(_arguments(selection_root), _attempt())
        assert result["structuredContent"]["code"] == "file_selection_outcome_unknown"
    finally:
        resume.set()
    await asyncio.wait_for(old_call, 2)
    blocked = await server.call_tool("bring_to_front", {**_TARGET, "session": "third"})
    assert blocked["structuredContent"]["code"] == "target_busy"
    assert not any(p["name"] == "bring_to_front" for _, p in current.calls)
    current.settlement = "idle"
    action = await server.call_tool("bring_to_front", {**_TARGET, "session": "third"})
    assert not action.get("isError")
    await server.close()


@pytest.mark.asyncio
async def test_settlement_state_read_keeps_one_owner_after_caller_deadline(monkeypatch, selection_root):
    server, holder, _ = _server(monkeypatch, selection_root)
    driver = holder["driver"]
    driver.settlement = "busy"
    driver.selection_outcome = {"error": {"code": -32603}}
    initial = await server.select_file(_arguments(selection_root), _attempt())
    assert initial["structuredContent"]["code"] == "file_selection_outcome_unknown"
    surface = server._surface
    entered, finish = threading.Event(), threading.Event()
    verify = server._revalidate_daemon_key

    def paused_state_read(expected):
        if not entered.is_set():
            entered.set()
            assert finish.wait(5)
        return verify(expected)

    monkeypatch.setattr(server, "_revalidate_daemon_key", paused_state_read)
    monkeypatch.setattr(computer_server, "_FILE_SETTLEMENT_PROBE_SECONDS", 0.25)
    try:
        assert not await server._retire_unsettled_file_selection(driver, surface)
        assert entered.is_set() and server._file_settlement_lock.locked()
        owner = server._file_settlement_task
        for _ in range(5):
            assert not await server._retire_unsettled_file_selection(driver, surface)
            assert server._file_settlement_task is owner
        assert not any(call["arguments"].get("query") for _, call in driver.calls)
    finally:
        finish.set()
    assert not await asyncio.wait_for(owner, 2)
    assert server._unsettled_selection is not None
    driver.settlement = "idle"
    assert await server._retire_unsettled_file_selection(driver, surface)
    await server.close()


@pytest.mark.parametrize("phase", ["check_available", "state_recheck", "record"])
@pytest.mark.asyncio
async def test_blocked_file_io_refuses_new_file_attempts_without_blocking_ordinary_use(monkeypatch, selection_root, phase):
    server, holder, policy = _server(monkeypatch, selection_root)
    asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=1))
    monkeypatch.setattr(computer_server, "_FILE_ADMISSION_IO_SECONDS", 0.25)
    entered, finish = threading.Event(), threading.Event()
    calls = []

    def block_first():
        calls.append(phase)
        if len(calls) == 1:
            entered.set()
            assert finish.wait(5)

    if phase == "state_recheck":
        verify = server._revalidate_daemon_key

        def slow_file_recheck(expected):
            if threading.current_thread().name.startswith("computer-use-file"):
                block_first()
            return verify(expected)

        monkeypatch.setattr(server, "_revalidate_daemon_key", slow_file_recheck)
    else:
        original = getattr(selection.FileSelectionAudit, phase)

        def slow_audit(self, *args):
            block_first()
            return original(self, *args)

        monkeypatch.setattr(selection.FileSelectionAudit, phase, slow_audit)

    first_task = asyncio.create_task(server.select_file(_arguments(selection_root), _attempt()))
    try:
        await _wait_until(entered.is_set)
        first = await asyncio.wait_for(first_task, 2)
        if phase == "record":
            assert first["structuredContent"] == _HANDOFF
        else:
            assert first["structuredContent"]["code"] == "file_selection_admission_timeout"
        for index in range(4):
            sid = f"audit-{index}"
            refused = await server.select_file(_arguments(selection_root, sid), _attempt(sid))
            assert refused["structuredContent"]["code"] == "file_selection_admission_busy"
        assert len(calls) == 1
        ordinary = await asyncio.wait_for(server.call_tool("list_windows", {"session": "normal", "pid": 41}), 1)
        assert ordinary["structuredContent"]["windows"]
    finally:
        finish.set()
    await _wait_until(lambda: server._file_io_owner is None)
    assert len(_audit(policy)) == 1
    holder["driver"].open = True
    assert (await server.select_file(_arguments(selection_root), _attempt()))["structuredContent"] == _HANDOFF
    await server.close()


@pytest.mark.asyncio
async def test_known_audit_write_failure_stops_new_native_actions_until_a_write_succeeds(monkeypatch, selection_root):
    server, holder, policy = _server(monkeypatch, selection_root)
    original = selection.FileSelectionAudit.record
    fail = True

    def maybe_fail(self, *args):
        if fail:
            raise OSError(errno.ENOSPC, "test audit filesystem full")
        return original(self, *args)

    monkeypatch.setattr(selection.FileSelectionAudit, "record", maybe_fail)
    assert (await server.select_file(_arguments(selection_root), _attempt()))["structuredContent"] == _HANDOFF
    holder["driver"].open = True
    refused = await server.select_file(_arguments(selection_root), _attempt())
    assert refused["structuredContent"]["code"] == "file_selection_audit_unavailable"
    assert [p["name"] for _, p in holder["driver"].calls].count("select_file") == 1
    fail = False
    refused = await server.select_file(_arguments(selection_root), _attempt())
    assert refused["structuredContent"]["code"] == "file_selection_audit_unavailable"
    assert [row["outcome"] for row in _audit(policy)] == ["file_selection_audit_unavailable"]
    assert (await server.select_file(_arguments(selection_root), _attempt()))["structuredContent"] == _HANDOFF
    await server.close()


@pytest.mark.parametrize("flags,allowed", [(0x1000, True), (0, False)])
def test_mount_admission_uses_local_flag_not_volume_location(monkeypatch, flags, allowed):
    class Mount:
        @staticmethod
        def fstatfs64(fd, out):
            assert fd == 10
            out._obj.flags = flags
            return 0

    monkeypatch.setattr(selection, "_darwin_libc", Mount)
    if allowed:
        selection._check_darwin_entry(10, directory=True)
    else:
        with pytest.raises(selection.FileSelectionRefused, match="file_path_denied"):
            selection._check_darwin_entry(10, directory=True)


@pytest.mark.parametrize("finder_flags", [0x40, 0x80], ids=["invisible-regular-file", "alias"])
def test_finder_invisible_files_are_allowed_but_redirecting_aliases_are_refused(monkeypatch, finder_flags):
    class Metadata:
        @staticmethod
        def fstatfs64(_fd, out):
            out._obj.flags = 0x1000
            return 0

        @staticmethod
        def fgetxattr(_fd, _name, storage, size, *_args):
            storage[8] = finder_flags
            return size

    monkeypatch.setattr(selection, "_darwin_libc", Metadata)
    if finder_flags == 0x80:
        with pytest.raises(selection.FileSelectionRefused, match="file_path_denied"):
            selection._check_darwin_entry(10, directory=False)
    else:
        selection._check_darwin_entry(10, directory=False)


@pytest.mark.asyncio
async def test_readable_picker_preserves_ordinary_tokens_until_selection(monkeypatch, selection_root):
    server, holder, policy = _server(monkeypatch, selection_root)
    holder["driver"].readable = True
    args = {**_TARGET, "session": SESSION}
    observed = await server.call_tool("get_window_state", args)
    payload = observed["structuredContent"]
    assert payload["selectable_file_picker"] and "file_picker" not in payload
    assert "host_pid" not in json.dumps(observed) and not payload.get("observation_only")
    assert payload["elements"][0]["element_token"] == "new-token"
    assert payload["screenshot_file_path"] == "/test/render.png"
    assert server._sessions[SESSION].element_token_windows["new-token"] == (41, 9)
    result = await server.select_file(_arguments(selection_root), _attempt())
    assert result["structuredContent"] == _HANDOFF
    assert server._sessions[SESSION].element_token_windows == {}
    assert not policy.exists()
    await server.close()


@pytest.mark.asyncio
async def test_idle_turn_revives_only_before_native_dispatch(monkeypatch, selection_root):
    server, holder, policy = _server(monkeypatch, selection_root)

    class RetiringDriver(_PickerDriver):
        retired = False

        async def request(self, method, params):
            tool, args = params["name"], params["arguments"]
            if self.retired and args.get("session") == SESSION and tool in {"get_window_state", "get_screen_size", "start_session"}:
                self.calls.append((method, params))
                return driver_session_ended_refusal(tool, SESSION)
            return await super().request(method, params)

    holder["driver"] = driver = RetiringDriver(policy)
    await server.call_tool("list_windows", {"session": SESSION, "pid": 41})
    driver.retired = True
    result = await server.select_file(_arguments(selection_root), _attempt())
    assert result["structuredContent"] == _HANDOFF
    observed = [p["arguments"]["session"] for _, p in driver.calls if p["name"] == "get_window_state"]
    original, renamed = observed
    assert original == SESSION and renamed.startswith(SESSION + "-")
    assert renamed == driver.last_policy["session"]
    assert sum(p["name"] == "select_file" for _, p in driver.calls) == 1
    await server.close()


@pytest.mark.skipif(NODE is None, reason="Node.js is required")
@pytest.mark.parametrize("readable,selection_refused", [(False, None), (True, None), (True, "path"), (True, "native")])
@pytest.mark.asyncio
async def test_sdk_manual_picker_wait_has_one_notice_and_fresh_readback(monkeypatch, selection_root, readable, selection_refused):
    server, holder, policy = _server(monkeypatch, selection_root)
    driver = holder["driver"]
    driver.readable = readable
    monkeypatch.setattr(computer_script_interactions, "_sleep_before_probe", AsyncMock())
    notices = []

    async def deliver(_context, _kind, text, **kwargs):
        notices.append(text)
        if len(notices) == 1:
            driver.open = False
        return "delivered"

    arm_manual = ""
    if selection_refused == "path":
        absent = json.dumps(str(selection_root[0].with_name("missing-file")))
        arm_manual = f'try {{ await win.selectFile({absent}); }} catch (e) {{ if (e.code !== "file_path_denied") throw e; }}'
    if selection_refused == "native":
        driver.selection_outcome = {"result": {"isError": True, "structuredContent": {
            "code": "select_file_keyboard_layout_unsupported", "stage": "admission",
            "committed": False, "panel_closed": None, "dispatched": False,
        }}}
        sample = json.dumps(str(selection_root[0]))
        arm_manual = f'try {{ await win.selectFile({sample}); }} catch (e) {{ if (e.code !== "select_file_keyboard_layout_unsupported") throw e; }}'
    async with _harness(driver=server, emit_agent_message=deliver) as harness:
        outcome = await harness.js(f"""
          const app = await computer.app({{bundleId: "com.apple.mail"}});
          const win = await app.window({{windowId: 9}});
          const obs = await win.observe();
          if (!(obs.selectable_file_picker ?? obs.blocked_by_dialog?.selectable_file_picker)) throw Error("no marker");
          {arm_manual}
          await win.waitForDialog(o => o.elements[0].label === "Ready" ? "ready" : "unknown");
        """)
    assert outcome["ok"], outcome
    assert len(notices) == 2  # One prompt and the existing readback confirmation.
    assert driver.entered.is_set() == (selection_refused == "native")
    await server.close()


@pytest.mark.asyncio
async def test_audit_rotates_with_private_mode(monkeypatch, selection_root):
    server, holder, policy = _server(monkeypatch, selection_root)
    monkeypatch.setattr(selection, "APPLICATION_LOG_MAX_BYTES", 400)
    monkeypatch.setattr(selection, "APPLICATION_LOG_BACKUP_COUNT", 1)
    for _ in range(5):
        holder["driver"].open = True
        assert (await server.select_file(_arguments(selection_root), _attempt()))["structuredContent"] == _HANDOFF
    latest = policy.with_name("select-file-audit.jsonl")
    saved = sorted(latest.parent.glob(f"{latest.name}*"))
    assert [path.name for path in saved] == [latest.name, latest.name + ".1"]
    for path in saved:
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert path.stat().st_size <= 400
        assert str(selection_root[0]) not in path.read_text()
    await server.close()
