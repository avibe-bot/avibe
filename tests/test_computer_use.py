from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from core.computer_use import (
    COMPUTER_USE_STATE_DIR_ENV,
    COMPUTER_USE_APPROVED_TOOL_SNAPSHOTS,
    COMPUTER_USE_TOOL_SNAPSHOT_SHA256,
    COMPUTER_USE_TOOL_NAMES,
    COMPUTER_USE_MACOS_TOOL_NAMES,
    COMPUTER_USE_SESSION_DISPLAY_TOOL_NAMES,
    COMPUTER_USE_WINDOWS_APPROVED_TOOL_SNAPSHOT_SHA256,
    COMPUTER_USE_WINDOWS_TOOL_SNAPSHOT_SHA256,
    ComputerUseStateError,
    SnapshotVerifier,
    desktop_computer_use_dir,
    desktop_computer_use_shell_is_live,
    effective_computer_use_status,
    parse_computer_use_state,
    _is_windows_named_pipe,
)


def _write_state(
    directory: Path,
    *,
    enabled: bool = True,
    state: str = "ready",
    reason: str | None = None,
    snapshot_content: bytes = b'{"tools":[]}\n',
    snapshot_sha256: str | None = None,
) -> tuple[Path, Path]:
    directory.mkdir(parents=True, exist_ok=True)
    snapshot = directory / "tools.json"
    snapshot.write_bytes(snapshot_content)
    digest = snapshot_sha256 or hashlib.sha256(snapshot_content).hexdigest()
    payload = {
        "schema_version": 1,
        "enabled": enabled,
        "state": state,
        "reason": reason,
        "shell_pid": 123,
        "instance_id": "shell-a",
        "generation": 4,
        "driver_version": "0.31.0",
        "tool_snapshot": {"path": str(snapshot), "sha256": digest},
    }
    if state == "ready":
        payload.update(
            {
                "socket_path": str(directory / "driver.sock"),
                "proxy_executable": str(directory / "cua-driver"),
                "host_bundle_id": "bot.avibe.desktop.acceptance",
            }
        )
    state_path = directory / "computer-use.json"
    state_path.write_text(json.dumps(payload), encoding="utf-8")
    return state_path, snapshot


def test_tool_contract_has_exactly_the_approved_29_names() -> None:
    """Protect the reviewed surface from silently widening with upstream."""

    assert len(COMPUTER_USE_TOOL_NAMES) == 29
    assert len(set(COMPUTER_USE_TOOL_NAMES)) == 29
    assert "bring_to_front" in COMPUTER_USE_TOOL_NAMES
    assert {
        "check_permissions",
        "move_cursor",
        "invoke_menu",
    }.isdisjoint(COMPUTER_USE_TOOL_NAMES)
    assert COMPUTER_USE_MACOS_TOOL_NAMES == (*COMPUTER_USE_TOOL_NAMES, "invoke_menu")
    assert len(set(COMPUTER_USE_MACOS_TOOL_NAMES)) == 30


