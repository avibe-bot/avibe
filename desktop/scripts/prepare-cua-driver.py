#!/usr/bin/env python3
"""Build the pinned and explicitly patched macOS or Windows x64 Cua Driver helper."""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
from pathlib import Path
from pathlib import PurePosixPath
import re
from runpy import run_path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request

import yaml


ROOT = Path(__file__).resolve().parents[1]
SOURCES = ROOT / "cua-driver" / "sources.json"
TARGET_ARCH = {
    "aarch64-apple-darwin": "arm64",
    "x86_64-apple-darwin": "x86_64",
    "x86_64-pc-windows-msvc": "x86_64",
}
WINDOWS_TARGET = "x86_64-pc-windows-msvc"
SHA256 = re.compile(r"[0-9a-f]{64}")
POLICY = ROOT / "cua-driver" / "policy-macos.yaml"
WINDOWS_POLICY = ROOT / "cua-driver" / "policy.yaml"
TOOL_SNAPSHOT = ROOT / "cua-driver" / "tools-v0.31.0.json"
WINDOWS_TOOL_SNAPSHOT = ROOT / "cua-driver" / "tools-windows-v0.31.0.json"
DESKTOP_CONTROL_POLICY = ROOT / "cua-driver" / "desktop-control" / "policy.yaml"
DESKTOP_CONTROL_SNAPSHOT = ROOT / "cua-driver" / "desktop-control" / "tools-v0.31.0.json"
FILE_PICKER_POLICY = ROOT / "cua-driver" / "file-picker" / "policy.yaml"
FILE_PICKER_SNAPSHOT = ROOT / "cua-driver" / "file-picker" / "tools-v0.31.0.json"
WINDOWS_DESKTOP_CONTROL_POLICY = ROOT / "cua-driver" / "desktop-control" / "policy-windows.yaml"
WINDOWS_DESKTOP_CONTROL_SNAPSHOT = (
    ROOT / "cua-driver" / "desktop-control" / "tools-windows-v0.31.0.json"
)
# Released policy/snapshot pairs the shell selects for a Runtime that does not
# advertise the current profile. Bytes are frozen: these digests are what the
# released Runtimes approve, so a change here can never be compatible.
RELEASED_PROFILE_ASSETS = (
    (
        DESKTOP_CONTROL_POLICY,
        "025110cca558ce476e9a812c65e50e48d9d02f6b227988536cb39f3f5f0f92a9",
        DESKTOP_CONTROL_SNAPSHOT,
        "45fa1c254091cfd36177949461292457e20e10b67bd4606b810c979093c27fe8",
    ),
    (
        ROOT / "cua-driver" / "legacy" / "policy.yaml",
        "8960af7f5151efdbf214ab154e47c5231b9683d2f9b9b5c9c6612df1f24e347b",
        ROOT / "cua-driver" / "legacy" / "tools-v0.31.0.json",
        "45e30d82b6744d334029fae30b350a9e611fe5fe6f90b403126f6a4d819dc456",
    ),
    (
        ROOT / "cua-driver" / "legacy" / "policy.yaml",
        "8960af7f5151efdbf214ab154e47c5231b9683d2f9b9b5c9c6612df1f24e347b",
        ROOT / "cua-driver" / "legacy" / "tools-windows-v0.31.0.json",
        "20bfe2c6c205c22e35465706736704f5f8effbab88a1e79357646f556d9a5cad",
    ),
    (
        ROOT / "cua-driver" / "menu" / "policy.yaml",
        "0e11b194cf279d08921d4c4802aa31b62a047538e4dc2d370015cc521b9508f6",
        ROOT / "cua-driver" / "menu" / "tools-v0.31.0.json",
        "3fe24ebf57c56f778e91cdba2ec77d4c3882e68477acb4919c6d3a25374eba97",
    ),
)


def digest(path: Path) -> str:
    value = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            value.update(block)
    return value.hexdigest()


def ordered_patch_chain(platform: dict, name: str) -> list[dict[str, str]]:
    chain = platform.get("patches")
    order = platform.get("patch_order")
    if not isinstance(chain, list) or not isinstance(order, list) or not chain:
        raise ValueError(f"invalid ordered {name} Cua Driver patch chain")
    if [item.get("file") for item in chain if isinstance(item, dict)] != order:
        raise ValueError(f"{name} Cua Driver patch order does not match its chain")
    if any(
        not isinstance(item, dict)
        or not isinstance(item.get("file"), str)
        or re.fullmatch(r"patches/[A-Za-z0-9-]+\.patch", item["file"]) is None
        or not isinstance(item.get("sha256"), str)
        or SHA256.fullmatch(item["sha256"]) is None
        for item in chain
    ) or len(set(order)) != len(order):
        raise ValueError(f"invalid {name} Cua Driver patch chain entry")
    return chain


