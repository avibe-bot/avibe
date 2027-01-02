from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
from runpy import run_path
import shutil
import subprocess
import sys
import tarfile

import pytest
import yaml

from core.computer_use import COMPUTER_USE_SESSION_DISPLAY_TOOL_NAMES as SESSION_DISPLAY_TOOLS

from scripts import desktop_release


_SCRIPT = run_path(
    str(Path(__file__).parents[1] / "desktop/scripts/prepare-cua-driver.py")
)


def windows_pe_bytes() -> bytes:
    """A bounded AMD64 PE32+ fixture for packaging checks, not executable code."""
    image = bytearray(512)
    image[:2] = b"MZ"
    image[60:64] = (64).to_bytes(4, "little")
    image[64:68] = b"PE\x00\x00"
    image[68:70] = (0x8664).to_bytes(2, "little")
    image[70:72] = (1).to_bytes(2, "little")
    image[84:86] = (112).to_bytes(2, "little")
    image[86:88] = (0x0002).to_bytes(2, "little")
    image[88:90] = (0x020B).to_bytes(2, "little")
    return bytes(image)


@pytest.mark.parametrize("case", ["amd64", "arm64", "x86", "dll", "dos", "signature", "truncated", "optional"])
def test_windows_driver_requires_an_amd64_pe_executable(tmp_path: Path, case: str) -> None:
    """A renamed ARM64/32-bit/DLL or malformed build must never enter x64 resources."""
    image = bytearray(windows_pe_bytes())
    if case in {"arm64", "x86"}:
        image[68:70] = (0xAA64 if case == "arm64" else 0x014C).to_bytes(2, "little")
    elif case == "dll":
        image[86:88] = (0x2002).to_bytes(2, "little")
    elif case == "dos":
        image[:2] = b"no"
    elif case == "signature":
        image[64:68] = b"nope"
    elif case == "truncated":
        image = image[:90]
    elif case == "optional":
        image[88:90] = (0x010B).to_bytes(2, "little")
    binary = tmp_path / "cua-driver.exe"
    binary.write_bytes(image)
    if case == "amd64":
        desktop_release.verify_windows_driver_pe(binary)
    else:
        with pytest.raises(ValueError, match="PE"):
            desktop_release.verify_windows_driver_pe(binary)


@pytest.mark.parametrize(
    "asset",
    [
        "windows_snapshot", "desktop_policy", "desktop_snapshot", "windows_desktop_policy", "windows_desktop_snapshot",
        "file_picker_policy", "file_picker_snapshot",
    ],
)
def test_pinned_asset_hash_survives_git_autocrlf_checkout(tmp_path: Path, asset: str) -> None:
    """Git's Windows checkout filter must preserve the bytes pinned by the manifest."""
    root = Path(__file__).parents[1]
    manifest = _SCRIPT["load_manifest"]()
    profile = manifest["driver"]["macos"]["desktop_control_profile"]
    win_profile = manifest["driver"]["windows"]["desktop_control_profile"]
    picker = manifest["driver"]["macos"]["file_picker_profile"]
    filename, expected_digest = {
        "windows_snapshot": ("tools-windows-v0.31.0.json", manifest["driver"]["windows"]["tool_snapshot_sha256"]),
        "desktop_policy": (profile["policy"], profile["policy_sha256"]),
        "desktop_snapshot": (profile["tool_snapshot"], profile["tool_snapshot_sha256"]),
        "windows_desktop_policy": (win_profile["policy"], win_profile["policy_sha256"]),
        "windows_desktop_snapshot": (win_profile["tool_snapshot"], win_profile["tool_snapshot_sha256"]),
        "file_picker_policy": (picker["policy"], picker["policy_sha256"]),
        "file_picker_snapshot": (picker["tool_snapshot"], picker["tool_snapshot_sha256"]),
    }[asset]
    relative = Path("desktop/cua-driver") / filename
    snapshot = tmp_path / relative
    snapshot.parent.mkdir(parents=True)
    shutil.copyfile(root / ".gitattributes", tmp_path / ".gitattributes")
    shutil.copyfile(root / relative, snapshot)
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    command = ["git", "-C", str(tmp_path), "-c", "core.autocrlf=true"]
    subprocess.run([*command, "add", ".gitattributes", relative.as_posix()], check=True)
    snapshot.unlink()
    subprocess.run([*command, "checkout-index", "--all", "--force"], check=True)
    assert _SCRIPT["digest"](snapshot) == expected_digest
    assert snapshot.read_bytes() == (root / relative).read_bytes()



def test_file_picker_snapshot_preserves_the_standalone_agent_surface() -> None:
    from types import SimpleNamespace

    from core.computer_server import _load_snapshot
    from core.computer_use import COMPUTER_USE_DESKTOP_SNAPSHOT_SHA256, COMPUTER_USE_FILE_PICKER_SNAPSHOT_SHA256

    def surface(path, digest):
        state = SimpleNamespace(daemon_key=("fixture", 1), tool_snapshot=SimpleNamespace(path=path, sha256=digest))
        return _load_snapshot(state)

    old = surface(_SCRIPT["DESKTOP_CONTROL_SNAPSHOT"], COMPUTER_USE_DESKTOP_SNAPSHOT_SHA256)
    new = surface(_SCRIPT["FILE_PICKER_SNAPSHOT"], COMPUTER_USE_FILE_PICKER_SNAPSHOT_SHA256)
    assert new.tools == old.tools
    assert "select_file" not in {tool["name"] for tool in new.tools}


