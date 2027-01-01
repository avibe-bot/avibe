#!/usr/bin/env python3
"""Produce and verify desktop TEST release assets for the existing release workflow."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import errno
import hashlib
import http.client
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from runpy import run_path


_versions = run_path(str(Path(__file__).with_name("release_package_version.py")))
package_version_from_release_tag = _versions["package_version_from_release_tag"]
_github = run_path(str(Path(__file__).with_name("github_release.py")))
# Schema 3 marks records whose macOS artifacts are Developer ID signed and
# notarized. Schema 1 and 2 records were published with ad-hoc macOS apps.
DESKTOP_SOURCE_SCHEMA_VERSION = 3
# Windows schema 4 adds the pinned, source-built Computer Use helper. Older
# Windows records remain verifiable; macOS records and packaging stay schema 3.
WINDOWS_DRIVER_SOURCE_SCHEMA_VERSION = 4
WINDOWS_INNER_SOURCE_SCHEMA_VERSION = 5
# First (major, minor, patch, rc) requiring both installed payload signatures.
WINDOWS_INNER_SIGNING_CUTOFF = (3, 2, 11, 1)
PUBLISHED_WHEEL_CUTOFF = (3, 2, 15, 6)
WINDOWS_SHELL_PATH = "avibe-desktop.exe"
WINDOWS_DRIVER_PATH = "computer-use/cua-driver.exe"
WINDOWS_OUTER_LAYER = "installer-certum-authenticode-timestamped"
PATCHED_DRIVER_FIELDS = (
    "version", "tag", "source_commit", "source_archive", "source_archive_sha256",
    "patch_variant", "patch_file", "patch_sha256", "patch_contract", "tool_snapshot_sha256",
)
DRIVER_PATCH_CHAIN_FIELDS = ("patch_order", "patch_chain")
PINNED_KEY = Path(__file__).resolve().parents[1] / 'desktop/updater/public-key.txt'
CUA_DRIVER_SOURCES = Path(__file__).resolve().parents[1] / "desktop" / "cua-driver" / "sources.json"
TARGETS = {
    "aarch64-apple-darwin": ("macos", "aarch64", ".dmg"),
    "x86_64-apple-darwin": ("macos", "x86_64", ".dmg"),
    "x86_64-pc-windows-msvc": ("windows", "x86_64", ".exe"),
}
RC_TAG = re.compile(r"gh-v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)rc(0|[1-9][0-9]*)")
STABLE_TAG = re.compile(r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
SHA = re.compile(r"[0-9a-f]{40}")
# The OS-signing layers a `.SIGNATURE` file names, by signing profile. A tag
# build must record its target's release profile; a manual build records the
# profile it actually produced.
SIGNING_PROFILES = {
    "macos": {
        "developer-id": (
            "runtime-developer-id-signed",
            "app-developer-id-notarized-stapled",
            "dmg-developer-id-notarized-stapled",
        ),
        "ad-hoc": ("runtime-unsigned", "app-adhoc", "dmg-unsigned-unnotarized"),
    },
    "windows": {
        "unsigned": ("installer-unsigned",),
        "certum-authenticode": (WINDOWS_OUTER_LAYER,),
        "certum-authenticode-inner": (
            WINDOWS_OUTER_LAYER,
            "shell-certum-authenticode-timestamped",
            "driver-certum-authenticode-timestamped",
        ),
    },
}
RELEASE_SIGNING_PROFILE = {"macos": "developer-id", "windows": "certum-authenticode"}
# The layers already-published schema 1 and 2 records carry.
LEGACY_SIGNATURE = {"macos": "app-adhoc\ndmg-unsigned-unnotarized\n", "windows": "installer-unsigned\n"}
SEMVER = re.compile(
    r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
    r"(?:-(?P<pre>[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
)


def desktop_version_from_tag(tag: str) -> str:
    if STABLE_TAG.fullmatch(tag):
        return tag[1:]
    match = RC_TAG.fullmatch(tag)
    if match is None:
        raise ValueError("desktop TEST release requires a canonical gh-vX.Y.ZrcN or vX.Y.Z tag")
    package_version = package_version_from_release_tag(tag)
    return package_version.replace("rc", "-rc.")


def _at_or_after(tag: str, cutoff: tuple[int, int, int, int]) -> bool:
    if match := RC_TAG.fullmatch(tag):
        return tuple(map(int, match.groups())) >= cutoff
    if match := STABLE_TAG.fullmatch(tag):
        return tuple(map(int, match.groups())) >= cutoff[:3]
    return False


def requires_inner_signing(tag: str) -> bool:
    return _at_or_after(tag, WINDOWS_INNER_SIGNING_CUTOFF)


def published_wheel(tag: str) -> dict[str, str] | None:
    """Pin the same Stage 1 asset for every target; historical builders need ui/dist instead."""
    desktop_version_from_tag(tag)
    if not _at_or_after(tag, PUBLISHED_WHEEL_CUTOFF):
        return None
    name = f"avibe_os-{package_version_from_release_tag(tag)}-py3-none-any.whl"
    release = json.loads(subprocess.check_output([
        "gh", "release", "view", tag, "--repo", "avibe-bot/avibe", "--json", "tagName,isDraft,assets",
    ], text=True))
    matches = [asset for asset in release["assets"] if asset.get("name") == name]
    if release.get("tagName") != tag or release.get("isDraft") is not False or len(matches) != 1:
        raise ValueError(f"Expected exactly one published wheel {name} on {tag}")
    asset = matches[0]
    checksum = asset.get("digest")
    if (asset.get("state") != "uploaded" or type(asset.get("size")) is not int or asset["size"] <= 0
            or not isinstance(checksum, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", checksum)):
        raise ValueError(f"Invalid published wheel or SHA-256 for {name}")
    return {"name": name, "sha256": checksum.removeprefix("sha256:")}


def release_targets(tag: str) -> tuple[str, ...]:
    """The complete publication set, not a caller-selectable subset.

    RCs ship Apple silicon and Windows; stable must still ship Intel macOS too.
    Installed shells discover candidates from their own complete signed asset
    set, so an Intel shell skips an RC without Intel artifacts.
    """
    desktop_version_from_tag(tag)  # Reject noncanonical tags before selecting a policy.
    if RC_TAG.fullmatch(tag):
        return tuple(target for target in TARGETS if target != "x86_64-apple-darwin")
    return tuple(TARGETS)


def git_output(*args: str) -> str:
    return subprocess.check_output(["git", *args], text=True).strip()


def resolve(tag: str, source_sha: str | None = None) -> dict[str, str]:
    version = desktop_version_from_tag(tag)
    actual = git_output("rev-parse", "--verify", f"refs/tags/{tag}^{{commit}}")
    if SHA.fullmatch(actual) is None or (source_sha is not None and actual != source_sha):
        raise ValueError("desktop release tag does not match the exact source SHA")
    return {"tag": tag, "source_sha": actual, "version": version,
            # Older tagged tooling doesn't emit this: never flip a legacy silent body on recovery.
            **({"deferred_announcement": "true"} if STABLE_TAG.fullmatch(tag) else {}),
            "package_version": package_version_from_release_tag(tag),
            **({"published_wheel": "true"} if _at_or_after(tag, PUBLISHED_WHEEL_CUTOFF) else {}),
            "inner_signing": "true" if requires_inner_signing(tag) else "false",
            "targets": json.dumps(release_targets(tag), separators=(",", ":"))}


def _numeric_version(value: str) -> tuple[int, ...]:
    if re.fullmatch(r"[0-9]+(?:\.[0-9]+)*", value) is None:
        raise ValueError(f"Invalid Mach-O build version: {value}")
    parts = tuple(int(part) for part in value.split("."))
    while len(parts) > 1 and parts[-1] == 0:
        parts = parts[:-1]
    return parts


def parse_macos_build_versions(output: str) -> list[tuple[str, str, str]]:
    records: list[tuple[str, str, str]] = []
    command: str | None = None
    deployment_target: str | None = None
    sdk: str | None = None

    def finish_command() -> None:
        nonlocal command, deployment_target, sdk
        if command in {"LC_BUILD_VERSION", "LC_VERSION_MIN_MACOSX"}:
            if deployment_target is None or sdk is None:
                raise ValueError(f"Incomplete {command} command")
            _numeric_version(deployment_target)
            _numeric_version(sdk)
            records.append((command, deployment_target, sdk))
        command = None
        deployment_target = None
        sdk = None

    for line in output.splitlines():
        fields = line.split()
        if len(fields) >= 2 and fields[:2] == ["Load", "command"]:
            finish_command()
        elif len(fields) == 2 and fields[0] == "cmd":
            command = fields[1]
        elif command == "LC_BUILD_VERSION" and len(fields) == 2:
            if fields[0] == "minos":
                deployment_target = fields[1]
            elif fields[0] == "sdk":
                sdk = fields[1]
        elif command == "LC_VERSION_MIN_MACOSX" and len(fields) == 2:
            if fields[0] == "version":
                deployment_target = fields[1]
            elif fields[0] == "sdk":
                sdk = fields[1]
    finish_command()
    if not records:
        raise ValueError(
            "Mach-O binary has no LC_BUILD_VERSION or LC_VERSION_MIN_MACOSX command"
        )
    return records


def parse_macos_binary_spec(spec: str) -> tuple[Path, str]:
    try:
        binary, maximum_deployment_target = spec.rsplit("=", 1)
    except ValueError as exc:
        raise ValueError(
            f"Invalid macOS binary spec {spec!r}; expected PATH=MAX_DEPLOYMENT_TARGET"
        ) from exc
    if not binary:
        raise ValueError(f"Invalid macOS binary spec {spec!r}: path is empty")
    _numeric_version(maximum_deployment_target)
    return Path(binary), maximum_deployment_target


def verify_macos_build_versions(
    binaries: list[tuple[Path, str]],
    *,
    minimum_sdk: str,
) -> None:
    minimum_sdk_value = _numeric_version(minimum_sdk)
    for binary, maximum_deployment_target in binaries:
        maximum_deployment_target_value = _numeric_version(maximum_deployment_target)
        if binary.is_symlink() or not binary.is_file():
            raise ValueError(f"Missing or invalid Mach-O binary: {binary}")
        architectures = subprocess.check_output(
            ["lipo", "-archs", str(binary)],
            text=True,
            stderr=subprocess.STDOUT,
        ).split()
        if not architectures:
            raise ValueError(f"Mach-O binary has no architecture: {binary}")
        for architecture in architectures:
            output = subprocess.check_output(
                ["otool", "-arch", architecture, "-l", str(binary)],
                text=True,
                stderr=subprocess.STDOUT,
            )
            records = parse_macos_build_versions(output)
            if len(records) != 1:
                raise ValueError(
                    f"{binary} [{architecture}]: expected exactly one "
                    "LC_BUILD_VERSION or LC_VERSION_MIN_MACOSX command, "
                    f"got {len(records)}"
                )
            command, deployment_target, sdk = records[0]
            print(
                f"{binary} [{architecture}]: "
                f"{command} deployment target {deployment_target}, sdk {sdk}"
            )
            if _numeric_version(sdk) < minimum_sdk_value:
                raise ValueError(
                    f"{binary} [{architecture}]: expected {command} sdk >= "
                    f"{minimum_sdk}, got {sdk}"
                )
            if _numeric_version(deployment_target) > maximum_deployment_target_value:
                raise ValueError(
                    f"{binary} [{architecture}]: expected {command} deployment "
                    f"target <= {maximum_deployment_target}, got {deployment_target}"
                )


def prepare(
    version: str,
    tag: str,
    source_sha: str,
    config: Path,
    env_file: Path,
    target: str | None = None,
) -> None:
    match = SEMVER.fullmatch(version)
    if match is None or any(
        part.isdigit() and len(part) > 1 and part.startswith("0")
        for part in (match["pre"] or "").split(".")
    ):
        raise ValueError("version must be valid SemVer")
    override = {"version": version}
    if tag:
        if target is not None and target not in release_targets(tag):
            raise ValueError("Desktop target is not published for this release channel")
        resolved = resolve(tag, source_sha)
        if git_output("rev-parse", "HEAD") != source_sha or version != resolved["version"]:
            raise ValueError("desktop checkout/version does not match the release tag")
        # Tauri never signs with an identity: macOS Developer ID signing and
        # notarization belong to desktop/scripts/macos_signing.py. Windows
        # Authenticode belongs to isolated Certum jobs, never the build.
        override["bundle"] = {
            "macOS": {"signingIdentity": "-"},
            "windows": {"certificateThumbprint": None, "signCommand": None},
        }
        with env_file.open("a", encoding="utf-8") as stream:
            for key in ("SETUPTOOLS_SCM_PRETEND_VERSION", "SETUPTOOLS_SCM_PRETEND_VERSION_FOR_AVIBE_OS"):
                stream.write(f"{key}={resolved['package_version']}\n")
    if target is not None:
        if target not in TARGETS:
            raise ValueError("unknown desktop release target")
        if TARGETS[target][0] == "macos":
            bundle = override.setdefault("bundle", {})
            macos = bundle.setdefault("macOS", {})
            # Tauri seals the bundle ad hoc with the hardened runtime and the
            # checked-in entitlements; a signed build then re-signs it.
            macos["signingIdentity"] = "-"
            macos["files"] = {
                "Helpers/cua-driver": f"binaries/cua-driver-{target}",
            }
            resources = bundle.setdefault("resources", {})
            resources.update(
                {
                    "../cua-driver/policy-macos.yaml": "computer-use/policy.yaml",
                    "../cua-driver/tools-v0.31.0.json": "computer-use/tools-v0.31.0.json",
                    # Released pairs selected for a Runtime without the current
                    # profile marker (core/computer_use.py, docs/desktop-computer-use.md).
                    "../cua-driver/legacy/policy.yaml": "computer-use/legacy/policy.yaml",
                    "../cua-driver/legacy/tools-v0.31.0.json": "computer-use/legacy/tools-v0.31.0.json",
                    "../cua-driver/menu/policy.yaml": "computer-use/menu/policy.yaml",
                    "../cua-driver/menu/tools-v0.31.0.json": "computer-use/menu/tools-v0.31.0.json",
                    "../cua-driver/desktop-control/policy.yaml": "computer-use/desktop-control/policy.yaml",
                    "../cua-driver/desktop-control/tools-v0.31.0.json": "computer-use/desktop-control/tools-v0.31.0.json",
                    "../cua-driver/file-picker/policy.yaml": "computer-use/file-picker/policy.yaml",
                    "../cua-driver/file-picker/tools-v0.31.0.json": "computer-use/file-picker/tools-v0.31.0.json",
                    "../cua-driver/LICENSE.md": "computer-use/LICENSE.md",
                    "../cua-driver/sources.json": "computer-use/sources.json",
                    f"binaries/cua-driver-{target}.provenance.json": "computer-use/driver-provenance.json",
                }
            )
        elif target == "x86_64-pc-windows-msvc":
            override.setdefault("bundle", {}).setdefault("resources", {}).update(
                {
                    f"binaries/cua-driver-{target}.exe": "computer-use/cua-driver.exe",
                    "../cua-driver/policy.yaml": "computer-use/policy.yaml",
                    "../cua-driver/tools-windows-v0.31.0.json": "computer-use/tools-windows-v0.31.0.json",
                    "../cua-driver/legacy/policy.yaml": "computer-use/legacy/policy.yaml",
                    "../cua-driver/legacy/tools-windows-v0.31.0.json": "computer-use/legacy/tools-windows-v0.31.0.json",
                    "../cua-driver/desktop-control/policy-windows.yaml": "computer-use/desktop-control/policy.yaml",
                    "../cua-driver/desktop-control/tools-windows-v0.31.0.json": "computer-use/desktop-control/tools-windows-v0.31.0.json",
                    "../cua-driver/LICENSE.md": "computer-use/LICENSE.md",
                    "../cua-driver/sources.json": "computer-use/sources.json",
                    f"binaries/cua-driver-{target}.exe.provenance.json": "computer-use/driver-provenance.json",
                }
            )
    config.write_text(json.dumps(override) + "\n", encoding="utf-8")


def digest(path: Path) -> str:
    result = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            result.update(block)
    return result.hexdigest()


def signature(target: str, profile: str | None = None) -> str:
    system = TARGETS[target][0]
    layers = SIGNING_PROFILES[system].get(profile or RELEASE_SIGNING_PROFILE[system])
    if layers is None:
        raise ValueError("Unknown signing profile for this desktop target")
    return "".join(f"{layer}\n" for layer in layers)


def release_signature(target: str, tag: str) -> str:
    """Return the current release policy for the target's channel."""
    system = TARGETS[target][0]
    if system == "windows":
        if not (RC_TAG.fullmatch(tag) or STABLE_TAG.fullmatch(tag)):
            return signature(target, "unsigned")
        if requires_inner_signing(tag):
            return signature(target, "certum-authenticode-inner")
    return signature(target)