def windows_patch_chain(manifest: dict) -> list[dict[str, str]]:
    return ordered_patch_chain(manifest["driver"]["windows"], "Windows")


def patch_chain_for_target(manifest: dict, target: str) -> list[dict[str, str]]:
    driver = manifest["driver"]
    if target == WINDOWS_TARGET:
        chain = windows_patch_chain(manifest)
        expected_prefix = [
            {key: driver["patch"][key] for key in ("file", "sha256")},
            {key: driver["windows"]["patch"][key] for key in ("file", "sha256")},
        ]
        if chain[:2] != expected_prefix:
            raise ValueError(
                "Windows Cua Driver patch chain must begin with the base and security patches"
            )
        return chain
    chain = ordered_patch_chain(driver["macos"], "macOS")
    if chain[0] != {key: driver["patch"][key] for key in ("file", "sha256")}:
        raise ValueError("macOS Cua Driver patch chain must begin with the snapshot's base patch")
    return chain


def load_manifest(path: Path = SOURCES) -> dict:
    payload = json.loads(path.read_text(encoding="utf-8"))
    driver = payload.get("driver")
    macos = driver.get("macos") if isinstance(driver, dict) else None
    if (
        payload.get("schema_version") != 1
        or not isinstance(driver, dict)
        or driver.get("version") != "0.31.0"
        or driver.get("tag") != "cua-driver-rs-v0.31.0"
        or driver.get("source_commit") != "5272e492d61b96caf08e3bf434d91126c1f3dccc"
        or SHA256.fullmatch(str(driver.get("tool_snapshot_sha256"))) is None
        or driver.get("license") != "MIT"
        or not isinstance(driver.get("release_base_url"), str)
        or driver.get("release_checksums_asset") != "checksums.txt"
        or SHA256.fullmatch(str(driver.get("release_checksums_sha256"))) is None
        or not isinstance(macos, dict)
        or macos.get("asset") != "cua-driver-rs-0.31.0-darwin-universal-binary.tar.gz"
        or SHA256.fullmatch(str(macos.get("sha256"))) is None
        or not isinstance(driver.get("source"), dict)
        or driver["source"].get("archive")
        != "cua-5272e492d61b96caf08e3bf434d91126c1f3dccc.tar.gz"
        or driver["source"].get("url")
        != "https://codeload.github.com/trycua/cua/tar.gz/5272e492d61b96caf08e3bf434d91126c1f3dccc"
        or SHA256.fullmatch(str(driver["source"].get("sha256"))) is None
        or driver["source"].get("root")
        != "cua-5272e492d61b96caf08e3bf434d91126c1f3dccc"
        or not isinstance(driver.get("patch"), dict)
        or driver["patch"].get("variant") != "avibe-macos-invoke-menu-v4"
        or driver["patch"].get("file")
        != "patches/0001-macos-raw-single-click.patch"
        or SHA256.fullmatch(str(driver["patch"].get("sha256"))) is None
        or driver["patch"].get("contract")
        != ("click.click_mode=raw; embedded parent-liveness cleanup; "
            "running launch_app uses kAEReopenApplication ('rapp') without activation; "
            "cold and new-instance launch use 'oapp'; "
            "bounded AX window resolution and unresolved-dialog diagnostics; "
            "recovery is observation-only and grants no input authorization; "
            "exact-window one-call macOS invoke_menu with application-branch ownership proof, "
            "per-hop readiness, desktop-action coordination and desktop-input authorization")
        or not isinstance(driver["patch"].get("upstream_refs"), list)
        or not driver["patch"]["upstream_refs"]
        or not isinstance(driver["patch"].get("upgrade_plan"), str)
        or not driver["patch"]["upgrade_plan"].strip()
        or payload.get("managed_policy") != "policy-macos.yaml"
        or payload.get("tool_snapshot") != "tools-v0.31.0.json"
    ):
        raise ValueError("invalid pinned Cua Driver source manifest")
    patch = path.parent / driver["patch"]["file"]
    if not patch.is_file() or digest(patch) != driver["patch"]["sha256"]:
        raise ValueError("pinned Cua Driver patch hash mismatch")
    try:
        snapshot = json.loads(TOOL_SNAPSHOT.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("pinned Cua Driver tool snapshot is unreadable") from exc
    if (
        not isinstance(snapshot, dict)
        or snapshot.get("patch_sha256") != driver["patch"]["sha256"]
    ):
        raise ValueError("pinned Cua Driver tool snapshot patch hash mismatch")
    if digest(TOOL_SNAPSHOT) != driver["tool_snapshot_sha256"]:
        raise ValueError("pinned Cua Driver tool snapshot hash mismatch")
    if "perception" in json.dumps(payload).lower():
        raise ValueError("Cua perception assets must not enter the Phase 1 package")
    verify_managed_policy_surface()
    for name, target in (("macOS", "aarch64-apple-darwin"), ("Windows", WINDOWS_TARGET)):
        for entry in patch_chain_for_target(payload, target):
            patch_path = path.parent / entry["file"]
            if not patch_path.is_file() or digest(patch_path) != entry["sha256"]:
                raise ValueError(f"pinned {name} Cua Driver patch chain hash mismatch")
    load_windows_snapshot(payload)
    verify_released_profile_assets()
    verify_desktop_control_assets(macos.get("desktop_control_profile"))
    verify_file_picker_assets(macos.get("file_picker_profile"))
    verify_windows_desktop_control_assets(driver["windows"].get("desktop_control_profile"))
    return payload


def verify_desktop_control_assets(profile: dict | None) -> None:
    if not isinstance(profile, dict) or profile != {
        "policy": "desktop-control/policy.yaml",
        "policy_sha256": digest(DESKTOP_CONTROL_POLICY),
        "tool_snapshot": "desktop-control/tools-v0.31.0.json",
        "tool_snapshot_sha256": digest(DESKTOP_CONTROL_SNAPSHOT),
    }:
        raise ValueError("invalid macOS desktop control profile assets")
    verify_managed_policy_surface(
        policy_path=DESKTOP_CONTROL_POLICY, snapshot_path=DESKTOP_CONTROL_SNAPSHOT
    )


def verify_file_picker_assets(profile: dict | None) -> None:
    if profile != {
        "policy": "file-picker/policy.yaml",
        "policy_sha256": digest(FILE_PICKER_POLICY),
        "tool_snapshot": "file-picker/tools-v0.31.0.json",
        "tool_snapshot_sha256": digest(FILE_PICKER_SNAPSHOT),
    }:
        raise ValueError("invalid macOS file picker profile assets")
    verify_managed_policy_surface(policy_path=FILE_PICKER_POLICY, snapshot_path=FILE_PICKER_SNAPSHOT)
    existing = json.loads(DESKTOP_CONTROL_SNAPSHOT.read_text(encoding="utf-8"))["tools"]
    current = json.loads(FILE_PICKER_SNAPSHOT.read_text(encoding="utf-8"))["tools"]
    if [tool for tool in current if tool["name"] != "select_file"] != existing:
        raise ValueError("macOS file picker profile changed the released desktop control inventory")


def verify_windows_desktop_control_assets(profile: dict | None) -> None:
    if not isinstance(profile, dict) or profile != {
        "policy": "desktop-control/policy-windows.yaml",
        "policy_sha256": digest(WINDOWS_DESKTOP_CONTROL_POLICY),
        "tool_snapshot": "desktop-control/tools-windows-v0.31.0.json",
        "tool_snapshot_sha256": digest(WINDOWS_DESKTOP_CONTROL_SNAPSHOT),
    }:
        raise ValueError("invalid Windows desktop control profile assets")
    verify_managed_policy_surface(
        policy_path=WINDOWS_DESKTOP_CONTROL_POLICY,
        snapshot_path=WINDOWS_DESKTOP_CONTROL_SNAPSHOT,
    )


def verify_released_profile_assets() -> None:
    for policy, policy_sha256, snapshot, snapshot_sha256 in RELEASED_PROFILE_ASSETS:
        if not policy.is_file() or digest(policy) != policy_sha256:
            raise ValueError(f"released Computer Use policy changed: {policy.relative_to(ROOT)}")
        if not snapshot.is_file() or digest(snapshot) != snapshot_sha256:
            raise ValueError(f"released Computer Use snapshot changed: {snapshot.relative_to(ROOT)}")
        verify_managed_policy_surface(policy_path=policy, snapshot_path=snapshot)


def load_windows_snapshot(manifest: dict) -> dict:
    driver = manifest["driver"]
    windows = driver.get("windows")
    if (
        not isinstance(windows, dict)
        or windows.get("target") != WINDOWS_TARGET
        or windows.get("managed_policy") != WINDOWS_POLICY.name
        or windows.get("tool_snapshot") != WINDOWS_TOOL_SNAPSHOT.name
        or SHA256.fullmatch(str(windows.get("tool_snapshot_sha256"))) is None
    ):
        raise ValueError("invalid pinned Windows Cua Driver source manifest")
    try:
        snapshot = json.loads(WINDOWS_TOOL_SNAPSHOT.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("pinned Windows Cua Driver tool snapshot is unreadable") from exc
    if (
        not isinstance(snapshot, dict)
        or snapshot.get("schema_version") != 1
        or snapshot.get("target") != WINDOWS_TARGET
        or snapshot.get("driver_version") != driver["version"]
        or snapshot.get("source_tag") != driver["tag"]
        or snapshot.get("source_commit") != driver["source_commit"]
        or snapshot.get("source_variant") != windows["patch"]["variant"]
        or snapshot.get("patch_sha256") != windows["patch"]["sha256"]
        or digest(WINDOWS_TOOL_SNAPSHOT) != windows["tool_snapshot_sha256"]
    ):
        raise ValueError("pinned Windows Cua Driver tool snapshot hash or source mismatch")
    verify_managed_policy_surface(policy_path=WINDOWS_POLICY, snapshot_path=WINDOWS_TOOL_SNAPSHOT)
    return snapshot


def verify_managed_policy_surface(
    policy_path: Path = POLICY,
    snapshot_path: Path = TOOL_SNAPSHOT,
) -> None:
    """Keep the shipped allow-list equal to the reviewed tool snapshot."""

    try:
        snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
        policy = yaml.safe_load(policy_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError, yaml.YAMLError) as exc:
        raise ValueError("pinned Computer Use policy or snapshot is unreadable") from exc
    snapshot_tools = snapshot.get("tools") if isinstance(snapshot, dict) else None
    policy_tools = (
        policy.get("allow", {}).get("tools")
        if isinstance(policy, dict)
        else None
    )
    if not isinstance(snapshot_tools, list) or not isinstance(policy_tools, list):
        raise ValueError("pinned Computer Use policy and snapshot must contain tool lists")
    snapshot_names = [
        tool.get("name") for tool in snapshot_tools if isinstance(tool, dict)
    ]
    if (
        len(snapshot_names) != len(snapshot_tools)
        or any(not isinstance(name, str) or not name for name in snapshot_names)
        or len(set(snapshot_names)) != len(snapshot_names)
        or snapshot_names != policy_tools
    ):
        raise ValueError("managed Computer Use policy does not match the pinned tool snapshot")


class _ArchiveDigestMismatch(http.client.IncompleteRead):
    """Signals a truncated/corrupted download so retry_urlopen shares its 3-attempt budget."""


def download(url: str, target: Path, *, expected_sha256: str | None = None) -> None:
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "avibe-desktop-cua-driver-builder/1"},
    )

    def write_stream(response) -> None:
        if response.status != 200:
            raise ValueError(f"download failed with HTTP {response.status}: {url}")
        try:
            with target.open("wb") as output:
                shutil.copyfileobj(response, output)
            if expected_sha256 is not None and digest(target) != expected_sha256:
                raise _ArchiveDigestMismatch(b"")
        except Exception:
            target.unlink(missing_ok=True)
            raise

    retry_urlopen = run_path(str(ROOT.parent / "scripts" / "release_asset_download.py"))["retry_urlopen"]
    try:
        retry_urlopen(request, write_stream, timeout=120)
    except _ArchiveDigestMismatch as exc:
        raise ValueError("downloaded source archive hash does not match sources.json") from exc