def test_windows_documentation_is_utf8_even_under_a_legacy_locale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Use real subprocess decoding; CP1252 must not corrupt the pinned schema descriptions."""
    tools = json.loads(_SCRIPT["WINDOWS_TOOL_SNAPSHOT"].read_text(encoding="utf-8"))["tools"]
    docs = {"tools": [{"name": tool["name"], "input_schema": tool["inputSchema"]} for tool in tools]}
    docs_path = tmp_path / "docs.json"
    docs_path.write_text(json.dumps(docs, ensure_ascii=False), encoding="utf-8")
    assert any(byte >= 128 for byte in docs_path.read_bytes())
    version_path = tmp_path / "version.txt"
    version_path.write_bytes(b"cua-driver 0.31.0\n")
    original = subprocess.check_output

    def invoke(command: list[str], **kwargs: object) -> str:
        path = version_path if command[1:] == ["--version"] else docs_path
        return original([
            sys.executable, "-c", "import pathlib,sys; sys.stdout.buffer.write(pathlib.Path(sys.argv[1]).read_bytes())", str(path),
        ], **kwargs)

    # Exercise the legacy Windows default independent of this test host's locale.
    monkeypatch.setattr(subprocess, "_text_encoding", lambda: "cp1252")
    monkeypatch.setattr(subprocess, "check_output", invoke)
    monkeypatch.setitem(
        _SCRIPT["verify_windows_built_contract"].__globals__,
        "run_path",
        lambda _path: {"run_tools_list": lambda *_args, **_kwargs: (
            {"result": {"tools": tools}},
            b"",
            b"",
        )},
    )
    _SCRIPT["verify_windows_built_contract"](tmp_path / "cua-driver.exe")


def test_windows_snapshot_keeps_legacy_policy_but_not_macos_input_schemas() -> None:
    manifest = json.loads(_SCRIPT["SOURCES"].read_text(encoding="utf-8"))
    snapshot = _SCRIPT["load_windows_snapshot"](manifest)
    tools = {tool["name"]: tool for tool in snapshot["tools"]}
    assert len(tools) == 31
    assert "invoke_menu" not in tools
    assert set(SESSION_DISPLAY_TOOLS) <= set(tools)
    assert "delivery_mode" in tools["click"]["inputSchema"]["properties"]
    assert "click_mode" not in tools["click"]["inputSchema"]["properties"]
    assert "path" in tools["launch_app"]["inputSchema"]["properties"]
    assert snapshot["target"] == "x86_64-pc-windows-msvc"


@pytest.mark.parametrize("mutation", [None, "macos-inputs", "missing-tool", "version"])
def test_windows_built_contract_checks_all_allowed_tool_schemas(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, mutation: str | None,
) -> None:
    """The macOS-only raw-click check cannot validate the Windows surface."""
    snapshot_path = _SCRIPT["TOOL_SNAPSHOT"] if mutation == "macos-inputs" else _SCRIPT["WINDOWS_TOOL_SNAPSHOT"]
    tools = json.loads(snapshot_path.read_text())["tools"]
    docs = {"tools": [{"name": tool["name"], "input_schema": tool["inputSchema"]} for tool in tools]}
    if mutation == "missing-tool":
        docs["tools"].pop()

    def output(command: list[str], **kwargs: object) -> str:
        if command[1:] == ["--version"]:
            return "cua-driver 0.47.8" if mutation == "version" else "cua-driver 0.31.0\n"
        assert command[1:] == ["dump-docs", "--type", "mcp"]
        assert kwargs["stderr"] is None
        return json.dumps(docs)

    monkeypatch.setattr(subprocess, "check_output", output)
    actual_tools = tools[:-1] if mutation == "missing-tool" else tools
    monkeypatch.setitem(
        _SCRIPT["verify_windows_built_contract"].__globals__,
        "run_path",
        lambda _path: {"run_tools_list": lambda *_args, **_kwargs: (
            {"result": {"tools": actual_tools}},
            b"",
            b"",
        )},
    )
    if mutation:
        with pytest.raises(ValueError, match="Windows Cua Driver"):
            _SCRIPT["verify_windows_built_contract"](tmp_path / "cua-driver.exe")
    else:
        _SCRIPT["verify_windows_built_contract"](tmp_path / "cua-driver.exe")


@pytest.mark.parametrize("target", ["x86_64-pc-windows-msvc", "aarch64-apple-darwin", "x86_64-apple-darwin"])
def test_source_build_selects_only_the_pinned_driver_and_native_suffix(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, target: str,
) -> None:
    """Windows cargo output has .exe; macOS keeps its existing command and path."""
    script = _SCRIPT["build_driver"].__globals__
    monkeypatch.setitem(script, "ROOT", tmp_path)
    commands: list[list[str]] = []
    checked: list[tuple[Path, str]] = []
    built = tmp_path / "target/cua-driver-patched" / target / "release" / (
        "cua-driver.exe" if target == "x86_64-pc-windows-msvc" else "cua-driver"
    )

    def cargo(command: list[str], **kwargs: object) -> None:
        commands.append(command)
        assert kwargs["cwd"] == tmp_path / "source/libs/cua-driver/rust"
        assert kwargs["env"]["CARGO_INCREMENTAL"] == "0"
        assert kwargs["env"]["CARGO_TARGET_DIR"] == str(tmp_path / "target/cua-driver-patched")
        built.parent.mkdir(parents=True)
        built.write_bytes(b"compiler fixture")

    monkeypatch.setattr(subprocess, "run", cargo)
    monkeypatch.setitem(script, "verify_architecture", lambda binary, triple: checked.append((binary, triple)))
    result = _SCRIPT["build_driver"]({}, tmp_path / "source", target)
    assert result == built
    assert commands == [["cargo", "build", "--locked", "--release", "-p", "cua-driver", "--bin", "cua-driver", "--target", target]]
    assert checked == [(built, target)]


def test_windows_preparation_uses_full_patch_without_macos_signing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """A Windows prepare/reuse must keep the source-build provenance and skip codesign."""
    target = "x86_64-pc-windows-msvc"
    manifest = _SCRIPT["load_manifest"]()
    patch = Path("desktop/cua-driver") / manifest["driver"]["windows"]["patch"]["file"]
    built = tmp_path / "cua-driver.exe"
    built.write_bytes(windows_pe_bytes())
    script = _SCRIPT["prepare"].__globals__
    events: list[str] = []
    monkeypatch.setitem(script, "extract_driver_source", lambda *_: tmp_path / "source")

    def apply(*_: object) -> Path:
        events.append("full-patch")
        return patch

    def build(*args: object) -> Path:
        assert args[-1] == target
        events.append("build")
        return built

    monkeypatch.setitem(script, "apply_driver_patch", apply)
    monkeypatch.setitem(script, "build_driver", build)
    monkeypatch.setitem(script, "verify_windows_built_contract", lambda _: events.append("windows-contract"))
    monkeypatch.setitem(
        script,
        "verify_windows_desktop_control_contract",
        lambda _: events.append("windows-desktop-contract"),
    )
    monkeypatch.setitem(script, "sign_adhoc", lambda _: pytest.fail("Windows must not be signed"))
    monkeypatch.setitem(script, "verify_code_signature", lambda _: pytest.fail("Windows must not use codesign"))
    monkeypatch.setitem(script, "verify_built_contract", lambda _: pytest.fail("Windows must not use macOS schemas"))
    output = _SCRIPT["prepare"](target, source_archive=tmp_path / "source.tar.gz", output_dir=tmp_path / "binaries")
    assert output.name == "cua-driver-x86_64-pc-windows-msvc.exe"
    assert events == [
        "full-patch", "full-patch", "full-patch", "full-patch", "full-patch",
        "build", "windows-contract", "windows-desktop-contract",
    ]
    provenance_path = output.with_name(output.name + ".provenance.json")
    provenance = desktop_release.driver_provenance(target, output, provenance_path, packaged_driver=output)
    assert provenance["schema_version"] == 2
    assert provenance["build_origin"] == "repository_patch_built"
    assert provenance["tool_snapshot_sha256"] == manifest["driver"]["windows"]["tool_snapshot_sha256"]
    assert provenance["patch_sha256"] == manifest["driver"]["windows"]["patch"]["sha256"]
    assert provenance["patch_order"] == manifest["driver"]["windows"]["patch_order"]
    assert provenance["patch_chain"] == manifest["driver"]["windows"]["patches"]
    assert "packaged_cdhash" not in provenance
    deferred = _SCRIPT["prepare"](
        target,
        source_archive=tmp_path / "source.tar.gz",
        output_dir=tmp_path / "deferred",
        verify_windows_contract=False,
    )
    assert deferred.name == "cua-driver-x86_64-pc-windows-msvc.exe"
    assert events[-6:] == ["full-patch", "full-patch", "full-patch", "full-patch", "full-patch", "build"]
    assert _SCRIPT["prepare"](target, output_dir=output.parent, reuse=True) == output
    assert events == [
        "full-patch", "full-patch", "full-patch", "full-patch", "full-patch", "build", "windows-contract", "windows-desktop-contract",
        "full-patch", "full-patch", "full-patch", "full-patch", "full-patch", "build", "windows-contract", "windows-desktop-contract",
    ]
    output.write_bytes(b"wrong executable")
    _SCRIPT["prepare"](target, source_archive=tmp_path / "source.tar.gz", output_dir=output.parent, reuse=True)
    assert events[-4:] == ["full-patch", "build", "windows-contract", "windows-desktop-contract"]


@pytest.mark.parametrize("target", ["aarch64-pc-windows-msvc", "x86_64-unknown-linux-gnu"])
def test_preparation_rejects_unapproved_targets_before_staging(tmp_path: Path, target: str) -> None:
    with pytest.raises(ValueError, match="unsupported"):
        _SCRIPT["prepare"](target, output_dir=tmp_path / "binaries")
    assert not (tmp_path / "binaries").exists()


def test_managed_policy_matches_the_pinned_tool_snapshot() -> None:
    """Release preparation rejects policy drift before any driver is packaged."""

    _SCRIPT["verify_managed_policy_surface"]()


def test_platform_policy_sources_add_only_the_macos_menu_command() -> None:
    """A shared policy would expose the new command on Windows or omit it on Mac."""
    manifest = json.loads(_SCRIPT["SOURCES"].read_text(encoding="utf-8"))
    policy_root = _SCRIPT["SOURCES"].parent
    assert manifest["managed_policy"] == "policy-macos.yaml"
    assert manifest["driver"]["windows"]["managed_policy"] == "policy.yaml"
    legacy = policy_root / manifest["driver"]["windows"]["managed_policy"]
    macos = policy_root / manifest["managed_policy"]
    windows_names = yaml.safe_load(legacy.read_text(encoding="utf-8"))["allow"]["tools"]
    macos_names = yaml.safe_load(macos.read_text(encoding="utf-8"))["allow"]["tools"]
    released = policy_root / "legacy" / "policy.yaml"
    released_names = yaml.safe_load(released.read_text(encoding="utf-8"))["allow"]["tools"]
    assert len(released_names) == 29
    assert "invoke_menu" not in released_names
    assert windows_names == [*released_names, *SESSION_DISPLAY_TOOLS]
    assert macos_names == [*released_names, "invoke_menu", *SESSION_DISPLAY_TOOLS]
    # Policies are not LF-only Git resources; Windows may check them out as
    # CRLF. Preserve their exact content while accepting checkout line endings.
    assert hashlib.sha256(released.read_text(encoding="utf-8").encode("utf-8")).hexdigest() == (
        "8960af7f5151efdbf214ab154e47c5231b9683d2f9b9b5c9c6612df1f24e347b"
    )


@pytest.mark.parametrize("mutation", ["missing", "duplicate", "macos-command", "macos-source", "missing-source"])
def test_windows_manifest_consumer_rejects_policy_drift(monkeypatch, tmp_path, mutation):
    """Validate actual Windows metadata against its policy, not the Mac default."""
    manifest = json.loads(_SCRIPT["SOURCES"].read_text(encoding="utf-8"))
    if mutation in {"macos-source", "missing-source"}:
        manifest["driver"]["windows"]["managed_policy"] = (
            "policy-macos.yaml" if mutation == "macos-source" else None
        )
    else:
        policy = yaml.safe_load((_SCRIPT["SOURCES"].parent / "policy.yaml").read_text(encoding="utf-8"))
        names = policy["allow"]["tools"]
        if mutation == "missing":
            names.pop()
        elif mutation == "duplicate":
            names.append(names[-1])
        else:
            names.append("invoke_menu")
        path = tmp_path / "policy.yaml"
        path.write_text(yaml.safe_dump(policy), encoding="utf-8")
        monkeypatch.setitem(_SCRIPT["load_windows_snapshot"].__globals__, "WINDOWS_POLICY", path)
    with pytest.raises(ValueError, match="policy|Windows Cua Driver source manifest"):
        _SCRIPT["load_windows_snapshot"](manifest)


def test_macos_snapshot_keeps_all_delivered_tool_metadata() -> None:
    """The new command must not rewrite schemas, risk, annotations or old routing."""
    snapshot = json.loads(_SCRIPT["TOOL_SNAPSHOT"].read_text(encoding="utf-8"))
    previous = [
        tool for tool in snapshot["tools"]
        if tool["name"] not in {"invoke_menu", *SESSION_DISPLAY_TOOLS}
    ]
    assert len(previous) == 29
    canonical = json.dumps(previous, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
    # Delivered C1/D's complete 29 definitions, normalized only for JSON key order.
    assert hashlib.sha256(canonical.encode("utf-8")).hexdigest() == (
        "a238925b25e397a564223b809c7ddeac0ac744f064b03461f3624fc95df185d3"
    )


def test_patched_source_manifest_hash_locks_the_divergence() -> None:
    manifest = _SCRIPT["load_manifest"]()
    driver = manifest["driver"]
    patch = Path("desktop/cua-driver") / driver["patch"]["file"]
    snapshot = json.loads(
        (Path("desktop/cua-driver") / manifest["tool_snapshot"]).read_text()
    )

    assert (
        driver["patch"]["contract"]
        == ("click.click_mode=raw; embedded parent-liveness cleanup; "
        "running launch_app uses kAEReopenApplication ('rapp') without activation; "
        "cold and new-instance launch use 'oapp'; "
        "bounded AX window resolution and unresolved-dialog diagnostics; "
        "recovery is observation-only and grants no input authorization; "
        "exact-window one-call macOS invoke_menu with application-branch ownership proof, "
        "per-hop readiness, desktop-action coordination and desktop-input authorization")
    )
    assert driver["patch"]["upstream_refs"]
    assert driver["patch"]["upgrade_plan"]
    assert _SCRIPT["digest"](patch) == driver["patch"]["sha256"]
    assert snapshot["patch_sha256"] == driver["patch"]["sha256"]


def test_desktop_control_uses_a_separate_macos_profile_and_patch_chain() -> None:
    manifest = _SCRIPT["load_manifest"]()
    driver = manifest["driver"]
    macos_chain = _SCRIPT["patch_chain_for_target"](manifest, "aarch64-apple-darwin")
    windows_chain = _SCRIPT["patch_chain_for_target"](manifest, "x86_64-pc-windows-msvc")
    desktop_patch = "patches/0003-macos-desktop-control.patch"
    dialog_patch = "patches/0004-macos-dialog-evidence.patch"
    consent_patch = "patches/0005-macos-desktop-instance-consent.patch"
    continuation_patch = "patches/0006-macos-dialog-continuation.patch"
    hit_test_patch = "patches/0008-macos-desktop-hit-test.patch"
    typing_patch = "patches/0009-macos-desktop-typing.patch"
    picker_patch = "patches/0011-macos-select-file.patch"
    observe_stability_patch = "patches/0012-macos-desktop-observe-stability.patch"
    assert [entry["file"] for entry in macos_chain] == [
        driver["patch"]["file"], desktop_patch, dialog_patch, consent_patch, continuation_patch, hit_test_patch,
        typing_patch, picker_patch, observe_stability_patch,
    ]
    assert {desktop_patch, dialog_patch, consent_patch, continuation_patch, hit_test_patch, typing_patch, picker_patch}.isdisjoint(
        entry["file"] for entry in windows_chain
    )
    base = Path("desktop/cua-driver")
    snapshot = json.loads((base / manifest["tool_snapshot"]).read_text())
    assert {"get_avibe_desktop_state", "avibe_desktop_input"}.isdisjoint(
        entry["name"] for entry in snapshot["tools"]
    )
    desktop = json.loads((base / driver["macos"]["desktop_control_profile"]["tool_snapshot"]).read_text())
    assert desktop["tools"][:-2] == snapshot["tools"]
    assert {entry["name"] for entry in desktop["tools"][-2:]} == {
        "get_avibe_desktop_state", "avibe_desktop_input",
    }

    picker = json.loads((base / driver["macos"]["file_picker_profile"]["tool_snapshot"]).read_text())
    assert picker["tools"][:-1] == desktop["tools"]
    assert picker["tools"][-1]["name"] == "select_file"

    win_desktop_patch = "patches/0007-windows-desktop-control.patch"
    win_capture_patch = "patches/0010-windows-window-capture.patch"
    win_observe_stability_patch = "patches/0013-windows-desktop-observe-stability.patch"
    assert [entry["file"] for entry in windows_chain] == [
        driver["patch"]["file"],
        driver["windows"]["patch"]["file"],
        win_desktop_patch,
        win_capture_patch,
        win_observe_stability_patch,
    ]
    assert {win_desktop_patch, win_capture_patch}.isdisjoint(entry["file"] for entry in macos_chain)
    win_snapshot = json.loads((base / driver["windows"]["tool_snapshot"]).read_text())
    assert {"get_avibe_desktop_state", "avibe_desktop_input"}.isdisjoint(
        entry["name"] for entry in win_snapshot["tools"]
    )
    win_desktop = json.loads(
        (base / driver["windows"]["desktop_control_profile"]["tool_snapshot"]).read_text()
    )
    assert win_desktop["tools"][:-2] == win_snapshot["tools"]
    assert [entry["name"] for entry in win_desktop["tools"][-2:]] == [
        "get_avibe_desktop_state", "avibe_desktop_input",
    ]
    assert "invoke_menu" not in {entry["name"] for entry in win_desktop["tools"]}
    assert "input.pointer.drag" in win_desktop["tools"][-1]["capabilities"]
    drag = win_desktop["tools"][-1]["inputSchema"]["properties"]["action"]["properties"]
    assert drag["steps"] == {"type": "integer", "minimum": 1, "maximum": 200, "default": 20}
    assert drag["duration_ms"] == {"type": "integer", "minimum": 0, "maximum": 10000, "default": 500}
    assert "bare desktop" in drag["to"]["description"]


def test_windows_desktop_control_contract_checks_hosted_metadata_without_running_a_tool(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    snapshot = json.loads(_SCRIPT["WINDOWS_DESKTOP_CONTROL_SNAPSHOT"].read_text())

    def output(command, *, env, **_):
        assert command[1:] == ["dump-docs", "--type", "mcp-wire"]
        assert env["CUA_DRIVER_EMBEDDED"] == "1"
        assert Path(env["HOME"]).is_dir()
        assert not Path(env["AVIBE_WINDOWS_DESKTOP_CONTROL_POLICY"]).exists()
        return json.dumps(snapshot)

    monkeypatch.setattr(_SCRIPT["subprocess"], "check_output", output)
    _SCRIPT["verify_windows_desktop_control_contract"](tmp_path / "cua-driver.exe")
    # Extra unapproved tools advertised on the wire must fail closed.
    snapshot["tools"].append({"name": "unexpected_extra_tool"})
    with pytest.raises(ValueError, match="Windows desktop control profile"):
        _SCRIPT["verify_windows_desktop_control_contract"](tmp_path / "cua-driver.exe")
    snapshot["tools"].pop()
    snapshot["tools"][-1]["capabilities"].remove("input.pointer.drag")
    with pytest.raises(ValueError, match="Windows desktop control profile"):
        _SCRIPT["verify_windows_desktop_control_contract"](tmp_path / "cua-driver.exe")
 
def test_desktop_control_contract_checks_hosted_metadata_without_running_a_tool(monkeypatch, tmp_path):
    snapshots = {
        str(_SCRIPT[policy]): json.loads(_SCRIPT[snapshot].read_text(encoding="utf-8"))
        for policy, snapshot in (
            ("DESKTOP_CONTROL_POLICY", "DESKTOP_CONTROL_SNAPSHOT"),
            ("FILE_PICKER_POLICY", "FILE_PICKER_SNAPSHOT"),
        )
    }

    def output(command, *, env, **_):
        assert command[1:] == ["dump-docs", "--type", "mcp-wire"]
        assert env["CUA_DRIVER_EMBEDDED"] == "1"
        assert Path(env["HOME"]).is_dir()
        assert not Path(env["AVIBE_MAC_DESKTOP_CONTROL_POLICY"]).exists()
        return json.dumps(snapshots[env["CUA_DRIVER_MANAGED_POLICY_FILE"]])

    monkeypatch.setattr(_SCRIPT["subprocess"], "check_output", output)
    _SCRIPT["verify_desktop_control_contract"](tmp_path / "cua-driver")
    snapshots[str(_SCRIPT["FILE_PICKER_POLICY"])]["tools"][-1]["annotations"]["openWorldHint"] = False
    with pytest.raises(ValueError, match="hosted metadata"):
        _SCRIPT["verify_desktop_control_contract"](tmp_path / "cua-driver")


def test_built_contract_reads_dump_docs_input_schema_without_stderr_contamination(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[list[str]] = []

    def fake_check_output(command: list[str], **kwargs: object) -> str:
        calls.append(command)
        if command[1:] == ["--version"]:
            return "cua-driver 0.31.0\n"
        assert command[1:] == ["dump-docs", "--type", "mcp"]
        tools = json.loads(_SCRIPT["TOOL_SNAPSHOT"].read_text())["tools"]
        output = json.dumps({"tools": [_macos_docs_projection(tool) for tool in tools]})
        if kwargs.get("stderr") is _SCRIPT["subprocess"].STDOUT:
            return "Cua Driver sends content-free product telemetry.\n" + output
        return output

    monkeypatch.setattr(
        _SCRIPT["subprocess"], "check_output", fake_check_output
    )
    _SCRIPT["verify_built_contract"](tmp_path / "cua-driver")

    assert calls == [
        [str(tmp_path / "cua-driver"), "--version"],
        [str(tmp_path / "cua-driver"), "dump-docs", "--type", "mcp"],
    ]


def test_built_contract_rejects_snapshot_input_schema_shape(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    snapshot = json.loads(
        Path("desktop/cua-driver/tools-v0.31.0.json").read_text()
    )

    def fake_check_output(command: list[str], **_kwargs: object) -> str:
        if command[1:] == ["--version"]:
            return "cua-driver 0.31.0\n"
        assert command[1:] == ["dump-docs", "--type", "mcp"]
        return json.dumps(snapshot)

    monkeypatch.setattr(
        _SCRIPT["subprocess"], "check_output", fake_check_output
    )

    with pytest.raises(
        ValueError,
        match="dump-docs does not match",
    ):
        _SCRIPT["verify_built_contract"](tmp_path / "cua-driver")


@pytest.mark.skipif(
    shutil.which("codesign") is None,
    reason="codesign exists only on macOS, where the helper is prepared; nothing to sign elsewhere",
)
def test_prepared_helper_is_a_signed_code_object(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An x86_64 build leaves the linker's output unsigned; the prepared helper never is."""

    built = tmp_path / "build" / "cua-driver"
    built.parent.mkdir()
    shutil.copyfile("/usr/bin/true", built)
    built.chmod(0o755)
    subprocess.run(["codesign", "--remove-signature", str(built)], check=True)
    unsigned = subprocess.run(
        ["codesign", "-dv", str(built)], capture_output=True, text=True
    )
    assert "not signed at all" in unsigned.stderr

    contract_checked: list[str] = []

    def verify_contract(binary: Path) -> None:
        subprocess.run(["codesign", "--verify", "--strict", str(binary)], check=True)
        contract_checked.append(str(binary))

    script = _SCRIPT["prepare"].__globals__
    patch = Path("desktop/cua-driver") / _SCRIPT["load_manifest"]()["driver"]["patch"]["file"]
    monkeypatch.setitem(script, "extract_driver_source", lambda *_args: tmp_path / "source")
    monkeypatch.setitem(script, "apply_driver_patch", lambda *_args: patch.resolve())
    monkeypatch.setitem(script, "build_driver", lambda *_args: built)
    monkeypatch.setitem(script, "verify_built_contract", verify_contract)
    monkeypatch.setitem(script, "verify_desktop_control_contract", verify_contract)

    output = _SCRIPT["prepare"](
        "x86_64-apple-darwin",
        source_archive=tmp_path / "source.tar.gz",
        output_dir=tmp_path / "binaries",
    )

    assert contract_checked == [str(built), str(built)]
    subprocess.run(["codesign", "--verify", "--strict", str(output)], check=True)
    details = subprocess.run(
        ["codesign", "-dv", str(output)], capture_output=True, text=True, check=True
    )
    assert "Signature=adhoc" in details.stderr
    provenance = json.loads(
        output.with_name(f"{output.name}.provenance.json").read_text(encoding="utf-8")
    )
    assert provenance["prepared_binary_sha256"] == _SCRIPT["digest"](output)
    desktop_release.driver_provenance(
        "x86_64-apple-darwin",
        output,
        output.with_name(f"{output.name}.provenance.json"),
    )