def asset_names(version: str, target: str) -> list[str]:
    prefix = f"Avibe_{version}_{target}"
    return [prefix + TARGETS[target][2], prefix + ".runtime-manifest.json",
            prefix + ".SOURCE.json", prefix + ".SIGNATURE", prefix + ".SHA256SUMS"]


def pinned_driver_source(target: str | None = None) -> dict:
    source = json.loads(CUA_DRIVER_SOURCES.read_text(encoding="utf-8"))["driver"]
    return _driver_source_fields(source, target)


def _driver_source_fields(source: dict, target: str | None = None) -> dict:
    patch = source["windows"]["patch"] if target == "x86_64-pc-windows-msvc" else source["patch"]
    pinned = {
        "version": source["version"],
        "tag": source["tag"],
        "source_commit": source["source_commit"],
        "release_checksums_sha256": source["release_checksums_sha256"],
        "archive": source["macos"]["asset"],
        "archive_sha256": source["macos"]["sha256"],
        "source_archive": source["source"]["archive"],
        "source_archive_sha256": source["source"]["sha256"],
        "patch_variant": patch["variant"],
        "patch_file": patch["file"],
        "patch_sha256": patch["sha256"],
        "patch_contract": patch["contract"],
        "tool_snapshot_sha256": (
            source["windows"]["tool_snapshot_sha256"]
            if target == "x86_64-pc-windows-msvc" else source["tool_snapshot_sha256"]
        ),
    }
    if target == "x86_64-pc-windows-msvc":
        pinned["patch_order"] = source["windows"]["patch_order"]
        pinned["patch_chain"] = source["windows"]["patches"]
    elif "patches" in source["macos"]:
        pinned["patch_order"] = source["macos"]["patch_order"]
        pinned["patch_chain"] = source["macos"]["patches"]
    return pinned