def extract_driver_source(manifest: dict, archive_path: Path, destination: Path) -> Path:
    """Extract only the pinned driver subtree from the verified source archive."""

    source = manifest["driver"]["source"]
    if digest(archive_path) != source["sha256"]:
        raise ValueError("Cua Driver source archive hash mismatch")
    archive_root = PurePosixPath(source["root"])
    driver_root = archive_root / "libs" / "cua-driver"
    extracted_files = 0
    with tarfile.open(archive_path, "r:gz") as archive:
        for member in archive.getmembers():
            path = PurePosixPath(member.name)
            if path.is_absolute() or ".." in path.parts:
                raise ValueError("unsafe Cua Driver source archive path")
            if path.parts[: len(driver_root.parts)] != driver_root.parts:
                continue
            relative = PurePosixPath(*path.parts[1:])
            target = destination.joinpath(*relative.parts)
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            if not member.isfile():
                raise ValueError("Cua Driver source subtree contains a non-regular file")
            extracted = archive.extractfile(member)
            if extracted is None:
                raise ValueError("Cua Driver source archive member could not be read")
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("wb") as output:
                shutil.copyfileobj(extracted, output)
            target.chmod(member.mode & 0o777)
            extracted_files += 1
    source_root = destination
    cargo_manifest = source_root / "libs" / "cua-driver" / "rust" / "Cargo.toml"
    if extracted_files == 0 or not cargo_manifest.is_file():
        raise ValueError("Cua Driver source archive is missing the pinned Rust workspace")
    # Git may find an enclosing checkout when TMPDIR points into one. In
    # that case git apply can silently skip every path outside its prefix.
    run_source_git(source_root, "init", "--quiet", "--template=")
    return source_root