def test_mac_only_extension_preserves_every_released_digest_and_old_metadata() -> None:
    """The new snapshot cannot silently widen old pins or alter the old 29 tools."""
    delivered_bytes = Path(
        "tests/fixtures/computer_use/delivered-tools-v0.31.0-29.json"
    ).read_bytes()
    delivered_digest = hashlib.sha256(delivered_bytes).hexdigest()
    assert delivered_digest == "45e30d82b6744d334029fae30b350a9e611fe5fe6f90b403126f6a4d819dc456"
    old_tools = json.loads(delivered_bytes)["tools"]
    old_names = frozenset(tool["name"] for tool in old_tools)
    assert old_names == frozenset(COMPUTER_USE_TOOL_NAMES)
    for digest in (
        delivered_digest,
        "d46448a2f8a03c7be23d52c8089f5a86b3abb61add102b950170d89cc238a944",
        "20bfe2c6c205c22e35465706736704f5f8effbab88a1e79357646f556d9a5cad",
        "f446154884a6ac3e3126c1d6ca4a886c8d1caea7f41449124a9ad5ca47e9c7fe",
        "1614e37e369df122b2bb74be4d1c790f304c9325d3b57b301deb62f8c11e8fd6",
        "37b99238c5f59a64ddece25467aa51148ac6267baa928cbb5d3404196d9d4c71",
        "0af1e40dbf8d48303c25d969fa54b54ccff5d0c36f2f7966b4f04964c13e5ba0",
    ):
        assert COMPUTER_USE_APPROVED_TOOL_SNAPSHOTS[digest] == old_names
    assert COMPUTER_USE_APPROVED_TOOL_SNAPSHOTS[
        "edf496838092b2fa21807724b30308c4e9a90a404c9a9b7783a299b71e427144"
    ] == old_names - {"bring_to_front"}
    added = frozenset(COMPUTER_USE_SESSION_DISPLAY_TOOL_NAMES)
    current_tools = json.loads(Path("desktop/cua-driver/tools-v0.31.0.json").read_bytes())["tools"]
    assert len(current_tools) == 32
    assert "set_agent_cursor_enabled" not in {tool["name"] for tool in current_tools}
    assert [tool for tool in current_tools if tool["name"] not in {"invoke_menu", *added}] == old_tools
    # The menu-only snapshot of gh-v3.2.12rc1-rc9 is shipped again as a selectable pair.
    menu_bytes = Path("desktop/cua-driver/menu/tools-v0.31.0.json").read_bytes()
    menu_digest = hashlib.sha256(menu_bytes).hexdigest()
    assert menu_digest == "3fe24ebf57c56f778e91cdba2ec77d4c3882e68477acb4919c6d3a25374eba97"
    assert COMPUTER_USE_APPROVED_TOOL_SNAPSHOTS[menu_digest] == frozenset(COMPUTER_USE_MACOS_TOOL_NAMES)
    assert [tool for tool in current_tools if tool["name"] not in added] == json.loads(menu_bytes)["tools"]
    windows_bytes = Path("desktop/cua-driver/tools-windows-v0.31.0.json").read_bytes()
    windows_digest = hashlib.sha256(windows_bytes).hexdigest()
    assert windows_digest == COMPUTER_USE_WINDOWS_TOOL_SNAPSHOT_SHA256
    assert COMPUTER_USE_APPROVED_TOOL_SNAPSHOTS[windows_digest] == old_names | added
    assert {tool["name"] for tool in json.loads(windows_bytes)["tools"]} == old_names | added
    released_windows = "73bfd2054d93bbc57e8ee3a6bb99d5ddda0e25cc08a1d0713c5902eb599e9d15"
    assert COMPUTER_USE_APPROVED_TOOL_SNAPSHOTS[released_windows] == old_names
    for digest in (windows_digest, released_windows, "20bfe2c6c205c22e35465706736704f5f8effbab88a1e79357646f556d9a5cad"):
        assert digest in COMPUTER_USE_WINDOWS_APPROVED_TOOL_SNAPSHOT_SHA256


def test_tool_snapshot_digest_matches_core_and_manifest_pins() -> None:
    """Every consumer must approve the exact shipped snapshot bytes."""

    snapshot_path = Path("desktop/cua-driver/tools-v0.31.0.json")
    snapshot_bytes = snapshot_path.read_bytes()
    actual = hashlib.sha256(snapshot_bytes).hexdigest()
    manifest = json.loads(
        Path("desktop/cua-driver/sources.json").read_text(encoding="utf-8")
    )

    assert COMPUTER_USE_APPROVED_TOOL_SNAPSHOTS[
        "d46448a2f8a03c7be23d52c8089f5a86b3abb61add102b950170d89cc238a944"
    ] == frozenset(COMPUTER_USE_TOOL_NAMES)
    assert "27d4b76dcc11094eff496d9bb02d64d2b3ae685e563b5f8ae1a843f9626ddd96" not in COMPUTER_USE_APPROVED_TOOL_SNAPSHOTS
    assert "7fb9414763af068eabd1cb4a371c4ee95160879dc693e5104031e41f118c7259" not in COMPUTER_USE_APPROVED_TOOL_SNAPSHOTS
    assert actual == COMPUTER_USE_TOOL_SNAPSHOT_SHA256
    assert actual == manifest["driver"]["tool_snapshot_sha256"]
    assert "f446154884a6ac3e3126c1d6ca4a886c8d1caea7f41449124a9ad5ca47e9c7fe" in COMPUTER_USE_APPROVED_TOOL_SNAPSHOTS
    assert "1614e37e369df122b2bb74be4d1c790f304c9325d3b57b301deb62f8c11e8fd6" in COMPUTER_USE_APPROVED_TOOL_SNAPSHOTS
    assert "37b99238c5f59a64ddece25467aa51148ac6267baa928cbb5d3404196d9d4c71" in COMPUTER_USE_APPROVED_TOOL_SNAPSHOTS
    assert "0af1e40dbf8d48303c25d969fa54b54ccff5d0c36f2f7966b4f04964c13e5ba0" in COMPUTER_USE_APPROVED_TOOL_SNAPSHOTS
    assert "edf496838092b2fa21807724b30308c4e9a90a404c9a9b7783a299b71e427144" in COMPUTER_USE_APPROVED_TOOL_SNAPSHOTS
    assert COMPUTER_USE_APPROVED_TOOL_SNAPSHOTS[actual] == frozenset(
        (*COMPUTER_USE_MACOS_TOOL_NAMES, *COMPUTER_USE_SESSION_DISPLAY_TOOL_NAMES)
    )

    mutated = bytearray(snapshot_bytes)
    mutated[0] ^= 1
    assert hashlib.sha256(mutated).hexdigest() != COMPUTER_USE_TOOL_SNAPSHOT_SHA256