@pytest.mark.parametrize(
    "case",
    ["match", "binary-changed", "other-target", "other-patch", "missing-desktop-patch",
     "contract-fails", "missing-provenance", "unsigned-arm64"],
)
def test_restored_helper_is_reused_only_when_it_passes_a_fresh_builds_checks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, case: str
) -> None:
    """A cached helper ships only as the exact pinned build; anything else is rebuilt."""

    target = "aarch64-apple-darwin" if case == "unsigned-arm64" else "x86_64-apple-darwin"
    manifest = _SCRIPT["load_manifest"]()
    patch = Path("desktop/cua-driver") / manifest["driver"]["patch"]["file"]
    binaries = tmp_path / "binaries"
    binaries.mkdir()
    restored = binaries / f"cua-driver-{target}"
    restored.write_bytes(b"restored helper")
    provenance = _SCRIPT["provenance_record"](
        manifest,
        "aarch64-apple-darwin" if case == "other-target" else target,
        patch_sha256="0" * 64 if case == "other-patch" else _SCRIPT["digest"](patch),
        binary_sha256=_SCRIPT["digest"](restored),
    )
    if case == "missing-desktop-patch":
        provenance["patch_chain"].pop()
    if case != "missing-provenance":
        restored.with_name(f"{restored.name}.provenance.json").write_text(
            json.dumps(provenance, indent=2, sort_keys=True) + "\n"
        )
    if case == "binary-changed":
        restored.write_bytes(b"tampered helper")

    built = tmp_path / "build" / "cua-driver"
    built.parent.mkdir()
    built.write_bytes(b"rebuilt helper")
    checked: list[tuple[str, bytes]] = []
    builds: list[str] = []

    def check(name: str):
        def run(binary: Path, *_args: object) -> None:
            checked.append((name, binary.read_bytes()))
            if case == "contract-fails" and name == "contract" and binary == restored:
                raise ValueError("patched Cua Driver reports an unexpected version")

        return run

    script = _SCRIPT["prepare"].__globals__
    monkeypatch.setitem(script, "verify_architecture", check("architecture"))
    monkeypatch.setitem(script, "verify_code_signature", check("signature"))
    monkeypatch.setitem(script, "verify_built_contract", check("contract"))
    monkeypatch.setitem(script, "verify_desktop_control_contract", check("desktop_contract"))
    monkeypatch.setitem(script, "sign_adhoc", check("sign"))
    monkeypatch.setitem(script, "extract_driver_source", lambda *_args: tmp_path / "source")
    monkeypatch.setitem(script, "apply_driver_patch", lambda *_args: patch.resolve())

    def build(*_args: object) -> Path:
        builds.append(target)
        return built

    monkeypatch.setitem(script, "build_driver", build)

    output = _SCRIPT["prepare"](
        target,
        source_archive=tmp_path / "source.tar.gz",
        output_dir=binaries,
        reuse=case != "unsigned-arm64",
        keep_arm64_linker_signature=case == "unsigned-arm64",
    )

    assert output == restored.resolve()
    if case == "match":
        assert builds == []
        assert output.read_bytes() == b"restored helper"
        assert checked == [
            ("architecture", b"restored helper"),
            ("signature", b"restored helper"),
            ("contract", b"restored helper"),
            ("desktop_contract", b"restored helper"),
        ]
    else:
        assert builds == [target]
        assert output.read_bytes() == b"rebuilt helper"
        assert ("contract", b"rebuilt helper") in checked
        assert ("desktop_contract", b"rebuilt helper") in checked
        if case == "unsigned-arm64":
            assert checked == [
                ("signature", b"rebuilt helper"),
                ("contract", b"rebuilt helper"),
                ("desktop_contract", b"rebuilt helper"),
            ]
        else:
            assert ("sign", b"rebuilt helper") in checked
    # The release verifier accepts whichever helper was kept.
    desktop_release.driver_provenance(
        target,
        output,
        output.with_name(f"{output.name}.provenance.json"),
    )


