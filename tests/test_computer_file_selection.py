"""Managed file selection against an approved synthetic driver on test-owned state."""

from __future__ import annotations

import asyncio
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import stat
import threading
from unittest.mock import AsyncMock

import pytest

from config.v2_config import V2Config
from core import computer_file_selection as selection, computer_server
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

    async def request(self, method, params):
        name, args = params["name"], params["arguments"]
        if name not in {"select_file", "get_window_state"}:
            return await super().request(method, params)
        self.calls.append((method, params))
        if name == "get_window_state":
            if self.open:
                data = {"blocked_by_dialog": {
                    "kind": "app_dialog", "owner": "Mail", "next_action": "human_action_required",
                    "identity": {"pid": 41, "window_id": 14, "space_id": 3}, "file_picker": self.picker,
                }, "observation_only": True, "elements": [{"element_token": "blocked-native-token"}]}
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
        assert self.last_policy["session"] == args["session"]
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
    config = selection.get_config_path()
    V2Config.default().save(config)
    # The CI scratch anchor may be under a system-writable /tmp. Only trust
    # the fixture's already-created parent chain; all fixture contents still
    # run the production mode, type, hardlink, and no-follow checks.
    trusted_directory_ids = {(p.stat().st_dev, p.stat().st_ino) for p in home.parents}
    verify = selection._verify_entry

    def verify_test_entry(fd, *, directory):
        info = os.fstat(fd)
        if directory and (info.st_dev, info.st_ino) in trusted_directory_ids:
            return info
        return verify(fd, directory=directory)

    monkeypatch.setattr(selection, "_verify_entry", verify_test_entry)
    sample = downloads / "fixture.txt"
    sample.write_text("synthetic bytes", encoding="utf-8")
    return sample, config, state


def _server(monkeypatch, root, *, with_picker=True):
    _sample, _config, state_dir = root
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
    assert audit[-1]["root"] == "Downloads" and audit[-1]["outcome"] == "handoff_unverified"
    assert audit[-1]["turn"] == "turn-1" and audit[-1]["pid"] == _TARGET["pid"]
    assert audit[-1]["path_sha256"] == hashlib.sha256(args["path"].encode()).hexdigest()
    assert args["path"] not in json.dumps(audit) and "synthetic bytes" not in json.dumps(audit)
    assert not server._sessions[SESSION].observed_windows
    await server.close()


@pytest.mark.parametrize("case", ["old_driver", "unknown_picker", "wrong_space", "different_sheet", "new_generation", "folders_off"])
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
    elif case == "folders_off":
        config = V2Config.load(selection_root[1])
        config.runtime.computer_use_file_folders = []
        config.save(selection_root[1])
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
    assert concurrent["structuredContent"]["code"] == "target_busy"
    new_action = await server.call_tool("bring_to_front", {**_TARGET, "session": "another"})
    assert new_action["structuredContent"]["code"] == "target_busy"
    driver.release.set()
    await asyncio.gather(*server._selection_tasks)
    if interrupt != "caller":
        assert (await request)["structuredContent"]["params"]["committed"] is False
    assert [row["outcome"] for row in _audit(policy)] == ["target_busy", "file_selection_interrupted"]
    await server.close()


@pytest.mark.asyncio
async def test_transport_loss_blocks_replacement_until_daemon_generation_changes(monkeypatch, selection_root):
    server, holder, policy = _server(monkeypatch, selection_root)
    holder["driver"].selection_outcome = computer_server.UpstreamUnavailable(f"interrupted at {selection_root[0]}")
    first = await server.select_file(_arguments(selection_root), _attempt())
    assert first["structuredContent"]["params"]["committed"] is None
    assert "dispatched" not in first["structuredContent"] and str(selection_root[0]) not in json.dumps(first)
    holder["driver"] = replacement = _PickerDriver(policy)
    second = await server.select_file(_arguments(selection_root), _attempt())
    assert second["structuredContent"]["code"] == "file_selection_outcome_unknown"
    assert not replacement.entered.is_set()
    fenced = await server.call_tool("bring_to_front", {**_TARGET, "session": "another"})
    assert fenced["structuredContent"]["code"] == "target_busy"
    holder["state"] = replace(holder["state"], generation=holder["state"].generation + 1)
    holder["driver"] = _PickerDriver(policy)
    assert (await server.select_file(_arguments(selection_root), _attempt()))["structuredContent"] == _HANDOFF
    await server.close()