def run(command: list[str], *, merge_stderr: bool = True, encoding: str | None = None) -> str:
    return subprocess.check_output(
        command,
        text=True,
        encoding=encoding,
        stderr=subprocess.STDOUT if merge_stderr else None,
    )


def run_source_git(source_root: Path, *arguments: str) -> None:
    subprocess.run(
        ["git", "-C", str(source_root), *arguments],
        check=True,
        env={key: value for key, value in os.environ.items() if not key.startswith("GIT_")},
    )


def apply_driver_patch(manifest: dict, source_root: Path) -> Path:
    patch = ROOT / "cua-driver" / manifest["driver"]["patch"]["file"]
    run_source_git(source_root, "apply", "--check", str(patch))
    run_source_git(source_root, "apply", str(patch))
    return patch


def apply_driver_patches(manifest: dict, source_root: Path, target: str) -> list[Path]:
    """Apply the complete ordered patch chain for the requested target."""
    patches: list[Path] = []
    for entry in patch_chain_for_target(manifest, target):
        selected = json.loads(json.dumps(manifest))
        selected["driver"]["patch"] = entry
        patches.append(apply_driver_patch(selected, source_root))
    return patches


def build_driver(manifest: dict, source_root: Path, target: str) -> Path:
    workspace = source_root / "libs" / "cua-driver" / "rust"
    target_dir = ROOT / "target" / "cua-driver-patched"
    environment = {
        **os.environ,
        "CARGO_INCREMENTAL": "0",
        "CARGO_TARGET_DIR": str(target_dir),
    }
    subprocess.run(
        [
            "cargo",
            "build",
            "--locked",
            "--release",
            "-p",
            "cua-driver",
            "--bin",
            "cua-driver",
            "--target",
            target,
        ],
        cwd=workspace,
        env=environment,
        check=True,
    )
    built = target_dir / target / "release" / ("cua-driver.exe" if target == WINDOWS_TARGET else "cua-driver")
    if not built.is_file():
        raise ValueError("patched Cua Driver build did not produce the expected binary")
    verify_architecture(built, target)
    return built