def _historical_driver_source(tag: str, source_sha: str, target: str | None = None) -> dict:
    """Read a tag-bound immutable manifest only for historical verification."""
    desktop_version_from_tag(tag)
    if SHA.fullmatch(source_sha) is None:
        raise ValueError("Invalid source SHA")
    # Never inherit the caller's cwd (for example an enclosing Bot repository).
    command = ["git", "-C", str(Path(__file__).resolve().parents[1])]
    environment = {
        **os.environ,
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_NO_REPLACE_OBJECTS": "1",
    }
    unavailable = (
        "Desktop Cua Driver provenance needs local historical Git data: "
        f"ensure this repository contains trusted tag {tag}, commit {source_sha}, "
        "and its desktop/cua-driver/sources.json; no automatic fetch is performed"
    )
    try:
        commit = subprocess.check_output(
            [*command, "rev-parse", "--verify", f"refs/tags/{tag}^{{commit}}"],
            text=True, encoding="utf-8", stderr=subprocess.PIPE, env=environment,
        ).strip()
    except (OSError, UnicodeError, subprocess.CalledProcessError) as exc:
        raise ValueError(unavailable) from exc
    if commit != source_sha:
        raise ValueError("Desktop Cua Driver provenance tag does not match the requested source SHA")
    try:
        contents = subprocess.check_output(
            [*command, "show", f"{source_sha}:desktop/cua-driver/sources.json"],
            text=True, encoding="utf-8", stderr=subprocess.PIPE, env=environment,
        )
        manifest = json.loads(contents)
        if not isinstance(manifest, dict) or manifest.get("schema_version") != 1:
            raise ValueError("unsupported historical source manifest")
        return _driver_source_fields(manifest["driver"], target)
    except (OSError, UnicodeError, subprocess.CalledProcessError, ValueError, KeyError, TypeError) as exc:
        raise ValueError(unavailable) from exc


def verify_windows_driver_pe(binary: Path) -> None:
    """Reject non-PE, 32-bit, ARM64, DLL and truncated images without executing them."""
    if binary.is_symlink() or not binary.is_file():
        raise ValueError("Invalid Windows Cua Driver file")
    size = binary.stat().st_size
    with binary.open("rb") as stream:
        dos = stream.read(64)
        if len(dos) != 64 or dos[:2] != b"MZ":
            raise ValueError("Windows Cua Driver is not a PE executable")
        offset = int.from_bytes(dos[60:64], "little")
        if offset < 64 or offset + 24 > size:
            raise ValueError("Windows Cua Driver has a truncated PE header")
        stream.seek(offset)
        header = stream.read(24)
        machine = int.from_bytes(header[4:6], "little")
        sections = int.from_bytes(header[6:8], "little")
        optional_size = int.from_bytes(header[20:22], "little")
        flags = int.from_bytes(header[22:24], "little")
        if (
            header[:4] != b"PE\x00\x00"
            or machine != 0x8664
            or not sections
            or optional_size < 112
            or offset + 24 + optional_size + sections * 40 > size
            or not flags & 0x0002
            or flags & 0x2000
            or stream.read(2) != b"\x0b\x02"
        ):
            raise ValueError("Windows Cua Driver must be an AMD64 PE32+ executable")