@pytest.mark.parametrize(
    "case",
    [
        "match-deferred",
        "match-direct",
        "binary-changed",
        "other-target",
        "other-commit",
        "other-patch",
        "other-patch-chain",
        "extra-field",
        "duplicate-key",
        "missing-provenance",
        "symlink-binary",
        "symlink-provenance",
        "bad-pe",
        "contract-fails",
    ],
)
def test_restored_windows_helper_reuses_verified_and_fails_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, case: str
) -> None:
    """Windows reuse must verify PE + full provenance without executing as admin when deferred."""

    target = "x86_64-pc-windows-msvc"
    manifest = _SCRIPT["load_manifest"]()
    patch = Path("desktop/cua-driver") / manifest["driver"]["windows"]["patch"]["file"]
    binaries = tmp_path / "binaries"
    binaries.mkdir()
    restored = binaries / f"cua-driver-{target}.exe"
    restored_bytes = windows_pe_bytes() + b"restored"
    if case == "bad-pe":
        # Valid-length non-PE bytes with a matching forged provenance must still rebuild.
        restored_bytes = b"not a windows pe executable"
    if case == "symlink-binary":
        real_binary = tmp_path / "real-driver.exe"
        real_binary.write_bytes(restored_bytes)
        restored.symlink_to(real_binary)
    else:
        restored.write_bytes(restored_bytes)

    provenance = _SCRIPT["provenance_record"](
        manifest,
        "x86_64-apple-darwin" if case == "other-target" else target,
        patch_sha256="0" * 64 if case == "other-patch" else _SCRIPT["digest"](patch),
        binary_sha256=_SCRIPT["digest"](restored),
    )
    if case == "other-commit":
        provenance["source_commit"] = "0" * 40
    elif case == "other-patch-chain":
        provenance["patch_chain"] = list(reversed(provenance["patch_chain"]))
    elif case == "extra-field":
        provenance["unexpected"] = True

    provenance_path = restored.with_name(f"{restored.name}.provenance.json")
    if case == "duplicate-key":
        raw = json.dumps(provenance, indent=2, sort_keys=True)
        provenance_text = raw[:-1] + ',\n  "target": "x86_64-pc-windows-msvc"\n}\n'
    else:
        provenance_text = json.dumps(provenance, indent=2, sort_keys=True) + "\n"

    if case == "symlink-provenance":
        real_prov = tmp_path / "real.provenance.json"
        real_prov.write_text(provenance_text, encoding="utf-8")
        provenance_path.symlink_to(real_prov)
    elif case != "missing-provenance":
        provenance_path.write_text(provenance_text, encoding="utf-8")

    if case == "binary-changed":
        restored.write_bytes(windows_pe_bytes() + b"tampered")

    built = tmp_path / "build" / "cua-driver.exe"
    built.parent.mkdir()
    built.write_bytes(windows_pe_bytes() + b"rebuilt")
    contract_calls: list[bytes] = []
    builds: list[str] = []

    def check_windows_contract(binary: Path) -> None:
        contract_calls.append(binary.read_bytes())
        if case == "contract-fails" and binary == restored:
            raise ValueError("patched Windows Cua Driver reports an unexpected version")

    script = _SCRIPT["prepare"].__globals__
    monkeypatch.setitem(script, "verify_windows_built_contract", check_windows_contract)
    monkeypatch.setitem(script, "verify_windows_desktop_control_contract", lambda _: None)
    monkeypatch.setitem(script, "sign_adhoc", lambda _: pytest.fail("Windows must not be signed"))
    monkeypatch.setitem(script, "verify_code_signature", lambda _: pytest.fail("Windows must not use codesign"))
    monkeypatch.setitem(script, "verify_built_contract", lambda _: pytest.fail("Windows must not use macOS schemas"))
    monkeypatch.setitem(script, "extract_driver_source", lambda *_args: tmp_path / "source")
    monkeypatch.setitem(script, "apply_driver_patch", lambda *_args: patch.resolve())

    def build(*_args: object) -> Path:
        builds.append(target)
        return built

    monkeypatch.setitem(script, "build_driver", build)

    defer = case not in {"match-direct", "contract-fails"}
    output = _SCRIPT["prepare"](
        target,
        source_archive=tmp_path / "source.tar.gz",
        output_dir=binaries,
        reuse=True,
        verify_windows_contract=not defer,
    )

    assert output == restored.resolve()
    assert not output.is_symlink()
    assert not provenance_path.is_symlink()
    if case == "match-deferred":
        assert builds == []
        assert contract_calls == []
        assert output.read_bytes() == restored_bytes
    elif case == "match-direct":
        assert builds == []
        assert contract_calls == [restored_bytes]
        assert output.read_bytes() == restored_bytes
    else:
        assert builds == [target]
        assert output.read_bytes() == built.read_bytes()
        if case == "contract-fails":
            assert contract_calls == [restored_bytes, built.read_bytes()]
        else:
            assert contract_calls == []
    desktop_release.driver_provenance(target, output, provenance_path)