def verify_architecture(binary: Path, target: str) -> None:
    if target == WINDOWS_TARGET:
        release = run_path(str(ROOT.parent / "scripts" / "desktop_release.py"))
        release["verify_windows_driver_pe"](binary)
        return
    info = run(["lipo", "-info", str(binary)])
    arch = TARGET_ARCH[target]
    if arch not in info or "Non-fat file" not in info:
        raise ValueError(f"patched Cua Driver has the wrong architecture: {info}")


def verify_built_contract(binary: Path) -> None:
    """Compare every allowed tool against the fields dump-docs actually emits.

    Full output schemas, capabilities, risk and openWorldHint come from the
    canonical SDK inventory capture; dump-docs does not expose those fields.
    """
    if run([str(binary), "--version"], encoding="utf-8").strip() != "cua-driver 0.31.0":
        raise ValueError("patched Cua Driver reports an unexpected version")
    try:
        docs = json.loads(
            run([str(binary), "dump-docs", "--type", "mcp"], merge_stderr=False, encoding="utf-8")
        )
        tools = docs["tools"]
        by_name = {tool["name"]: tool for tool in tools}
        if len(by_name) != len(tools):
            raise ValueError("duplicate tool in dump-docs")
        snapshot = json.loads(TOOL_SNAPSHOT.read_text(encoding="utf-8"))
        for tool in snapshot["tools"]:
            expected = {
                "name": tool["name"],
                "description": tool["description"],
                "input_schema": tool["inputSchema"],
                "read_only": tool["annotations"]["readOnlyHint"],
                "destructive": tool["annotations"]["destructiveHint"],
                "idempotent": tool["annotations"]["idempotentHint"],
            }
            actual = by_name.get(tool["name"], {})
            if any(actual.get(key) != value for key, value in expected.items()):
                raise ValueError(f"metadata differs for {tool['name']}")
    except (OSError, json.JSONDecodeError, KeyError, TypeError, AttributeError, ValueError) as exc:
        raise ValueError("patched Cua Driver dump-docs does not match the pinned tool snapshot") from exc


def verify_windows_built_contract(binary: Path) -> None:
    """Check the final Windows binary against the captured tools/list surface."""
    if run([str(binary), "--version"], encoding="utf-8").strip() != "cua-driver 0.31.0":
        raise ValueError("patched Windows Cua Driver reports an unexpected version")
    try:
        capture = run_path(str(ROOT / "scripts" / "capture-windows-cua-driver.py"))
        tools_response, _tools_raw, _tools_stderr = capture["run_tools_list"](binary, timeout=120)
        actual_tools = tools_response["result"]["tools"]
        actual_by_name = {tool["name"]: tool for tool in actual_tools}
        docs = json.loads(
            run([str(binary), "dump-docs", "--type", "mcp"], merge_stderr=False, encoding="utf-8")
        )
        docs_by_name = {tool["name"]: tool for tool in docs["tools"]}
        snapshot = json.loads(WINDOWS_TOOL_SNAPSHOT.read_text(encoding="utf-8"))
        expected = {tool["name"]: tool for tool in snapshot["tools"]}
    except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
        raise ValueError("patched Windows Cua Driver tool metadata is unreadable") from exc
    if any(actual_by_name.get(name) != tool for name, tool in expected.items()):
        raise ValueError("patched Windows Cua Driver tools/list does not match the pinned tool snapshot")
    if any(docs_by_name.get(name, {}).get("input_schema") != tool["inputSchema"] for name, tool in expected.items()):
        raise ValueError("patched Windows Cua Driver dump-docs does not match the pinned tool snapshot")