def test_windows_named_pipe_endpoint_is_valid_schema_v1_state(tmp_path: Path) -> None:
    assert _is_windows_named_pipe(r"\\.\pipe\avibe-cua-shell-a-4")
    assert not _is_windows_named_pipe("\\\\.\\pipe\\")
    assert not _is_windows_named_pipe(r"\\.\pipe\avibe\\foreign")

    payload = {
        "schema_version": 1,
        "enabled": True,
        "state": "ready",
        "reason": None,
        "shell_pid": 123,
        "instance_id": "shell-a",
        "generation": 4,
        "driver_version": "0.31.0",
        "tool_snapshot": {"path": str(tmp_path / "tools.json"), "sha256": "0" * 64},
        "socket_path": r"\\.\pipe\avibe-cua-shell-a-4",
        "proxy_executable": str(tmp_path / "cua-driver.exe"),
        "host_bundle_id": "bot.avibe.desktop",
    }
    state = parse_computer_use_state(payload)
    assert state.socket_path == r"\\.\pipe\avibe-cua-shell-a-4"

    payload["socket_path"] = r"\\.\pipe\avibe\\foreign"
    with pytest.raises(ComputerUseStateError, match="socket_path"):
        parse_computer_use_state(payload)


def test_desktop_state_path_ignores_avibe_home(tmp_path: Path) -> None:
    """A shell-adopted Runtime must find D even under a different AVIBE_HOME."""

    env = {"AVIBE_HOME": str(tmp_path / "runtime-home")}
    assert desktop_computer_use_dir(
        environ=env,
        home=tmp_path / "user",
        platform="darwin",
    ) == tmp_path / "user" / "Library" / "Application Support" / "bot.avibe.desktop"
    env[COMPUTER_USE_STATE_DIR_ENV] = str(tmp_path / "isolated-desktop")
    assert desktop_computer_use_dir(
        environ=env,
        home=tmp_path / "user",
        platform="darwin",
    ) == tmp_path / "isolated-desktop"


@pytest.mark.parametrize(
    ("arrange", "lock_held", "expected"),
    [
        ("missing", True, True),
        ("invalid", True, True),
        ("stopped", True, False),
        ("off", True, True),
        ("ready", False, False),
        ("ready", True, True),
    ],
)
def test_shell_support_follows_live_native_lock_across_optional_state_shapes(
    tmp_path: Path,
    arrange: str,
    lock_held: bool,
    expected: bool,
) -> None:
    """Support follows shell ownership even while the optional feature is off."""

    state_path = tmp_path / "computer-use.json"
    if arrange == "invalid":
        state_path.write_text("{", encoding="utf-8")
    elif arrange != "missing":
        _write_state(
            tmp_path,
            enabled=arrange != "off",
            state="off" if arrange == "off" else arrange,
        )

    assert (
        desktop_computer_use_shell_is_live(
            state_path=state_path,
            shell_lock_held=lambda _path: lock_held,
        )
        is expected
    )


@pytest.mark.parametrize(
    ("arrange", "expected"),
    [
        ("missing", ("off", "never_enabled")),
        ("malformed", ("unavailable", "invalid_state_file")),
        ("newer", ("unavailable", "invalid_state_file")),
        ("off", ("off", "toggle_off")),
        ("snapshot_invalid", ("unavailable", "snapshot_invalid")),
        ("shell_missing", ("unavailable", "shell_not_running")),
        ("stopped", ("unavailable", "shell_not_running")),
        ("needs_permission", ("needs_permission", "screen_recording")),
        ("starting", ("starting", None)),
        ("error", ("error", "endpoint_busy")),
        ("needs_runtime", ("needs_runtime", "runtime_unavailable")),
        ("daemon_unreachable", ("unavailable", "daemon_unreachable")),
        ("ready", ("ready", None)),
    ],
)
def test_effective_status_table_is_total(
    tmp_path: Path,
    arrange: str,
    expected: tuple[str, str | None],
) -> None:
    """Each approved first-match row returns one stable status and reason."""

    state_path = tmp_path / "computer-use.json"
    if arrange == "malformed":
        state_path.write_text("{", encoding="utf-8")
    elif arrange == "newer":
        state_path.write_text('{"schema_version":2}', encoding="utf-8")
    elif arrange != "missing":
        state_name = arrange
        reason = None
        enabled = True
        snapshot_sha = None
        if arrange == "off":
            enabled = False
            state_name = "off"
        elif arrange == "snapshot_invalid":
            state_name = "ready"
            snapshot_sha = "0" * 64
        elif arrange == "shell_missing":
            state_name = "ready"
        elif arrange == "needs_permission":
            reason = "screen_recording"
        elif arrange == "error":
            reason = "endpoint_busy"
        elif arrange == "needs_runtime":
            reason = "runtime_unavailable"
        elif arrange == "daemon_unreachable":
            state_name = "ready"
        _write_state(
            tmp_path,
            enabled=enabled,
            state=state_name,
            reason=reason,
            snapshot_sha256=snapshot_sha,
        )

    lock_held = arrange not in {"shell_missing", "missing"}
    socket_ready = arrange == "ready"
    status = effective_computer_use_status(
        state_path=state_path,
        shell_lock_held=lambda _path: lock_held,
        socket_accepts=lambda _path: socket_ready,
        verifier=SnapshotVerifier(),
    )
    assert (status.status, status.reason) == expected
    expected_enabled = (
        None if arrange in {"malformed", "newer"}
        else arrange not in {"missing", "off"}
    )
    assert status.enabled is expected_enabled
    assert status.as_dict()["enabled"] is expected_enabled