def test_source_extraction_and_patch_are_isolated_from_the_parent_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    subprocess.run(["git", "init", "--quiet", str(tmp_path)], check=True)
    archive = tmp_path / "source.tar.gz"
    root = "cua-fixture"
    with tarfile.open(archive, "w:gz") as output:
        for name, body in (
            (f"{root}/libs/cua-driver/rust/Cargo.toml", b"[workspace]\n"),
            (f"{root}/libs/cua-driver/rust/src/lib.rs", b"pub fn fixture() {}\n"),
            (f"{root}/owner-data.txt", b"must not be extracted\n"),
        ):
            member = tarfile.TarInfo(name)
            member.size = len(body)
            member.mode = 0o644
            output.addfile(member, io.BytesIO(body))
    source_sha256 = hashlib.sha256(archive.read_bytes()).hexdigest()
    manifest = {
        "driver": {
            "source": {
                "root": root,
                "sha256": source_sha256,
            }
        }
    }

    extracted = _SCRIPT["extract_driver_source"](
        manifest,
        archive,
        tmp_path / "extracted",
    )

    assert (
        extracted / "libs/cua-driver/rust/Cargo.toml"
    ).read_text() == "[workspace]\n"
    assert not (extracted / "owner-data.txt").exists()
    assert (extracted / ".git").is_dir()

    patch = tmp_path / "cua-driver" / "fixture.patch"
    patch.parent.mkdir()
    patch.write_text(
        "--- a/libs/cua-driver/rust/src/lib.rs\n"
        "+++ b/libs/cua-driver/rust/src/lib.rs\n"
        "@@ -1 +1 @@\n"
        "-pub fn fixture() {}\n"
        "+pub fn patched() {}\n"
    )
    monkeypatch.setenv("GIT_DIR", str(tmp_path / ".git"))
    apply_patch = _SCRIPT["apply_driver_patch"]
    monkeypatch.setitem(apply_patch.__globals__, "ROOT", tmp_path)
    apply_patch({"driver": {"patch": {"file": patch.name}}}, extracted)
    assert (extracted / "libs/cua-driver/rust/src/lib.rs").read_text() == "pub fn patched() {}\n"