def validate_manifest(manifest: dict, target: str, tag: str) -> None:
    expected_os, arch, _ = TARGETS[target]
    if (manifest.get("schema_version"), manifest.get("os"), manifest.get("arch")) != (2, expected_os, arch):
        raise ValueError("Runtime manifest target/schema mismatch")
    if tag and manifest.get("runtime_version") != package_version_from_release_tag(tag):
        raise ValueError("bundled Avibe version does not match the release tag")
    for field in ("archive_sha256", "tree_sha256"):
        if re.fullmatch(r"[0-9a-f]{64}", str(manifest.get(field))) is None:
            raise ValueError(f"Invalid Runtime {field}")
    for field in ("archive_size", "entry_count", "unpacked_size"):
        if type(manifest.get(field)) is not int or manifest[field] <= 0:
            raise ValueError(f"Invalid Runtime {field}")


def driver_provenance(
    target: str,
    prepared_driver: Path,
    provenance_path: Path,
    *,
    packaged_driver: Path | None = None,
    packaged_cdhash: str | None = None,
    signed_windows_driver: bool = False,
) -> dict:
    windows = target == "x86_64-pc-windows-msvc"
    if windows:
        if packaged_cdhash is not None:
            raise ValueError("Windows Cua Driver must not carry a macOS code signature")
        verify_windows_driver_pe(prepared_driver)
    if prepared_driver.is_symlink() or not prepared_driver.is_file():
        raise ValueError("Invalid prepared Cua Driver provenance")
    provenance = (read_evidence(provenance_path) if signed_windows_driver else
                  json.loads(provenance_path.read_text(encoding="utf-8")))
    required_hashes = (
        "source_archive_sha256",
        "patch_sha256",
        "tool_snapshot_sha256",
        "prepared_binary_sha256",
    )
    pinned = pinned_driver_source(target)
    patched_fields = PATCHED_DRIVER_FIELDS
    if "patch_chain" in pinned:
        patched_fields += DRIVER_PATCH_CHAIN_FIELDS
    if (
        provenance.get("schema_version") != 2
        or any(provenance.get(field) != pinned[field] for field in patched_fields)
        or provenance.get("target") != target
        or provenance.get("arch") != TARGETS[target][1].replace("aarch64", "arm64")
        or provenance.get("build_origin") != "repository_patch_built"
        or any(re.fullmatch(r"[0-9a-f]{64}", str(provenance.get(field))) is None for field in required_hashes)
        or digest(prepared_driver) != provenance.get("prepared_binary_sha256")
    ):
        raise ValueError("Invalid prepared Cua Driver provenance")
    if packaged_driver is None and packaged_cdhash is None:
        return provenance
    if windows:
        verify_windows_driver_pe(packaged_driver)
        packaged_sha = digest(packaged_driver)
        if signed_windows_driver:
            if "packaged_sha256" in provenance:
                raise ValueError("Prepared Windows Cua Driver provenance already contains a packaged digest")
            # The extraction receipt alone cannot establish that the signed PE
            # contains the code built and measured by the preparation gate.
            certum = run_path(str(Path(__file__).with_name("certum_signing.py")))
            certum["verify_payload_unchanged"](prepared_driver, packaged_driver)
        elif packaged_sha != provenance["prepared_binary_sha256"]:
            raise ValueError("Windows Cua Driver changed after preparation")
        return {**provenance, "packaged_sha256": packaged_sha}
    if (
        packaged_driver is None
        or packaged_driver.is_symlink()
        or not packaged_driver.is_file()
        or re.fullmatch(r"[0-9a-f]{40,64}", str(packaged_cdhash)) is None
    ):
        raise ValueError("Invalid packaged Cua Driver provenance")
    return {
        **provenance,
        "packaged_sha256": digest(packaged_driver),
        "packaged_cdhash": packaged_cdhash,
    }


def verify_driver_prepared(
    target: str,
    driver: Path,
    provenance_path: Path,
    *,
    windows_evidence: Path | None = None,
    summary: Path | None = None,
) -> None:
    provenance = driver_provenance(target, driver, provenance_path)
    if windows_evidence is None:
        if summary is not None:
            raise ValueError("Driver summary requires Windows capture evidence")
        return
    if target != "x86_64-pc-windows-msvc":
        raise ValueError("Windows capture evidence requires the Windows target")
    # The ordinary-user fixture copies the staged EXE into its ACL-isolated bin.
    # Bind both that copy and its capture record back to the installer input,
    # not merely to the same source revision or an earlier CI build.
    production = windows_evidence / "production"
    capture = json.loads((production / "capture.json").read_text(encoding="utf-8"))
    native = json.loads((windows_evidence / "provenance.json").read_text(encoding="utf-8-sig"))
    expected = provenance["prepared_binary_sha256"]
    if (
        capture.get("binary_sha256") != expected
        or native.get("production_binary_sha256") != expected
        or digest(production / "cua-driver.exe") != expected
    ):
        raise ValueError("Windows Cua Driver capture does not match the staged installer input")
    if summary is not None:
        with summary.open("a", encoding="utf-8") as stream:
            stream.write(
                "\n### Windows Cua Driver packaging gate\n\n"
                f"- Packaged candidate SHA-256: `{expected}`\n"
                f"- Committed Windows tool snapshot SHA-256: `{provenance['tool_snapshot_sha256']}`\n"
                "- tools/list and dump-docs: exact staged EXE (ordinary-user fixture copy).\n"
                "- 11 native selectors: separate source-built Rust test executables, not production EXE actions.\n"
            )


def read_evidence(path: Path) -> dict:
    def unique_fields(pairs: list) -> dict:
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("Duplicate desktop evidence field")
        return result

    if path.is_symlink() or not path.is_file():
        raise ValueError("Desktop evidence must be a regular file")
    value = json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=unique_fields)
    if not isinstance(value, dict):
        raise ValueError("Desktop evidence must be a JSON object")
    return value


def validate_installed_hashes(hashes: object, packaged_driver_sha: str) -> None:
    if (not isinstance(hashes, dict) or set(hashes) != {WINDOWS_SHELL_PATH, WINDOWS_DRIVER_PATH}
            or any(not isinstance(h, str) or not re.fullmatch(r"[0-9a-f]{64}", h) for h in hashes.values())
            or hashes[WINDOWS_DRIVER_PATH] != packaged_driver_sha
            or hashes[WINDOWS_SHELL_PATH] == packaged_driver_sha):
        raise ValueError("Invalid installed Windows payload hashes")


def validate_windows_driver_record(target: str, driver: dict, *, inner_signed: bool) -> None:
    _validate_windows_driver_fields(target, driver, pinned_driver_source(target), inner_signed=inner_signed)