def test_profile_marker_names_frozen_approved_snapshots_on_both_platforms() -> None:
    """A Runtime advertising a marker must approve exactly the bytes a shell sends for it."""
    from core.computer_use import COMPUTER_USE_TOOL_PROFILE, COMPUTER_USE_TOOL_PROFILE_SNAPSHOTS

    frozen = COMPUTER_USE_TOOL_PROFILE_SNAPSHOTS[COMPUTER_USE_TOOL_PROFILE]
    shipped = {
        "macos": hashlib.sha256(Path("desktop/cua-driver/tools-v0.31.0.json").read_bytes()).hexdigest(),
        "windows": hashlib.sha256(Path("desktop/cua-driver/tools-windows-v0.31.0.json").read_bytes()).hexdigest(),
    }
    assert shipped == dict(frozen), (
        "The current snapshot changed: add a new profile marker and keep the "
        f"{COMPUTER_USE_TOOL_PROFILE!r} pair as frozen files."
    )
    assert (COMPUTER_USE_TOOL_SNAPSHOT_SHA256, COMPUTER_USE_WINDOWS_TOOL_SNAPSHOT_SHA256) == (
        frozen["macos"], frozen["windows"]
    )
    for digest in frozen.values():
        assert digest in COMPUTER_USE_APPROVED_TOOL_SNAPSHOTS
    assert frozen["windows"] in COMPUTER_USE_WINDOWS_APPROVED_TOOL_SNAPSHOT_SHA256
    # The shell's frozen copy is bound to the same shipped bytes by the
    # runtime-host test shipped_current_files_are_the_frozen_session_display_v1_pair.


def test_desktop_control_profile_pins_current_snapshot_and_retains_v1_approval() -> None:
    """mac-desktop-control-v2 pins the drag-capable snapshot while v1 remains approved."""
    from core.computer_use import (
        COMPUTER_USE_DESKTOP_PROFILE,
        COMPUTER_USE_DESKTOP_SNAPSHOT_SHA256,
        COMPUTER_USE_TOOL_PROFILE_SNAPSHOTS,
    )

    manifest = json.loads(Path("desktop/cua-driver/sources.json").read_text(encoding="utf-8"))
    desktop_profile = manifest["driver"]["macos"]["desktop_control_profile"]
    shipped_digest = hashlib.sha256(
        (Path("desktop/cua-driver") / desktop_profile["tool_snapshot"]).read_bytes()
    ).hexdigest()
    assert COMPUTER_USE_DESKTOP_PROFILE == "mac-desktop-control-v2"
    assert shipped_digest == COMPUTER_USE_DESKTOP_SNAPSHOT_SHA256
    assert shipped_digest == desktop_profile["tool_snapshot_sha256"]
    assert COMPUTER_USE_TOOL_PROFILE_SNAPSHOTS["mac-desktop-control-v2"]["macos"] == shipped_digest
    v1_digest = "ea6792faad8df794862b89393f62608912cced1f39a3aa851432106cd8f352f6"
    assert COMPUTER_USE_TOOL_PROFILE_SNAPSHOTS["mac-desktop-control-v1"]["macos"] == v1_digest
    assert shipped_digest != v1_digest
    assert COMPUTER_USE_APPROVED_TOOL_SNAPSHOTS[shipped_digest] == COMPUTER_USE_APPROVED_TOOL_SNAPSHOTS[v1_digest]