def test_source_extraction_rejects_non_regular_driver_members(tmp_path: Path) -> None:
    archive = tmp_path / "source.tar.gz"
    root = "cua-fixture"
    with tarfile.open(archive, "w:gz") as output:
        cargo = tarfile.TarInfo(f"{root}/libs/cua-driver/rust/Cargo.toml")
        cargo.size = 0
        output.addfile(cargo, io.BytesIO())
        link = tarfile.TarInfo(f"{root}/libs/cua-driver/rust/escape")
        link.type = tarfile.SYMTYPE
        link.linkname = "/tmp/escape"
        output.addfile(link)
    manifest = {
        "driver": {
            "source": {
                "root": root,
                "sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
            }
        }
    }

    with pytest.raises(ValueError, match="non-regular"):
        _SCRIPT["extract_driver_source"](
            manifest,
            archive,
            tmp_path / "extracted",
        )


def _macos_docs_projection(tool: dict) -> dict:
    return {
        "name": tool["name"],
        "description": tool["description"],
        "input_schema": tool["inputSchema"],
        "read_only": tool["annotations"]["readOnlyHint"],
        "destructive": tool["annotations"]["destructiveHint"],
        "idempotent": tool["annotations"]["idempotentHint"],
    }


@pytest.mark.parametrize("mutation", [
    None, "description", "input_schema", "read_only", "destructive", "idempotent",
    "missing-tool", "duplicate-tool",
])
def test_macos_built_contract_checks_every_allowed_docs_field(monkeypatch, tmp_path, mutation):
    tools = json.loads(_SCRIPT["TOOL_SNAPSHOT"].read_text())["tools"]
    docs = {"tools": [_macos_docs_projection(tool) for tool in tools]}
    # Mutate an ordinary discovery tool, so a click-only check cannot pass.
    target = next(tool for tool in docs["tools"] if tool["name"] == "list_windows")
    if mutation in {"description", "input_schema"}:
        target[mutation] = "unexpected metadata"
    elif mutation in {"read_only", "destructive", "idempotent"}:
        target[mutation] = not target[mutation]
    elif mutation == "missing-tool":
        docs["tools"].remove(target)
    elif mutation == "duplicate-tool":
        docs["tools"].append(dict(target))

    def output(command, **kwargs):
        if command[1:] == ["--version"]:
            return "cua-driver 0.31.0\n"
        return json.dumps(docs)

    monkeypatch.setattr(subprocess, "check_output", output)
    if mutation:
        with pytest.raises(ValueError, match="dump-docs"):
            _SCRIPT["verify_built_contract"](tmp_path / "cua-driver")
    else:
        _SCRIPT["verify_built_contract"](tmp_path / "cua-driver")