def verify_desktop_control_contract(binary: Path) -> None:
    """Read full host metadata without a daemon, permissions, or GUI."""
    with tempfile.TemporaryDirectory(prefix="avibe-cua-desktop-contract-") as state:
        base = Path(state)
        for name in ("home", "avibe", "tmp"):
            (base / name).mkdir()
        env = {key: value for key, value in os.environ.items() if not key.startswith("CUA_DRIVER_")}
        env.update({
            "HOME": str(base / "home"),
            "AVIBE_HOME": str(base / "avibe"),
            "TMPDIR": str(base / "tmp"),
            "CUA_DRIVER_RS_HOME": str(base / "avibe"),
            "CUA_DRIVER_RS_TELEMETRY_ENABLED": "false",
            "CUA_DRIVER_RS_UPDATE_CHECK": "false",
            "CUA_DRIVER_EMBEDDED": "1",
            "CUA_DRIVER_HOST_BUNDLE_ID": "bot.avibe.desktop",
            "AVIBE_MAC_DESKTOP_CONTROL_POLICY": str(base / "unused-desktop-policy.json"),
        })
        for policy, snapshot, picker in (
            (DESKTOP_CONTROL_POLICY, DESKTOP_CONTROL_SNAPSHOT, False),
            (FILE_PICKER_POLICY, FILE_PICKER_SNAPSHOT, True),
        ):
            env["CUA_DRIVER_MANAGED_POLICY_FILE"] = str(policy)
            try:
                metadata = subprocess.check_output(
                    [str(binary), "dump-docs", "--type", "mcp-wire"],
                    env=env, encoding="utf-8", timeout=30,
                )
                actual = json.loads(metadata)["tools"]
                expected = json.loads(snapshot.read_text(encoding="utf-8"))["tools"]
                by_name = {tool["name"]: tool for tool in actual}
                if (len(by_name) != len(actual) or ("select_file" in by_name) != picker
                        or any(by_name.get(tool["name"]) != tool for tool in expected)):
                    raise ValueError("tool definitions differ")
            except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
                raise ValueError(
                    f"patched Cua Driver hosted metadata does not match {snapshot.parent.name}"
                ) from exc


def verify_windows_desktop_control_contract(binary: Path) -> None:
    """Read full Windows desktop-control host metadata without a daemon or GUI."""
    with tempfile.TemporaryDirectory(prefix="avibe-cua-win-desktop-contract-") as state:
        base = Path(state)
        for name in ("home", "avibe", "tmp"):
            (base / name).mkdir()
        env = {key: value for key, value in os.environ.items() if not key.startswith("CUA_DRIVER_")}
        env.update({
            "HOME": str(base / "home"),
            "USERPROFILE": str(base / "home"),
            "AVIBE_HOME": str(base / "avibe"),
            "TMP": str(base / "tmp"),
            "TEMP": str(base / "tmp"),
            "CUA_DRIVER_RS_HOME": str(base / "avibe"),
            "CUA_DRIVER_RS_TELEMETRY_ENABLED": "false",
            "CUA_DRIVER_RS_UPDATE_CHECK": "false",
            "CUA_DRIVER_EMBEDDED": "1",
            "CUA_DRIVER_MANAGED_POLICY_FILE": str(WINDOWS_DESKTOP_CONTROL_POLICY),
            "AVIBE_WINDOWS_DESKTOP_CONTROL_POLICY": str(base / "unused-desktop-policy.json"),
        })
        try:
            metadata = subprocess.check_output(
                [str(binary), "dump-docs", "--type", "mcp-wire"],
                env=env, encoding="utf-8", timeout=30,
            )
            actual = json.loads(metadata)["tools"]
            expected = json.loads(
                WINDOWS_DESKTOP_CONTROL_SNAPSHOT.read_text(encoding="utf-8")
            )["tools"]
            by_name = {tool["name"]: tool for tool in actual}
            if (
                len(by_name) != len(actual)
                or len(by_name) != len(expected)
                or any(by_name.get(tool["name"]) != tool for tool in expected)
            ):
                raise ValueError("tool definitions differ")
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
            raise ValueError(
                "patched Windows Cua Driver hosted metadata does not match the Windows desktop control profile"
            ) from exc