def _validate_windows_driver_fields(target: str, driver: dict, pinned: dict, *, inner_signed: bool) -> None:
    fields = PATCHED_DRIVER_FIELDS
    if inner_signed:
        fields += ("patch_order", "patch_chain")
    if (
        not isinstance(driver, dict)
        or driver.get("schema_version") != 2
        or any(driver.get(field) != pinned[field] for field in fields)
        or driver.get("target") != target or driver.get("arch") != "x86_64"
        or driver.get("build_origin") != "repository_patch_built"
        or re.fullmatch(r"[0-9a-f]{64}", str(driver.get("prepared_binary_sha256"))) is None
        or "packaged_cdhash" in driver
    ):
        raise ValueError("Desktop Windows Cua Driver provenance mismatch")
    if inner_signed:
        if (set(driver) != {*fields, "schema_version", "target", "arch", "build_origin",
                            "prepared_binary_sha256", "packaged_sha256"}
                or type(driver["schema_version"]) is not int
                or not isinstance(driver["prepared_binary_sha256"], str)
                or not isinstance(driver["packaged_sha256"], str)
                or not re.fullmatch(r"[0-9a-f]{64}", driver["packaged_sha256"])
                or driver["prepared_binary_sha256"] == driver["packaged_sha256"]):
            raise ValueError("Invalid signed Windows Cua Driver provenance")
    elif driver.get("packaged_sha256") != driver["prepared_binary_sha256"]:
        raise ValueError("Desktop Windows Cua Driver provenance mismatch")