def test_released_profile_pairs_are_frozen_and_internally_consistent() -> None:
    """A Runtime without the current profile approves only these exact bytes."""
    _SCRIPT["verify_released_profile_assets"]()
    pins = {snapshot.relative_to(_SCRIPT["ROOT"]).as_posix(): digest
            for _policy, _policy_digest, snapshot, digest in _SCRIPT["RELEASED_PROFILE_ASSETS"]}
    assert pins == {
        "cua-driver/desktop-control/tools-v0.31.0.json": "45fa1c254091cfd36177949461292457e20e10b67bd4606b810c979093c27fe8",
        "cua-driver/legacy/tools-v0.31.0.json": "45e30d82b6744d334029fae30b350a9e611fe5fe6f90b403126f6a4d819dc456",
        "cua-driver/legacy/tools-windows-v0.31.0.json": "20bfe2c6c205c22e35465706736704f5f8effbab88a1e79357646f556d9a5cad",
        "cua-driver/menu/tools-v0.31.0.json": "3fe24ebf57c56f778e91cdba2ec77d4c3882e68477acb4919c6d3a25374eba97",
    }


@pytest.mark.parametrize("target", ["policy", "snapshot"])
def test_released_profile_pairs_reject_any_byte_change(monkeypatch, tmp_path, target) -> None:
    policy, policy_digest, snapshot, snapshot_digest = _SCRIPT["RELEASED_PROFILE_ASSETS"][2]
    source = policy if target == "policy" else snapshot
    changed = tmp_path / source.name
    changed.write_bytes(source.read_bytes() + b"\n")
    entry = (changed, policy_digest, snapshot, snapshot_digest) if target == "policy" else (
        policy, policy_digest, changed, snapshot_digest
    )
    monkeypatch.setitem(_SCRIPT["verify_released_profile_assets"].__globals__, "RELEASED_PROFILE_ASSETS", (entry,))
    monkeypatch.setitem(_SCRIPT["verify_released_profile_assets"].__globals__, "ROOT", tmp_path.parent)
    with pytest.raises(ValueError, match="released Computer Use"):
        _SCRIPT["verify_released_profile_assets"]()


def test_runtime_verified_pairs_are_checked_out_byte_exact_on_every_platform() -> None:
    """The shell hashes these files at runtime; a CRLF checkout would break Windows."""
    root = _SCRIPT["ROOT"]
    paths = [
        root / "cua-driver" / name
        for name in (
            "policy.yaml",
            "policy-macos.yaml",
            "tools-v0.31.0.json",
            "tools-windows-v0.31.0.json",
            "desktop-control/policy-windows.yaml",
            "desktop-control/tools-windows-v0.31.0.json",
        )
    ]
    for policy, _policy_digest, snapshot, _snapshot_digest in _SCRIPT["RELEASED_PROFILE_ASSETS"]:
        paths.extend((policy, snapshot))
    for path in sorted(set(paths)):
        relative = path.relative_to(root.parent).as_posix()
        attributes = subprocess.check_output(
            ["git", "check-attr", "eol", "--", relative], cwd=root.parent, text=True
        )
        assert attributes.strip().endswith("eol: lf"), relative
        assert b"\r" not in path.read_bytes(), relative