def sign_adhoc(binary: Path) -> None:
    """Sign the built helper ad hoc, as Apple's linker already does for arm64 output.

    The linker leaves x86_64 output unsigned, and a gh-v TEST build has Tauri sign
    the app ad hoc while bundling, which codesign refuses while a nested helper is
    unsigned. The packaging workflow still re-signs the helper from the inside out.
    """
    subprocess.run(["codesign", "--force", "--sign", "-", str(binary)], check=True)
    verify_code_signature(binary)


def verify_code_signature(binary: Path) -> None:
    subprocess.run(["codesign", "--verify", "--strict", str(binary)], check=True)


def provenance_record(
    manifest: dict, target: str, *, patch_sha256: str, binary_sha256: str
) -> dict:
    driver = manifest["driver"]
    patch = driver["windows"]["patch"] if target == WINDOWS_TARGET else driver["patch"]
    record = {
        "schema_version": 2,
        "version": driver["version"],
        "tag": driver["tag"],
        "source_commit": driver["source_commit"],
        "target": target,
        "arch": TARGET_ARCH[target],
        "source_archive": driver["source"]["archive"],
        "source_archive_sha256": driver["source"]["sha256"],
        "patch_variant": patch["variant"],
        "patch_file": patch["file"],
        "patch_sha256": patch_sha256,
        "patch_contract": patch["contract"],
        "tool_snapshot_sha256": digest(WINDOWS_TOOL_SNAPSHOT if target == WINDOWS_TARGET else TOOL_SNAPSHOT),
        "prepared_binary_sha256": binary_sha256,
        "build_origin": "repository_patch_built",
    }
    chain = patch_chain_for_target(manifest, target)
    record["patch_order"] = [entry["file"] for entry in chain]
    record["patch_chain"] = chain
    return record


def _unique_json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate provenance field")
    return result


def reuse_verified(
    manifest: dict,
    target: str,
    output: Path,
    *,
    verify_windows_contract: bool = True,
) -> bool:
    """Accept an already prepared helper only when it passes a fresh build's checks.

    The helper and its provenance must describe exactly the pinned source, patch,
    snapshot, and target, and the binary must hash to the recorded value. It then
    passes the same architecture and tool-contract checks as a helper built here,
    plus code-signature verification on macOS. When Windows contract verification
    is deferred, the caller's ordinary-user fixture verifies tools/list and
    dump-docs before packaging. Anything else is rebuilt from source.
    """
    provenance_path = output.with_name(f"{output.name}.provenance.json")
    if any(path.is_symlink() or not path.is_file() for path in (output, provenance_path)):
        return False
    try:
        recorded = json.loads(
            provenance_path.read_text(encoding="utf-8"),
            object_pairs_hook=_unique_json_object,
        )
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError):
        return False
    patch = ROOT / "cua-driver" / (
        manifest["driver"]["windows"]["patch"]["file"]
        if target == WINDOWS_TARGET else manifest["driver"]["patch"]["file"]
    )
    expected = provenance_record(
        manifest,
        target,
        patch_sha256=digest(patch),
        binary_sha256=digest(output),
    )
    if recorded != expected:
        return False
    try:
        verify_architecture(output, target)
        if target == WINDOWS_TARGET:
            if verify_windows_contract:
                verify_windows_built_contract(output)
                verify_windows_desktop_control_contract(output)
        else:
            verify_code_signature(output)
            verify_built_contract(output)
            verify_desktop_control_contract(output)
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"::warning::Rebuilding the Cua Driver; the prepared helper failed verification: {exc}")
        return False
    print(f"Reusing the verified prepared Cua Driver {expected['prepared_binary_sha256']}")
    return True