def record(*, version: str, target: str, tag: str, source_sha: str,
           installer: Path, runtime: Path, output: Path, signing: str,
           intermediate: bool = False,
           prepared_driver: Path | None = None,
           driver: Path | None = None, driver_provenance_path: Path | None = None,
           driver_cdhash: str | None = None, inner_receipt: Path | None = None) -> None:
    if SHA.fullmatch(source_sha) is None:
        raise ValueError("Invalid source SHA")
    if tag and target not in release_targets(tag):
        raise ValueError("Desktop target is not published for this release channel")
    inner_signed = TARGETS[target][0] == "windows" and requires_inner_signing(tag)
    if (inner_receipt is not None) != inner_signed:
        raise ValueError("Windows inner receipt does not match the release policy")
    signature_text = signature(target, signing)
    if (signing == "certum-authenticode-inner") != inner_signed or (inner_signed and intermediate):
        raise ValueError("Windows inner signing profile does not match the release policy")
    if tag and not intermediate and (version != desktop_version_from_tag(tag) or signature_text != release_signature(target, tag)):
        raise ValueError("Release version/signature policy mismatch")
    manifest_path = runtime / "runtime-manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    validate_manifest(manifest, target, tag)
    archive = runtime / "runtime.zip"
    if (manifest.get("archive") != archive.name or archive.stat().st_size != manifest["archive_size"]
            or digest(archive) != manifest["archive_sha256"]):
        raise ValueError("Runtime archive hash/size mismatch")
    if installer.suffix != TARGETS[target][2] or installer.stat().st_size == 0:
        raise ValueError("Missing or wrong installer")
    names = asset_names(version, target)
    source = {
        "schema_version": WINDOWS_DRIVER_SOURCE_SCHEMA_VERSION if TARGETS[target][0] == "windows" else DESKTOP_SOURCE_SCHEMA_VERSION,
        "tag": tag, "source_sha": source_sha,
        "version": version, "target": target,
        "package_version": manifest["runtime_version"],
    }
    driver_values = (prepared_driver, driver, driver_provenance_path, driver_cdhash)
    if TARGETS[target][0] == "macos":
        if any(value is None for value in driver_values):
            raise ValueError("macOS desktop artifacts require Cua Driver provenance")
        source["computer_use_driver"] = driver_provenance(
            target,
            prepared_driver,
            driver_provenance_path,
            packaged_driver=driver,
            packaged_cdhash=driver_cdhash,
        )
    else:
        if prepared_driver is None or driver is None or driver_provenance_path is None:
            raise ValueError("Windows desktop artifacts require Cua Driver provenance")
        source["computer_use_driver"] = driver_provenance(
            target, prepared_driver, driver_provenance_path,
            packaged_driver=driver, packaged_cdhash=driver_cdhash, signed_windows_driver=inner_signed,
        )
        if inner_signed:
            evidence = read_evidence(inner_receipt)
            if (set(evidence) != {"source_sha", "target", "installed_sha256"}
                    or evidence["source_sha"] != source_sha or evidence["target"] != target):
                raise ValueError("Windows inner receipt identity mismatch")
            driver_record = source["computer_use_driver"]
            validate_windows_driver_record(target, driver_record, inner_signed=True)
            validate_installed_hashes(evidence["installed_sha256"], driver_record["packaged_sha256"])
            source.update(schema_version=WINDOWS_INNER_SOURCE_SCHEMA_VERSION,
                          installed_sha256=evidence["installed_sha256"])
    output.mkdir(parents=True, exist_ok=True)
    if list(output.iterdir()):
        raise ValueError("Desktop artifact output must be empty")
    shutil.copyfile(installer, output / names[0])
    shutil.copyfile(manifest_path, output / names[1])
    (output / names[2]).write_text(json.dumps(source, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    (output / names[3]).write_text(signature_text, encoding="utf-8")
    (output / names[4]).write_text(checksum_text(output, set(names[:4])), encoding="utf-8")


def require_pinned_key(public: str, key_file: Path) -> None:
    if not public or public != key_file.read_text(encoding='ascii').removesuffix('\n'):
        raise ValueError('Updater public key does not match desktop/updater/public-key.txt')


def checksum_text(directory: Path, entries: set[str]) -> str:
    lines = []
    for name in sorted(entries):
        path = directory / name
        if path.is_symlink() or not path.is_file() or not path.stat().st_size:
            raise ValueError(f"Missing/empty/non-regular desktop asset: {name}")
        lines.append(f"{digest(path)}  {name}\n")
    return "".join(lines)


def verify_checksums(directory: Path, names: list[str]) -> Path:
    # Manual/pre-updater bundles use the producing OS's native line endings.
    sums = directory / names[4]
    if sums.read_text(encoding='utf-8') != checksum_text(directory, set(names[:4])):
        raise ValueError('Desktop asset hash mismatch')
    return sums


def _stage_targets(tag: str, macos_only: bool) -> tuple[str, ...]:
    # No caller-supplied subset: require every Mac for the channel even when Windows is withheld.
    return tuple(t for t in release_targets(tag) if not macos_only or TARGETS[t][0] == 'macos')


def expected_asset_names(tag: str, *, updater_enabled: bool, macos_only: bool = False) -> set[str]:
    version = desktop_version_from_tag(tag)
    targets = _stage_targets(tag, macos_only)
    expected = {name for target in targets for name in asset_names(version, target)}
    if updater_enabled:
        updater = run_path(str(Path(__file__).with_name("desktop_updater.py")))
        for target in targets:
            expected.update(updater["checksum_entries"](version, target))
            # Release evidence for the manual installer, not an updater client input.
            expected.add(f"Avibe_{version}_{target}.SHA256SUMS.sig")
    return expected


def verify(directory: Path, tag: str, source_sha: str, *, updater_enabled: bool = False,
           macos_only: bool = False) -> list[Path]:
    version = desktop_version_from_tag(tag)
    if SHA.fullmatch(source_sha) is None:
        raise ValueError("Invalid source SHA")
    targets = _stage_targets(tag, macos_only)
    expected = expected_asset_names(tag, updater_enabled=updater_enabled, macos_only=macos_only)
    if updater_enabled:
        updater = run_path(str(Path(__file__).with_name("desktop_updater.py")))
        public = os.environ.get("AVIBE_DESKTOP_UPDATER_PUBLIC_KEY", "")
        require_pinned_key(public, PINNED_KEY)
    if {path.name for path in directory.iterdir()} != expected:
        raise ValueError("Desktop asset set must contain exactly the release channel's targets and their metadata")
    if updater_enabled:
        updater['verify'](directory, tag, source_sha, PINNED_KEY, targets)
    wheel = published_wheel(tag)
    for target in targets:
        names = asset_names(version, target)
        for name in names:
            path = directory / name
            if path.is_symlink() or not path.is_file() or path.stat().st_size == 0:
                raise ValueError(f"Missing/empty/non-regular desktop asset: {name}")
        if updater_enabled:
            updater['verify_sums'](directory, version, target, public)
        else:
            verify_checksums(directory, names)
        # Select the parser from the admitted tag and target, never a field in
        # the evidence. Other records keep the original UTF-8 JSON decoder
        # (no BOM, last duplicate wins) and numeric schema comparisons.
        source_path = directory / names[2]
        inner_signed = TARGETS[target][0] == "windows" and requires_inner_signing(tag)
        if inner_signed:
            source = read_evidence(source_path)
            schema_version = source.get("schema_version")
            if type(schema_version) is not int or schema_version != WINDOWS_INNER_SOURCE_SCHEMA_VERSION:
                raise ValueError("Desktop source provenance schema mismatch")
        else:
            source = json.loads(source_path.read_text(encoding="utf-8"))
            schema_version = source.get("schema_version")
            supported_schemas = {1, 2, DESKTOP_SOURCE_SCHEMA_VERSION}
            if TARGETS[target][0] == "windows":
                supported_schemas.add(WINDOWS_DRIVER_SOURCE_SCHEMA_VERSION)
            if schema_version not in supported_schemas:
                raise ValueError("Desktop source provenance schema mismatch")
        expected_source = {"schema_version": schema_version, "tag": tag, "source_sha": source_sha,
                           "version": version, "target": target,
                           "package_version": package_version_from_release_tag(tag)}
        driver = source.pop("computer_use_driver", None)
        if TARGETS[target][0] == "macos":
            pinned = pinned_driver_source()
            legacy_fields = (
                "version",
                "tag",
                "source_commit",
                "release_checksums_sha256",
                "archive",
                "archive_sha256",
            )
            patched_fields = PATCHED_DRIVER_FIELDS
            legacy_hashes = (
                "release_checksums_sha256",
                "archive_sha256",
                "extracted_universal_sha256",
                "thinned_upstream_sha256",
                "packaged_sha256",
            )
            patched_hashes = (
                "source_archive_sha256",
                "patch_sha256",
                "tool_snapshot_sha256",
                "prepared_binary_sha256",
                "packaged_sha256",
            )
            if driver is None and schema_version == 1:
                # Schema-1 macOS artifacts predate the pinned Cua Driver
                # provenance block. Keep those already-published artifacts
                # verifiable. Schema 2 makes the block mandatory.
                pass
            elif not isinstance(driver, dict):
                raise ValueError("Desktop Cua Driver provenance mismatch")
            elif driver.get("schema_version") == 1:
                if (
                    any(driver.get(field) != pinned[field] for field in legacy_fields)
                    or driver.get("target") != target
                    or driver.get("arch")
                    != TARGETS[target][1].replace("aarch64", "arm64")
                    or driver.get("thinned_signature") != "upstream_preserved"
                    or re.fullmatch(
                        r"[0-9a-f]{40,64}", str(driver.get("packaged_cdhash"))
                    )
                    is None
                    or any(
                        re.fullmatch(r"[0-9a-f]{64}", str(driver.get(field))) is None
                        for field in legacy_hashes
                    )
                ):
                    raise ValueError("Desktop Cua Driver provenance mismatch")
            elif driver.get("schema_version") == 2:  # driver provenance schema, not the record's
                fields = patched_fields + DRIVER_PATCH_CHAIN_FIELDS
                if any(driver.get(field) != pinned.get(field) for field in fields):
                    # Only a profile mismatch enters history. Producers and
                    # the checks below never gain a compatibility fallback.
                    pinned = _historical_driver_source(tag, source_sha)
                if (
                    any(driver.get(field) != pinned.get(field) for field in fields)
                    or driver.get("target") != target
                    or driver.get("arch")
                    != TARGETS[target][1].replace("aarch64", "arm64")
                    or driver.get("build_origin") != "repository_patch_built"
                    or re.fullmatch(
                        r"[0-9a-f]{40,64}", str(driver.get("packaged_cdhash"))
                    )
                    is None
                    or any(
                        re.fullmatch(r"[0-9a-f]{64}", str(driver.get(field))) is None
                        for field in patched_hashes
                    )
                ):
                    raise ValueError("Desktop Cua Driver provenance mismatch")
            else:
                raise ValueError("Desktop Cua Driver provenance mismatch")
        elif inner_signed or schema_version == WINDOWS_DRIVER_SOURCE_SCHEMA_VERSION:
            pinned = pinned_driver_source(target)
            fields = (
                (*PATCHED_DRIVER_FIELDS, "patch_order", "patch_chain")
                if inner_signed
                else PATCHED_DRIVER_FIELDS
            )
            if (isinstance(driver, dict) and driver.get("schema_version") == 2
                    and any(driver.get(field) != pinned[field] for field in fields)):
                pinned = _historical_driver_source(tag, source_sha, target)
            _validate_windows_driver_fields(target, driver, pinned, inner_signed=inner_signed)
            if inner_signed:
                validate_installed_hashes(source.pop("installed_sha256", None), driver["packaged_sha256"])
        elif driver is not None:
            raise ValueError("Legacy Windows desktop source unexpectedly carries Cua Driver provenance")
        if source != expected_source:
            raise ValueError("Desktop source provenance mismatch")
        expected_signature = (
            release_signature(target, tag)
            if schema_version >= DESKTOP_SOURCE_SCHEMA_VERSION
            else LEGACY_SIGNATURE[TARGETS[target][0]]
        )
        if (directory / names[3]).read_text(encoding="utf-8") != expected_signature:
            raise ValueError("Desktop release signature policy mismatch")
        path = directory / names[1]
        manifest = read_evidence(path) if wheel else json.loads(path.read_text(encoding="utf-8"))
        validate_manifest(manifest, target, tag)
        if wheel and manifest.get("avibe_wheel") != wheel:
            raise ValueError(f"Desktop Runtime for {target} does not match the published wheel on {tag}")
    return [directory / name for name in sorted(expected)]


_READBACK_MAX_WORKERS = 6
_READBACK_TIMEOUT_SECONDS = 60.0
_READBACK_RETRY_BACKOFFS = (2.0, 6.0)
_READBACK_CHUNK_SIZE = 1024 * 1024


class _AssetSizeLimitError(ValueError):
    """Raised when a streamed remote release asset exceeds its expected byte size."""


class _HttpsOnlyRedirectHandler(urllib.request.HTTPRedirectHandler):
    @staticmethod
    def _validate_https_url(url: str) -> None:
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme != "https" or not parsed.netloc:
            raise ValueError("Refusing non-HTTPS release asset redirect")

    def http_error_302(self, req, fp, code, msg, headers):
        # Validate the raw Location header before HTTPRedirectHandler runs
        # urljoin(), so relative (/...), protocol-relative (//...), non-HTTPS,
        # and legacy URI-only redirects are rejected fail-closed.
        if hasattr(headers, "get_all"):
            locations = headers.get_all("location") or []
        else:
            locations = [v for k, v in headers.items() if k.lower() == "location"]
        if len(locations) != 1 or not isinstance(locations[0], str):
            raise ValueError("Refusing non-HTTPS release asset redirect")
        raw_location = locations[0].strip()
        if not raw_location or any(ch.isspace() or ord(ch) < 0x20 for ch in raw_location):
            raise ValueError("Refusing non-HTTPS release asset redirect")
        self._validate_https_url(raw_location)
        return super().http_error_302(req, fp, code, msg, headers)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        self._validate_https_url(newurl)
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is not None:
            for header_map in (redirected.headers, redirected.unredirected_hdrs):
                for key in list(header_map):
                    if key.lower() == "authorization":
                        del header_map[key]
        return redirected


def _is_retryable_readback_error(exc: Exception) -> bool:
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code >= 500 or exc.code == 618
    reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
    return isinstance(
        reason,
        (ConnectionResetError, TimeoutError, http.client.RemoteDisconnected, http.client.IncompleteRead),
    ) or (isinstance(reason, OSError) and reason.errno in {errno.ECONNRESET, errno.ETIMEDOUT})


def _validated_asset_api_url(asset: dict, repo: str) -> str | None:
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
        return None
    owner, name = repo.split("/", 1)
    if owner in {".", ".."} or name in {".", ".."}:
        return None
    api_url = asset.get("apiUrl")
    if not isinstance(api_url, str):
        return None
    match = re.fullmatch(rf"https://api\.github\.com/repos/{re.escape(repo)}/releases/assets/([1-9][0-9]*)", api_url)
    if match is None:
        return None
    # Reconstruct the canonical API URL from the validated numeric asset ID so
    # GH_TOKEN is never sent to an unverified host or repository.
    return f"https://api.github.com/repos/{repo}/releases/assets/{match.group(1)}"


def _stream_remote_asset_digest(api_url: str, token: str, *, max_bytes: int) -> tuple[str, int]:
    opener = urllib.request.build_opener(_HttpsOnlyRedirectHandler())
    total_retries = len(_READBACK_RETRY_BACKOFFS)
    for attempt in range(total_retries + 1):
        request = urllib.request.Request(
            api_url,
            headers={"Accept": "application/octet-stream", "User-Agent": "avibe-desktop-release/1"},
        )
        request.add_unredirected_header("Authorization", f"Bearer {token}")
        try:
            with opener.open(request, timeout=_READBACK_TIMEOUT_SECONDS) as response:
                result = hashlib.sha256()
                total_bytes = 0
                while block := response.read(min(_READBACK_CHUNK_SIZE, max_bytes - total_bytes + 1)):
                    total_bytes += len(block)
                    if total_bytes > max_bytes:
                        raise _AssetSizeLimitError("Remote desktop asset exceeds expected size")
                    result.update(block)
                # http.client.HTTPResponse can return EOF cleanly when a CDN drops
                # a Content-Length stream early; surface it as a retryable IncompleteRead.
                remaining = getattr(response, "length", None)
                if isinstance(remaining, int) and not isinstance(remaining, bool) and remaining > 0:
                    raise http.client.IncompleteRead(b"", remaining)
                return result.hexdigest(), total_bytes
        except Exception as exc:
            if isinstance(exc, urllib.error.HTTPError):
                exc.close()
            if not _is_retryable_readback_error(exc) or attempt == total_retries:
                raise
            detail = f"HTTP {exc.code}" if isinstance(exc, urllib.error.HTTPError) else type(exc).__name__
            print(f"readback retry {attempt + 1}/{total_retries}: {detail}", file=sys.stderr, flush=True)
            time.sleep(_READBACK_RETRY_BACKOFFS[attempt])
    raise AssertionError("unreachable")


def _local_digests(paths: list[Path]) -> tuple[dict[Path, str], dict[Path, int]]:
    sizes = {path: path.stat().st_size for path in paths}
    if len(paths) <= 1:
        return {path: digest(path) for path in paths}, sizes
    with ThreadPoolExecutor(max_workers=min(4, len(paths))) as pool:
        digests = dict(zip(paths, pool.map(digest, paths), strict=True))
    return digests, sizes


def _verify_remote_assets(
    paths: list[Path],
    *,
    expected_digests: dict[Path, str],
    expected_sizes: dict[Path, int],
    remote_assets: list[dict],
    tag: str,
    repo: str,
    error_prefix: str,
    temp_prefix: str,
) -> None:
    if not paths:
        return
    expected_names = {path.name for path in paths}
    assets_by_name: dict[str, dict] = {}
    for asset in remote_assets:
        name = asset.get("name")
        if name not in expected_names:
            continue
        if name in assets_by_name:
            raise ValueError(f"Duplicate desktop release asset: {name}")
        assets_by_name[name] = asset
    for path in paths:
        asset = assets_by_name.get(path.name)
        if asset is not None and "state" in asset and asset["state"] != "uploaded":
            raise ValueError(f"Incomplete desktop release asset state: {path.name}")

    token = (os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or "").strip()
    direct_urls = (
        {path: _validated_asset_api_url(assets_by_name[path.name], repo) for path in paths}
        if token and all(path.name in assets_by_name for path in paths)
        else {}
    )
    if direct_urls and all(direct_urls.values()):
        # Schedule largest assets first so multi-hundred-MB installers overlap
        # while small metadata files drain alongside them.
        ordered = sorted(paths, key=lambda item: expected_sizes[item], reverse=True)
        verified_count = 0

        def verify_one(path: Path) -> Path:
            api_url = direct_urls[path]
            assert api_url is not None
            try:
                actual_digest, actual_size = _stream_remote_asset_digest(
                    api_url, token, max_bytes=expected_sizes[path],
                )
            except _AssetSizeLimitError as exc:
                raise ValueError(f"{error_prefix}: {path.name}") from exc
            if actual_size != expected_sizes[path] or actual_digest != expected_digests[path]:
                raise ValueError(f"{error_prefix}: {path.name}")
            return path

        with ThreadPoolExecutor(max_workers=min(_READBACK_MAX_WORKERS, len(ordered))) as pool:
            futures = {pool.submit(verify_one, path): path for path in ordered}
            try:
                for future in as_completed(futures):
                    future.result()
                    verified_count += 1
            except Exception:
                for future in futures:
                    future.cancel()
                raise
        if verified_count != len(paths):
            raise ValueError(f"Incomplete desktop asset readback: {verified_count}/{len(paths)}")
        return

    with tempfile.TemporaryDirectory(prefix=temp_prefix) as temporary:
        for path in paths:
            subprocess.run([
                "gh", "release", "download", tag, "--repo", repo,
                "--pattern", path.name, "--dir", temporary,
            ], check=True)
            downloaded = Path(temporary) / path.name
            if downloaded.stat().st_size != expected_sizes[path] or digest(downloaded) != expected_digests[path]:
                raise ValueError(f"{error_prefix}: {path.name}")


def stage(directory: Path, tag: str, source_sha: str, repo: str, *, updater_enabled: bool = False,
          macos_only: bool = False) -> None:
    """Attach verified desktop bytes to the existing release, without overwriting assets."""
    paths = verify(directory, tag, source_sha, updater_enabled=updater_enabled, macos_only=macos_only)
    # Pin exact local hashes once after verify() so upload + readback verify
    # against immutable pre-upload digests without running verify() twice.
    expected_digests, expected_sizes = _local_digests(paths)
    state = _github["get_release"](repo, tag)
    if state is None:
        raise ValueError("Release is missing before desktop finalization")
    remote = json.loads(subprocess.check_output(
        ["gh", "release", "view", tag, "--repo", repo, "--json", "assets"], text=True,
    ))
    existing = {asset["name"] for asset in remote["assets"]}
    present = [path for path in paths if path.name in existing]
    missing = [str(path) for path in paths if path.name not in existing]
    if present:
        _verify_remote_assets(
            present,
            expected_digests=expected_digests,
            expected_sizes=expected_sizes,
            remote_assets=remote["assets"],
            tag=tag,
            repo=repo,
            error_prefix="Immutable desktop release asset differs",
            temp_prefix="desktop-release-stage-",
        )
    if missing:
        subprocess.run(["gh", "release", "upload", tag, "--repo", repo, *missing], check=True)
    _check_remote_verified(
        paths,
        tag,
        source_sha,
        repo,
        complete=True,
        updater_enabled=updater_enabled,
        expected_digests=expected_digests,
        expected_sizes=expected_sizes,
    )


def _check_remote_verified(
    paths: list[Path],
    tag: str,
    source_sha: str,
    repo: str,
    *,
    complete: bool,
    updater_enabled: bool = False,
    expected_digests: dict[Path, str] | None = None,
    expected_sizes: dict[Path, int] | None = None,
) -> None:
    if updater_enabled:
        if repo != "avibe-bot/avibe":
            raise ValueError("Updater repository mismatch")
        actual_source = subprocess.check_output(
            ["gh", "api", f"repos/{repo}/commits/{tag}", "--jq", ".sha"], text=True,
        ).strip()
        if actual_source != source_sha:
            raise ValueError("Live release tag no longer matches updater source")
    state = _github["get_release"](repo, tag)
    if state is None:
        if complete:
            raise ValueError("Release is missing before finalization")
        return
    remote = json.loads(subprocess.check_output(
        ["gh", "release", "view", tag, "--repo", repo, "--json", "assets"], text=True,
    ))
    names = {asset["name"] for asset in remote["assets"]}
    expected = {path.name for path in paths}
    if (complete or not state.draft) and not expected <= names:
        raise ValueError("Missing desktop assets; published tags cannot be retrofitted, cut a new rc")
    if complete:
        if expected_digests is None or expected_sizes is None:
            expected_digests, expected_sizes = _local_digests(paths)
        # Read back uploaded bytes before the sole workflow finalizer publishes.
        _verify_remote_assets(
            paths,
            expected_digests=expected_digests,
            expected_sizes=expected_sizes,
            remote_assets=remote["assets"],
            tag=tag,
            repo=repo,
            error_prefix="Uploaded desktop asset differs",
            temp_prefix="desktop-release-verify-",
        )


def check_remote(directory: Path, tag: str, source_sha: str, repo: str, *, complete: bool,
                 updater_enabled: bool = False) -> None:
    paths = verify(directory, tag, source_sha, updater_enabled=updater_enabled)
    _check_remote_verified(
        paths,
        tag,
        source_sha,
        repo,
        complete=complete,
        updater_enabled=updater_enabled,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    resolver = sub.add_parser("resolve")
    resolver.add_argument("--tag", required=True)
    resolver.add_argument("--source-sha", help="Require this exact backstop-certified tag source")
    resolver.add_argument("--output", type=Path, required=True)
    policy = sub.add_parser("windows-signing-policy", help="Print the inner-signing requirement for a release tag")
    policy.add_argument("--tag", required=True)
    wheel = sub.add_parser("wheel-sha256", help="Pin the Stage 1 digest, or print an empty line for historical tags")
    wheel.add_argument("--tag", required=True)
    build_version = sub.add_parser("verify-macos-build-version")
    build_version.add_argument(
        "--binary",
        action="append",
        required=True,
        metavar="PATH=MAX_DEPLOYMENT_TARGET",
    )
    build_version.add_argument("--minimum-sdk", default="26.0")
    prep = sub.add_parser("prepare")
    prep.add_argument("--version", required=True)
    prep.add_argument("--tag", default="")
    prep.add_argument("--source-sha", default="")
    prep.add_argument("--config", type=Path, required=True)
    prep.add_argument("--env-file", type=Path, required=True)
    prep.add_argument("--target", choices=TARGETS)
    producer = sub.add_parser("record")
    producer.add_argument("--version", required=True)
    producer.add_argument("--target", choices=TARGETS, required=True)
    producer.add_argument("--tag", default="")
    producer.add_argument("--source-sha", required=True)
    producer.add_argument("--installer", type=Path, required=True)
    producer.add_argument("--runtime", type=Path, required=True)
    producer.add_argument("--output", type=Path, required=True)
    producer.add_argument("--signing", required=True, help="signing profile for the produced layers")
    producer.add_argument("--intermediate", action="store_true", help="record a non-publishable unsigned staging artifact")
    producer.add_argument("--prepared-driver", type=Path)
    producer.add_argument("--driver", type=Path)
    producer.add_argument("--driver-provenance-path", type=Path)
    producer.add_argument("--driver-cdhash")
    producer.add_argument("--inner-receipt", type=Path, help="Installed shell/driver extraction receipt (schema 5 only)")
    verifier = sub.add_parser("verify-driver-prepared")
    verifier.add_argument("--target", choices=TARGETS, required=True)
    verifier.add_argument("--driver", type=Path, required=True)
    verifier.add_argument("--provenance-path", type=Path, required=True)
    verifier.add_argument("--windows-evidence", type=Path)
    verifier.add_argument("--summary", type=Path)
    for command in ("verify", "check-remote", "stage"):
        consumer = sub.add_parser(command)
        consumer.add_argument("--directory", type=Path, required=True)
        consumer.add_argument("--updater-enabled", action="store_true")
        consumer.add_argument("--tag", required=True)
        consumer.add_argument("--source-sha", required=True)
        if command in {"check-remote", "stage"}:
            consumer.add_argument("--repo", required=True)
        if command == "stage":
            consumer.add_argument("--macos-only", action="store_true")
        if command == "check-remote":
            consumer.add_argument("--complete", action="store_true")
    args = vars(parser.parse_args())
    command = args.pop("command")
    if command == "windows-signing-policy":
        # The dispatch-owned checkout need not contain the tag or its resolver.
        tag = args["tag"]
        desktop_version_from_tag(tag)  # Noncanonical input is an error, never the outer-only policy.
        print("true" if requires_inner_signing(tag) else "false")
    elif command == "wheel-sha256":
        published = published_wheel(args["tag"])
        print(published["sha256"] if published else "")
    elif command == "resolve":
        # $GITHUB_OUTPUT is shared by the whole step: append, never replace
        # outputs the step already wrote (enabled/updater_enabled).
        resolved = resolve(args["tag"], args["source_sha"])
        with args["output"].open("a", encoding="utf-8") as stream:
            stream.write("".join(f"{key}={value}\n" for key, value in resolved.items()))
    elif command == "verify-macos-build-version":
        verify_macos_build_versions(
            [parse_macos_binary_spec(spec) for spec in args["binary"]],
            minimum_sdk=args["minimum_sdk"],
        )
    elif command == "prepare":
        prepare(**args)
    elif command == "record":
        record(**args)
    elif command == "verify-driver-prepared":
        verify_driver_prepared(**args)
    elif command == "verify":
        verify(**args)
    elif command == "stage":
        stage(**args)
    else:
        check_remote(**args)


if __name__ == "__main__":
    main()