@pytest.mark.parametrize("name", ["../outside", "./fixture.txt", ".secret", "credential.pem", "dir", "link", "linked", "unsafe/file", "profile/file", "fifo"])
def test_file_admission_denies_traversal_aliases_and_unsafe_objects(selection_root, name):
    fixture = selection_root[0]
    root = fixture.parent
    (root / "dir").mkdir()
    (root / "link").symlink_to(fixture)
    (root / "linked").write_text("test")
    os.link(root / "linked", root / "hardlink")
    (root / "unsafe").mkdir(mode=0o777)
    (root / "unsafe").chmod(0o777)
    (root / "unsafe" / "file").write_text("test")
    (root / "profile").mkdir()
    (root / "profile" / "Local State").write_text("test")
    (root / "profile" / "file").write_text("test")
    os.mkfifo(root / "fifo")
    with pytest.raises(selection.FileSelectionRefused, match="file_path_denied"):
        parts = selection.selection_path_parts(f"{root}/{name}")
        selection.FileSelectionPolicy.load().root_for(parts)
        with selection.open_selection(parts):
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
async def test_scope_for_custom_roots_is_checked_on_save_and_again_at_selection(
    monkeypatch, selection_root, sqlite_schema_db_factory,
):
    from vibe import api
    from vibe.authorization import instance_owner_context
    from vibe.system_secrets import SystemSecretStore

    original, config_path, state = selection_root
    custom = original.parents[1] / "Video Projects"
    custom.mkdir()
    file = custom / "example.mp4"
    file.write_bytes(b"example")
    targets = custom / "allowed", custom / "alias", original.parents[1] / "Library", custom / "profile"
    targets[0].mkdir()
    targets[1].symlink_to(targets[0], target_is_directory=True)
    targets[2].mkdir()
    targets[3].mkdir()
    (targets[3] / "Local State").write_text("profile marker")
    sqlite_schema_db_factory(state / "state" / "vibe.sqlite")
    monkeypatch.setattr(SystemSecretStore, "prepare_live", lambda _self, _edits: {})
    owner = instance_owner_context()

    def save(folder):
        return api.save_config(
            {"runtime": {"computer_use_file_folders": [str(folder)]}},
            computer_file_folders_choice=True, user_context=owner,
        )

    for denied in (targets[1], targets[2], targets[3], file):
        with pytest.raises(selection.FileSelectionFolderError, match="safe local directory"):
            save(denied)
    save(custom)
    assert V2Config.load(config_path).runtime.computer_use_file_folders == [str(custom)]
    server, holder, policy = _server(monkeypatch, selection_root)
    result = await server.select_file({**_arguments(selection_root), "path": str(file)}, _attempt())
    assert result["structuredContent"] == _HANDOFF
    assert holder["driver"].last_policy["allowed_roots"] == [str(custom)]
    root_id = _audit(policy)[0]["root"]
    assert root_id == "custom:" + hashlib.sha256(str(custom).encode()).hexdigest()
    assert str(custom) not in json.dumps(_audit(policy))
    # A folder replacement cannot carry an earlier authorization to a new location.
    moved = custom.with_name("Moved Projects")
    custom.rename(moved)
    custom.symlink_to(moved, target_is_directory=True)
    holder["driver"].open = True
    denied = await server.select_file({**_arguments(selection_root), "path": str(file)}, _attempt())
    assert denied["structuredContent"]["code"] == "file_path_denied"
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
        assert not pending.done()
    finally:
        release.set()
    outcome = await pending
    assert outcome["structuredContent"]["code"] == "file_selection_interrupted"
    assert not holder["driver"].entered.is_set() and not policy.exists()
    assert _audit(policy)[0]["committed"] is False
    await server.close()


@pytest.mark.asyncio
async def test_delayed_policy_cleanup_cannot_unlink_a_newer_revision(selection_root):
    _file, _config, state = selection_root
    state_path = state / "computer-use.json"
    policy = selection.FileSelectionPolicy.load()
    old, newer = _attempt(), _attempt()
    old.bind_loop()
    newer.bind_loop()
    await asyncio.to_thread(old.publish, state_path, policy, SESSION)
    current = await asyncio.to_thread(newer.publish, state_path, policy, SESSION)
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
