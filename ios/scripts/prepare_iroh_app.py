#!/usr/bin/env python3
"""Stage and verify the published iOS iroh binding for the App build.

The script is deliberately consumer-only: it accepts only a published
packaging/iroh-apple/release.json pin, downloads the exact named assets, and
never builds, republishes, or overrides a candidate. The staged directory is
build input, not a checked-in source tree.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import io
import json
from pathlib import Path, PurePosixPath
import re
from runpy import run_path
import shutil
import stat
import subprocess
import sys
import threading
import urllib.error
import zipfile

ROOT = Path(__file__).resolve().parents[2]
PIN_PATH = ROOT / "packaging/iroh-apple/release.json"
CHECKER = ROOT / "packaging/iroh-apple/check-private-apple-datapath.sh"
BINARY_NAME = "IrohLib.xcframework.zip"
SUPPORT_NAME = "IrohLib-support.zip"
BINDING_NAME = "IrohLib.swift"
MANIFEST_NAME = "manifest.json"
FRAMEWORK_DIR_NAME = "Iroh.xcframework"
VERIFIED_NAME = "verified.json"
GRAPH_NAMES = (
    "feature-graph-aarch64-apple-ios.txt",
    "feature-graph-aarch64-apple-ios-sim.txt",
    "feature-graph-x86_64-apple-ios.txt",
)
ASSET_NAMES = (BINARY_NAME, SUPPORT_NAME, BINDING_NAME, MANIFEST_NAME, *GRAPH_NAMES)
STAGED_TOP_LEVEL_FILES = frozenset((*ASSET_NAMES, VERIFIED_NAME))
STAGED_TOP_LEVEL_ENTRIES = STAGED_TOP_LEVEL_FILES | {FRAMEWORK_DIR_NAME}
DOWNLOAD_WORKERS = 4
_FETCH_URL_BYTES_LOCK = threading.Lock()
_FETCH_URL_BYTES_CACHE: dict[str, object] = {}
MAX_BINARY_BYTES = 128 * 1024 * 1024
MAX_MEMBER_BYTES = 128 * 1024 * 1024
MAX_TOTAL_BYTES = 256 * 1024 * 1024
RELEASE_URL = re.compile(
    r"https://github\.com/avibe-bot/avibe/releases/download/[^/]+/[A-Za-z0-9._-]+"
)
FORBIDDEN_FEATURES = (
    'iroh feature "fast-apple-datapath"',
    'noq feature "fast-apple-datapath"',
    'noq-udp feature "fast-apple-datapath"',
    'iroh feature "portmapper"',
)
LOCAL_DISCOVERY = re.compile(
    r"(^|[^A-Za-z0-9])(address[-_ ]?lookup|dns[-_ ]?sd|dnssd|local[-_ ]?net(work)?|mdns|m[-_ ]?dns|multicast|service[-_ ]?discovery|zeroconf)([^A-Za-z0-9]|$)",
    re.IGNORECASE,
)


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def load_pin(path: Path = PIN_PATH) -> dict:
    pin = load_json(path)
    require(isinstance(pin, dict), "release pin is invalid")
    require(pin.get("schema_version") == 1, "unknown release pin schema")
    require(pin.get("release_state") == "published", "the iroh release pin is not published")
    require(isinstance(pin.get("release_tag"), str) and pin["release_tag"], "published pin has no release tag")
    require(re.fullmatch(r"[0-9a-f]{64}", pin.get("sha256", "")) is not None, "published pin has no binary checksum")
    require(pin.get("deployment_target") == "17.0", "iroh App deployment target is not iOS 17.0")
    return pin


def asset(pin: dict, name: str) -> dict:
    item = pin.get("assets", {}).get(name)
    require(isinstance(item, dict), f"published pin does not name {name}")
    url = item.get("url", "")
    require(RELEASE_URL.fullmatch(url) is not None, f"{name} URL is not a release URL")
    require(f"/{pin['release_tag']}/{name}" in url, f"{name} URL is not from the pinned release")
    require(re.fullmatch(r"[0-9a-f]{64}", item.get("sha256", "")) is not None, f"{name} has no checksum")
    require(isinstance(item.get("size"), int) and item["size"] > 0, f"{name} has no positive size")
    return item


def _validated_assets(pin: dict) -> list[tuple[str, dict, int]]:
    specs = [
        (name, asset(pin, name), MAX_BINARY_BYTES if name == BINARY_NAME else MAX_TOTAL_BYTES)
        for name in ASSET_NAMES
    ]
    require(specs[0][1]["sha256"] == pin["sha256"], "published pin binary checksum is inconsistent")
    return specs


def _load_fetch_url_bytes():
    script_path = str(ROOT / "scripts/release_asset_download.py")
    with _FETCH_URL_BYTES_LOCK:
        loader = _FETCH_URL_BYTES_CACHE.get(script_path)
        if loader is None:
            loader = run_path(script_path)["fetch_url_bytes"]
            _FETCH_URL_BYTES_CACHE[script_path] = loader
        return loader


def download(item: dict, *, limit: int) -> bytes:
    require(item["size"] <= limit, "pinned asset exceeds the consumer size bound")
    fetch_url_bytes = _load_fetch_url_bytes()
    data = fetch_url_bytes(item["url"], timeout=90, read_limit=limit + 1)
    require(len(data) == item["size"], "downloaded asset size differs from the pin")
    require(sha256(data) == item["sha256"], "downloaded asset checksum differs from the pin")
    return data


def archive_members(data: bytes, *, label: str) -> dict[str, bytes]:
    members: dict[str, bytes] = {}
    total = 0
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        infos = []
        for info in archive.infolist():
            if info.is_dir():
                continue
            name = info.filename
            path = PurePosixPath(name)
            require(
                not path.is_absolute()
                and "\\" not in name
                and ".." not in path.parts
                and all(part not in {"", "."} for part in path.parts),
                f"unsafe {label} member: {name!r}",
            )
            require(not stat.S_ISLNK(info.external_attr >> 16), f"symlink in {label}: {name}")
            require(name not in members, f"duplicate {label} member: {name}")
            require(info.file_size <= MAX_MEMBER_BYTES, f"oversized {label} member: {name}")
            total += info.file_size
            require(total <= MAX_TOTAL_BYTES, f"{label} expands beyond the consumer bound")
            members[name] = b""
            infos.append(info)
        for info in infos:
            with archive.open(info) as source:
                content = source.read(info.file_size + 1)
            require(len(content) == info.file_size, f"{label} member size changed while reading: {info.filename}")
            members[info.filename] = content
    return members


def validate_binary(data: bytes) -> dict[str, bytes]:
    members = archive_members(data, label="xcframework")
    required = {
        "Iroh.xcframework/Info.plist",
        "Iroh.xcframework/ios-arm64/libiroh_ffi.a",
        "Iroh.xcframework/ios-arm64/Headers/Export.h",
        "Iroh.xcframework/ios-arm64/Headers/iroh_ffiFFI.h",
        "Iroh.xcframework/ios-arm64/Headers/module.modulemap",
        "Iroh.xcframework/ios-arm64_x86_64-simulator/libiroh_ffi-ios-simulator.a",
        "Iroh.xcframework/ios-arm64_x86_64-simulator/Headers/Export.h",
        "Iroh.xcframework/ios-arm64_x86_64-simulator/Headers/iroh_ffiFFI.h",
        "Iroh.xcframework/ios-arm64_x86_64-simulator/Headers/module.modulemap",
    }
    require(required <= members.keys(), "published xcframework has an incomplete iOS layout")
    require(all(name.startswith("Iroh.xcframework/") for name in members), "xcframework contains an unexpected top-level member")
    require(not any("macos" in name.lower() for name in members), "published xcframework contains a macOS slice")
    return members


def verify_extracted_framework(staging: Path, expected: dict[str, bytes]) -> None:
    root = staging / FRAMEWORK_DIR_NAME
    require(root.is_dir() and not root.is_symlink(), "staged xcframework directory is missing")
    expected_files = {
        name.removeprefix(f"{FRAMEWORK_DIR_NAME}/"): content
        for name, content in expected.items()
    }
    expected_dirs = {
        parent.as_posix()
        for name in expected_files
        for parent in PurePosixPath(name).parents
        if parent.as_posix() != "."
    }
    seen_files: set[str] = set()
    for path in root.rglob("*"):
        require(not path.is_symlink(), f"symlink in staged xcframework: {path}")
        relative = path.relative_to(root).as_posix()
        if path.is_dir():
            require(relative in expected_dirs, f"unexpected staged xcframework directory: {relative}")
            continue
        require(path.is_file(), f"unexpected staged xcframework entry: {relative}")
        require(relative in expected_files, f"unexpected staged xcframework file: {relative}")
        expected_content = expected_files[relative]
        require(path.stat().st_size == len(expected_content), f"staged xcframework file size differs: {relative}")
        require(path.read_bytes() == expected_content, f"staged xcframework file differs from the published archive: {relative}")
        seen_files.add(relative)
    require(seen_files == set(expected_files), "staged xcframework files differ from the published archive")


def validate_graphs(pin: dict, downloaded: dict[str, bytes]) -> None:
    manifest = json.loads(downloaded[MANIFEST_NAME])
    require(isinstance(manifest, dict), "artifact manifest is invalid")
    require(manifest.get("iroh_ffi_commit") == pin.get("upstream_commit"), "artifact commit differs from the published pin")
    require(manifest.get("iroh_core_version") == pin.get("iroh_core_version"), "artifact iroh version differs from the published pin")
    require(manifest.get("ios_deployment_target") == pin.get("deployment_target"), "artifact deployment target differs from the published pin")
    require(manifest.get("features") == ["metrics", "tls-ring"], "artifact feature policy differs from the approved policy")
    require("fast-apple-datapath" in manifest.get("excluded_iroh_features", []), "artifact does not record the private datapath exclusion")
    for name in GRAPH_NAMES:
        text = downloaded[name].decode("utf-8")
        for forbidden in FORBIDDEN_FEATURES:
            require(forbidden not in text, f"forbidden feature reached {name}: {forbidden}")
        require(not LOCAL_DISCOVERY.search(text), f"local discovery reached {name}")
        require('iroh feature "metrics"' in text, f"iroh metrics is missing from {name}")
        require('iroh feature "tls-ring"' in text, f"iroh tls-ring is missing from {name}")


def _check_staging_layout(staging: Path) -> None:
    require(staging.is_dir() and not staging.is_symlink(), "iroh staging directory is missing")
    actual_entries: set[str] = set()
    for entry in staging.iterdir():
        require(not entry.is_symlink(), f"symlink in iroh staging: {entry.name}")
        require(entry.name in STAGED_TOP_LEVEL_ENTRIES, f"unexpected file in iroh staging: {entry.name}")
        actual_entries.add(entry.name)
    require(actual_entries == STAGED_TOP_LEVEL_ENTRIES, "iroh staging is incomplete")
    for name in STAGED_TOP_LEVEL_FILES:
        path = staging / name
        require(path.is_file() and not path.is_symlink(), f"iroh staging is missing {name}")
    framework = staging / FRAMEWORK_DIR_NAME
    require(framework.is_dir() and not framework.is_symlink(), "staged xcframework directory is missing")


def _read_pinned_file(path: Path, item: dict, message: str) -> tuple[bytes, str]:
    require(path.stat().st_size == item["size"], message)
    data = path.read_bytes()
    digest = sha256(data)
    require(len(data) == item["size"] and digest == item["sha256"], message)
    return data, digest


def _verify_provenance_file(
    staging: Path,
    pin: dict,
    *,
    binding_sha: str,
    support_sha: str,
    manifest_sha: str,
    graph_hashes: dict[str, str],
) -> None:
    verified_path = staging / VERIFIED_NAME
    require(verified_path.is_file() and not verified_path.is_symlink(), "iroh staging provenance is missing")
    require(verified_path.stat().st_size <= 1024 * 1024, "iroh staging provenance is oversized")
    verified = load_json(verified_path)
    require(isinstance(verified, dict), "iroh staging provenance is invalid")
    require(verified.get("schema_version") == 1, "iroh staging provenance schema is stale")
    require(verified.get("release_tag") == pin["release_tag"], "iroh staging was made from another release")
    require(verified.get("binary_sha256") == pin["sha256"], "iroh staging provenance is stale")
    require(verified.get("binding_sha256") == binding_sha, "iroh staging wrapper provenance is stale")
    require(verified.get("support_sha256") == support_sha, "iroh staging support provenance is stale")
    require(verified.get("manifest_sha256") == manifest_sha, "iroh staging manifest provenance is stale")
    require(verified.get("graph_sha256") == graph_hashes, "iroh staging feature-graph provenance is stale")


def _remove_staging(staging: Path) -> None:
    if staging.is_symlink():
        staging.unlink()
    elif staging.is_dir():
        shutil.rmtree(staging)
    elif staging.exists():
        staging.unlink()


def _verify_staged_readback(
    staging: Path,
    pin: dict,
    asset_items: dict[str, dict],
    downloaded: dict[str, bytes],
    binary_members: dict[str, bytes],
) -> None:
    _check_staging_layout(staging)
    digests: dict[str, str] = {}
    for name in ASSET_NAMES:
        disk_data, digest = _read_pinned_file(
            staging / name,
            asset_items[name],
            f"staged {name} does not match the published pin",
        )
        require(disk_data == downloaded[name], f"staged {name} does not match the published pin")
        digests[name] = digest
    verify_extracted_framework(staging, binary_members)
    _verify_provenance_file(
        staging,
        pin,
        binding_sha=digests[BINDING_NAME],
        support_sha=digests[SUPPORT_NAME],
        manifest_sha=digests[MANIFEST_NAME],
        graph_hashes={name: digests[name] for name in GRAPH_NAMES},
    )


def verify_local(staging: Path, pin: dict | None = None) -> dict:
    pin = pin or load_pin()
    require(pin.get("release_state") == "published", "the iroh release pin is not published")
    asset_items = {name: item for name, item, _ in _validated_assets(pin)}
    _check_staging_layout(staging)

    binary_data, _ = _read_pinned_file(
        staging / BINARY_NAME,
        asset_items[BINARY_NAME],
        "staged binary does not match the published pin",
    )
    binary_members = validate_binary(binary_data)
    verify_extracted_framework(staging, binary_members)

    binding_data, binding_sha = _read_pinned_file(
        staging / BINDING_NAME,
        asset_items[BINDING_NAME],
        "staged binding does not match the published pin",
    )

    support_data, support_sha = _read_pinned_file(
        staging / SUPPORT_NAME,
        asset_items[SUPPORT_NAME],
        "staged support archive does not match the published pin",
    )
    support_members = archive_members(support_data, label="support archive")
    require(support_members.get(BINDING_NAME) == binding_data, "staged wrapper differs from the support archive")

    manifest_data, manifest_sha = _read_pinned_file(
        staging / MANIFEST_NAME,
        asset_items[MANIFEST_NAME],
        "staged manifest does not match the published pin",
    )
    downloaded = {MANIFEST_NAME: manifest_data}
    graph_hashes = {}
    for name in GRAPH_NAMES:
        content, content_sha = _read_pinned_file(
            staging / name,
            asset_items[name],
            f"staged {name} differs from the published pin",
        )
        downloaded[name] = content
        graph_hashes[name] = content_sha
    validate_graphs(pin, downloaded)

    _verify_provenance_file(
        staging,
        pin,
        binding_sha=binding_sha,
        support_sha=support_sha,
        manifest_sha=manifest_sha,
        graph_hashes=graph_hashes,
    )
    return {
        "release_tag": pin["release_tag"],
        "binary_sha256": pin["sha256"],
        "binding_sha256": binding_sha,
        "support_sha256": support_sha,
    }


def stage(staging: Path, pin_path: Path = PIN_PATH) -> None:
    pin = load_pin(pin_path)
    asset_specs = _validated_assets(pin)
    if staging.is_dir() and not staging.is_symlink():
        try:
            verify_local(staging, pin)
        except (OSError, ValueError, KeyError, json.JSONDecodeError, zipfile.BadZipFile) as error:
            print(f"cached iroh staging rejected ({error}); re-staging {pin['release_tag']}", file=sys.stderr)
        else:
            print(f"reused verified published iroh Apple artifact {pin['release_tag']} in {staging}")
            return

    downloaded: dict[str, bytes] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(DOWNLOAD_WORKERS, len(asset_specs))) as executor:
        futures = {
            name: executor.submit(download, item, limit=limit)
            for name, item, limit in asset_specs
        }
        for name, _, _ in asset_specs:
            downloaded[name] = futures[name].result()

    binary_members = validate_binary(downloaded[BINARY_NAME])
    support_members = archive_members(downloaded[SUPPORT_NAME], label="support archive")
    require(support_members.get(BINDING_NAME) == downloaded[BINDING_NAME], "published wrapper differs from the support archive")
    validate_graphs(pin, {MANIFEST_NAME: downloaded[MANIFEST_NAME], **{name: downloaded[name] for name in GRAPH_NAMES}})

    _remove_staging(staging)
    staging.mkdir(parents=True)
    for name in ASSET_NAMES:
        (staging / name).write_bytes(downloaded[name])
    for name, content in binary_members.items():
        path = staging / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)

    asset_items = {name: item for name, item, _ in asset_specs}
    (staging / VERIFIED_NAME).write_text(json.dumps({
        "schema_version": 1,
        "release_tag": pin["release_tag"],
        "binary_sha256": pin["sha256"],
        "binding_sha256": sha256(downloaded[BINDING_NAME]),
        "support_sha256": sha256(downloaded[SUPPORT_NAME]),
        "manifest_sha256": sha256(downloaded[MANIFEST_NAME]),
        "graph_sha256": {name: sha256(downloaded[name]) for name in GRAPH_NAMES},
    }, indent=2, sort_keys=True) + "\n")
    _verify_staged_readback(staging, pin, asset_items, downloaded, binary_members)
    print(f"staged published iroh Apple artifact {pin['release_tag']} in {staging}")


def verify_product(staging: Path, product: Path) -> None:
    verify_local(staging)
    require(product.is_file(), f"linked App product does not exist: {product}")
    subprocess.run(["bash", str(CHECKER), str(product)], check=True)


def main() -> None:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command", required=True)
    for command in ("stage", "verify"):
        sub = subparsers.add_parser(command)
        sub.add_argument("--staging", type=Path, required=True)
    product = subparsers.add_parser("verify-product")
    product.add_argument("--staging", type=Path, required=True)
    product.add_argument("--product", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "stage":
        stage(args.staging)
    elif args.command == "verify":
        print(json.dumps(verify_local(args.staging), sort_keys=True))
    else:
        verify_product(args.staging, args.product)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, json.JSONDecodeError, urllib.error.URLError, zipfile.BadZipFile) as error:
        raise SystemExit(f"iroh App artifact rejected: {error}") from error