def prepare(
    target: str,
    *,
    source_archive: Path | None = None,
    output_dir: Path | None = None,
    reuse: bool = False,
    verify_windows_contract: bool = True,
    keep_arm64_linker_signature: bool = False,
) -> Path:
    if keep_arm64_linker_signature and target != "aarch64-apple-darwin":
        raise ValueError("only an arm64 acceptance build can keep its linker signature")
    if target not in TARGET_ARCH:
        raise ValueError("unsupported Cua Driver target")
    manifest = load_manifest()
    driver = manifest["driver"]
    destination = (output_dir or ROOT / "src-tauri" / "binaries").resolve()
    destination.mkdir(parents=True, exist_ok=True)
    output = destination / f"cua-driver-{target}{'.exe' if target == WINDOWS_TARGET else ''}"
    if reuse and reuse_verified(
        manifest,
        target,
        output,
        verify_windows_contract=verify_windows_contract,
    ):
        return output

    with tempfile.TemporaryDirectory(prefix="avibe-cua-driver-") as temporary:
        work = Path(temporary)
        resolved_archive = source_archive or work / driver["source"]["archive"]
        if source_archive is None:
            download(driver["source"]["url"], resolved_archive)
        source_root = extract_driver_source(manifest, resolved_archive, work / "source")
        patches = apply_driver_patches(manifest, source_root, target)
        prepared = build_driver(manifest, source_root, target)
        if target == WINDOWS_TARGET:
            if verify_windows_contract:
                verify_windows_built_contract(prepared)
                verify_windows_desktop_control_contract(prepared)
        else:
            if keep_arm64_linker_signature:
                verify_code_signature(prepared)
            else:
                sign_adhoc(prepared)
            verify_built_contract(prepared)
            verify_desktop_control_contract(prepared)
        temporary_output = destination / f".{output.name}.{os.getpid()}.tmp"
        shutil.copyfile(prepared, temporary_output)
        temporary_output.chmod(0o755)
        os.replace(temporary_output, output)
        base_patch = ROOT / "cua-driver" / (
            driver["windows"]["patch"]["file"]
            if target == WINDOWS_TARGET else driver["patch"]["file"]
        )
        provenance = provenance_record(
            manifest,
            target,
            patch_sha256=digest(base_patch),
            binary_sha256=digest(output),
        )
        provenance_output = output.with_name(f"{output.name}.provenance.json")
        temporary_provenance = destination / f".{provenance_output.name}.{os.getpid()}.tmp"
        temporary_provenance.write_text(
            json.dumps(provenance, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        os.replace(temporary_provenance, provenance_output)
    return output


def test_macos_desktop_control(source_archive: Path | None = None) -> None:
    """Test the pinned native code without starting an interactive driver."""
    if sys.platform != "darwin":
        raise ValueError("macOS desktop control tests require a macOS build host")
    manifest = load_manifest()
    source = manifest["driver"]["source"]
    # A runner's TMPDIR can make the core tests' Unix socket paths exceed
    # macOS's sockaddr_un limit. Keep the isolated test tree at a short path.
    with tempfile.TemporaryDirectory(prefix="avt-", dir="/private/tmp") as temporary:
        work = Path(temporary)
        if shutil.disk_usage(work).free < 20 * 1024**3:
            raise ValueError("the macOS desktop control test build needs at least 20 GiB free")
        archive = source_archive or work / source["archive"]
        if source_archive is None:
            download(source["url"], archive)
        root = extract_driver_source(manifest, archive, work / "source")
        apply_driver_patches(manifest, root, "aarch64-apple-darwin")
        for directory in ("home", "avibe", "tmp"):
            (work / directory).mkdir()
        subprocess.run(
            ["cargo", "test", "--locked", "-p", "platform-macos", "-p", "cua-driver-core", "--lib"],
            cwd=root / "libs/cua-driver/rust",
            check=True,
            env={
                **os.environ,
                "CARGO_TARGET_DIR": str(work / "target"),
                "CARGO_INCREMENTAL": "0",
                "CARGO_PROFILE_DEV_DEBUG": "0",
                "CARGO_PROFILE_DEV_BUILD_OVERRIDE_STRIP": "none",
                "CARGO_PROFILE_TEST_BUILD_OVERRIDE_STRIP": "none",
                "MACOSX_DEPLOYMENT_TARGET": "13.0",
                "CARGO_HOME": os.environ.get("CARGO_HOME", str(Path.home() / ".cargo")),
                "RUSTUP_HOME": os.environ.get("RUSTUP_HOME", str(Path.home() / ".rustup")),
                "HOME": str(work / "home"),
                "AVIBE_HOME": str(work / "avibe"),
                "TMPDIR": str(work / "tmp"),
            },
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check-manifest", action="store_true")
    parser.add_argument("--test-macos-desktop-control", action="store_true")
    parser.add_argument("--target", choices=TARGET_ARCH)
    parser.add_argument("--source-archive", type=Path)
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument(
        "--reuse-verified",
        action="store_true",
        help="keep an existing helper whose provenance and checks match the pinned inputs",
    )
    parser.add_argument(
        "--defer-windows-contract",
        action="store_true",
        help="build Windows without executing the helper; an ordinary-user fixture must verify it before packaging",
    )
    parser.add_argument("--keep-arm64-linker-signature", action="store_true",
                        help="unsigned acceptance: verify the existing arm64 signature instead of re-signing")
    args = parser.parse_args()
    if args.test_macos_desktop_control:
        test_macos_desktop_control(args.source_archive)
        return
    if args.check_manifest:
        load_manifest()
        if args.target is None:
            return
    if args.target is None:
        parser.error("--target is required unless only --check-manifest is used")
    output = prepare(
        args.target,
        source_archive=args.source_archive,
        output_dir=args.output_dir,
        reuse=args.reuse_verified,
        verify_windows_contract=not args.defer_windows_contract,
        keep_arm64_linker_signature=args.keep_arm64_linker_signature,
    )
    print(output)


if __name__ == "__main__":
    main()
