#!/usr/bin/env python3
"""Master-side admission for unsigned acceptance packages. Never run artifact code.

Run admit-app with a fresh work directory outside the checkout; only after it
succeeds import the identity and run resign-runtime on that same private tree.
Master's sign-app installs its own provisioning profile after these commands.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import plistlib
import re
import shutil
import stat
import struct
import sys
import tarfile
import zipfile
from pathlib import Path

# With python -I imports come only from the trusted checkout and stdlib.
SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))
import macos_signing as signing
from acceptance_archives import AdmissionError, MAX_BYTES, MAX_ENTRIES, MAX_ZIP, read_app_tar, read_runtime_zip
from runtime_zip import create_runtime_zip

TARGET = "aarch64-apple-darwin"
NUM = r"(?:0|[1-9][0-9]*)"
VERSION = re.compile(rf"{NUM}\.{NUM}\.{NUM}-acceptance\.{NUM}")
# Exactly the other names of python/bin/python3 in the locked standalone 3.12
# distribution. The release writer materializes each as a separate regular file.
PYTHON_ALIASES = ("python/bin/python", "python/bin/python3.12")
MAIN = "Contents/MacOS/avibe-desktop"
HELPER = "Contents/Helpers/cua-driver"
RUNTIME = "Contents/Resources/runtime"
BASE_INFO = {
    "CFBundleDevelopmentRegion": "English", "CFBundleDisplayName": "Avibe", "CFBundleName": "Avibe",
    "CFBundleInfoDictionaryVersion": "6.0", "CFBundleIdentifier": signing.APP_IDENTIFIER,
    "CFBundleExecutable": "avibe-desktop", "CFBundlePackageType": "APPL", "CFBundleIconFile": "icon.icns",
    "CFBundleURLTypes": [{"CFBundleURLSchemes": ["avibe"], "CFBundleURLName": "bot.avibe.desktop avibe",
                          "CFBundleTypeRole": "Editor"}],
    "CSResourcesFileMapped": True, "LSApplicationCategoryType": "public.app-category.productivity",
    "LSMinimumSystemVersion": "10.13", "LSRequiresCarbon": True, "NSHighResolutionCapable": True,
}
RESOURCES = {"icon.icns", "runtime/.keep", "runtime/runtime.zip", "runtime/runtime-manifest.json",
             *(f"computer-use/{f}" for f in ("sources.json", "policy.yaml", "tools-v0.31.0.json", "LICENSE.md", "driver-provenance.json")),
             *(f"{lang}.lproj/{f}.strings" for lang in ("en", "zh-Hans") for f in ("InfoPlist", "ServicesMenu"))}
PROFILE_DIRS = {
    f"Contents/Resources/computer-use/{profile}"
    for profile in ("legacy", "menu", "desktop-control", "file-picker")
}
PROFILE_FILES = {f"{directory}/{name}" for directory in PROFILE_DIRS for name in ("policy.yaml", "tools-v0.31.0.json")}
APP_FILES = {MAIN, HELPER, "Contents/Info.plist", signing.EMBEDDED_PROFILE, "Contents/_CodeSignature/CodeResources",
             *PROFILE_FILES, *(f"Contents/Resources/{r}" for r in RESOURCES)}
APP_DIRS = {p.as_posix() for f in APP_FILES for p in Path(f).parents}
LAYOUT = json.loads((SCRIPTS / "acceptance-runtime-layout.json").read_text())


def regular(path: Path, label: str) -> None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        raise AdmissionError(f"missing {label}: {path.name}") from None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise AdmissionError(f"{label} must be a single-link regular file: {path.name}")


def digest(path: Path) -> str:
    with path.open("rb") as data:
        return hashlib.file_digest(data, "sha256").hexdigest()


def bounded(path: Path, maximum: int) -> bytes:
    regular(path, "metadata")
    if path.stat().st_size > maximum:
        raise AdmissionError("metadata size limit")
    return path.read_bytes()


def work_path(work: Path) -> Path:
    work = work.resolve()
    if work.is_relative_to(SCRIPTS.parents[1]) or SCRIPTS.is_relative_to(work):
        raise AdmissionError("work directory must be separate from master checkout")
    return work


def require_arm_program(path: Path) -> None:
    regular(path, "arm64 executable")
    with path.open("rb") as src:
        head = src.read(32)
    if (len(head) != 32 or head[:4] != b"\xcf\xfa\xed\xfe" or struct.unpack_from("<I", head, 4)[0] != 0x0100000c
            or struct.unpack_from("<I", head, 12)[0] != signing.MH_EXECUTE or not path.stat().st_mode & 0o111):
        raise AdmissionError(f"expected thin arm64 executable: {path.name}")


def is_archive(header: bytes) -> bool:
    return header.startswith((b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08", b"\x1f\x8b", b"BZh", b"\xfd7zXZ\0",
                              b"7z\xbc\xaf", b"Rar!", b"!<arch>\n", b"xar!")) or header[257:262] == b"ustar"


def macho_kind(path: Path, header: bytes) -> int | None:
    # The release scanner ignores Java class magic and unsupported FAT forms.
    # There are no Java classes in the pinned layout; do not silently treat a
    # Mach-O-looking but unclassifiable input as a resource in this job.
    magics = (b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe", b"\xfe\xed\xfa\xcf", b"\xfe\xed\xfa\xce",
              b"\xca\xfe\xba\xbe", b"\xca\xfe\xba\xbf", b"\xbe\xba\xfe\xca", b"\xbf\xba\xfe\xca")
    if header[:4] not in magics:
        return None
    kind = signing.macho_filetype(path)
    if kind is None:
        raise AdmissionError(f"unsupported Mach-O header: {path.name}")
    return kind


def inspect_app(app: Path, version: str) -> None:
    plist = app / "Contents/Info.plist"
    try:
        info = plistlib.loads(bounded(plist, 32 << 10))
    except plistlib.InvalidFileException as exc:
        raise AdmissionError("invalid Info.plist") from exc
    local = plistlib.loads((SCRIPTS.parent / "src-tauri/Info.plist").read_bytes())
    expected = dict(BASE_INFO, **local, CFBundleShortVersionString=version, CFBundleVersion=version)
    if not isinstance(info, dict) or info.keys() != expected.keys():
        raise AdmissionError("unexpected Info.plist key set")
    for key, value in expected.items():
        if info.get(key) != value:
            raise AdmissionError(f"unexpected Info.plist {key}")
    # Eliminate differing duplicate-key / binary-plist interpretations downstream.
    plist.write_bytes(plistlib.dumps(expected))
    require_arm_program(app / MAIN)
    require_arm_program(app / HELPER)
    seen = set()
    for path in app.rglob("*"):
        name = path.relative_to(app).as_posix()
        seen.add(name)
        if path.is_dir():
            if name not in APP_DIRS:
                raise AdmissionError(f"unexpected app directory: {name}")
            continue
        with path.open("rb") as data:
            header = data.read(512)
        if name not in (MAIN, HELPER) and macho_kind(path, header) is not None:
            raise AdmissionError(f"unexpected app Mach-O: {name}")
        if name not in APP_FILES:
            raise AdmissionError(f"unexpected app file: {name}")
        if name != f"{RUNTIME}/runtime.zip" and is_archive(header):
            raise AdmissionError(f"unexpected nested archive: {name}")
    missing = APP_FILES - seen - {signing.EMBEDDED_PROFILE, "Contents/_CodeSignature/CodeResources", f"{RUNTIME}/.keep"}
    # Older bundles have neither profile directory. Require both complete pairs otherwise.
    if seen.isdisjoint(PROFILE_DIRS):
        missing -= PROFILE_FILES
    elif not any(
        path.startswith("Contents/Resources/computer-use/desktop-control/")
        for path in seen
    ):
        # Acceptance bundles produced before the full-desktop profile shipped
        # contain the legacy and menu pairs only.
        missing -= {
            f"Contents/Resources/computer-use/desktop-control/{name}"
            for name in ("policy.yaml", "tools-v0.31.0.json")
        }
    if not any(path.startswith("Contents/Resources/computer-use/file-picker/") for path in seen):
        # Older acceptance bundles predate the managed file picker pair.
        missing -= {
            f"Contents/Resources/computer-use/file-picker/{name}"
            for name in ("policy.yaml", "tools-v0.31.0.json")
        }
    if missing:
        raise AdmissionError(f"missing app file: {min(missing)}")
    # Discard the old seal and any supplied profile; sign-app will recreate both.
    (app / signing.EMBEDDED_PROFILE).unlink(missing_ok=True)
    if (app / "Contents/_CodeSignature").exists():
        shutil.rmtree(app / "Contents/_CodeSignature")


def runtime_manifest(app: Path) -> tuple[dict, dict]:
    sources = json.loads((SCRIPTS.parent / "runtime-sources.json").read_bytes())
    target = sources["targets"][TARGET]
    manifest = json.loads(bounded(app / RUNTIME / "runtime-manifest.json", 32 << 10))
    pinned = {key: target[key] for key in ("arch", "os", "python_entrypoint", "node_entrypoint", "npm_entrypoint")}
    pinned.update(schema_version=2, archive="runtime.zip", python_distribution=target["python"],
                  node_distribution=target["node"], npm_version=sources["npm_version"])
    if not isinstance(manifest, dict):
        raise AdmissionError("invalid runtime manifest")
    derived = {"archive_sha256", "archive_size", "unpacked_size", "entry_count", "tree_sha256"}
    if manifest.keys() != pinned.keys() | {"runtime_version", "avibe_wheel"} | derived:
        raise AdmissionError("unexpected runtime manifest key set")
    for key, value in pinned.items():
        if manifest.get(key) != value:
            raise AdmissionError(f"unexpected runtime manifest {key}")
    wheel = manifest.get("avibe_wheel")
    if (not isinstance(manifest.get("runtime_version"), str)
            or not re.fullmatch(r"[0-9][A-Za-z0-9._+-]{0,127}", manifest["runtime_version"])
            or not isinstance(wheel, dict) or not isinstance(wheel.get("name"), str)
            or not re.fullmatch(r"avibe_os-[a-zA-Z0-9._+-]{1,115}\.whl", wheel["name"])
            or not re.fullmatch(r"[a-f0-9]{64}", str(wheel.get("sha256")))):
        raise AdmissionError("invalid runtime version or wheel metadata")
    return manifest, target


def inspect_payload(payload: Path, target: dict) -> None:
    python = payload / target["python_entrypoint"]
    require_arm_program(python)
    require_arm_program(payload / target["node_entrypoint"])
    regular(payload / target["npm_entrypoint"], "npm entrypoint")
    original = digest(python)
    for alias in PYTHON_ALIASES:
        path = payload / alias
        regular(path, "Python alias")
        if not path.stat().st_mode & 0o111 or digest(path) != original:
            raise AdmissionError(f"Python alias differs from canonical interpreter: {alias}")
    found = {}
    archives = {}
    for path in payload.rglob("*"):
        rel = path.relative_to(payload).as_posix()
        if rel.split("/", 1)[0] not in {"bin", "licenses", "python", "runtime-packages.json", "tools"}:
            raise AdmissionError(f"unexpected runtime root: {rel}")
        if path.is_dir():
            continue
        with path.open("rb") as stream:
            header = stream.read(512)
        if is_archive(header) or path.suffix.lower() in {".tar", ".zip", ".jar", ".a", ".whl", ".gz", ".tgz", ".dmg", ".pkg", ".xz", ".bz2", ".rar", ".7z"}:
            if rel not in LAYOUT["nested_sha256"]:
                raise AdmissionError(f"unexpected nested archive: {rel}")
            archives[rel] = digest(path)
        if (kind := macho_kind(path, header)) is not None:
            if LAYOUT["macho_types"].get(rel) != kind:
                raise AdmissionError(f"unreviewed runtime Mach-O: {rel}")
            found[rel] = kind
    if found != LAYOUT["macho_types"] or archives != LAYOUT["nested_sha256"]:
        raise AdmissionError("runtime Mach-O inventory or nested archive pin mismatch")


def admit_app(archive: Path, work: Path, version: str) -> None:
    if len(version) > 80 or not VERSION.fullmatch(version):
        raise AdmissionError("expected X.Y.Z-acceptance.N version")
    work = work_path(work)
    work.mkdir(mode=0o700)
    try:
        read_app_tar(archive, work / "bundle")
        app = work / "bundle/Avibe.app"
        inspect_app(app, version)
        _, target = runtime_manifest(app)
        read_runtime_zip(app / RUNTIME / "runtime.zip", work / "payload")
        inspect_payload(work / "payload", target)
    except BaseException:
        shutil.rmtree(work)
        raise


def resign_runtime(work: Path) -> None:
    # Only a private staging tree from successful admission; no other writer or
    # build job shares this runner. Do not accept arbitrary app/manifest paths.
    work = work_path(work)
    app = work / "bundle/Avibe.app"
    payload = work / "payload"
    manifest, target = runtime_manifest(app)
    inspect_payload(payload, target)
    identity = os.environ.get("AVIBE_CODESIGN_IDENTITY")
    if not identity:
        raise AdmissionError("import the signing identity before resign-runtime")
    python = payload / target["python_entrypoint"]
    for alias in PYTHON_ALIASES:
        (payload / alias).unlink()
    signing.sign_runtime(payload, arch=target["arch"], python_executable=python, node_executable=payload / target["node_entrypoint"],
                         identity=identity, keychain=os.environ.get("AVIBE_CODESIGN_KEYCHAIN"))
    signed = digest(python)
    for alias in PYTHON_ALIASES:
        path = payload / alias
        shutil.copy(python, path)
        if digest(path) != signed:
            raise AdmissionError("signed Python alias copy mismatch")
    archive = work / "signed.zip"
    size, count, tree = create_runtime_zip(payload, archive)
    if size > MAX_BYTES or count > MAX_ENTRIES or archive.stat().st_size > MAX_ZIP:
        raise AdmissionError("signed runtime exceeds host size or entry limit")
    manifest.update(unpacked_size=size, entry_count=count, tree_sha256=tree,
                    archive_sha256=digest(archive), archive_size=archive.stat().st_size)
    archive.replace(app / RUNTIME / "runtime.zip")
    (app / RUNTIME / "runtime-manifest.json").write_text(json.dumps(manifest, sort_keys=True, indent=2) + "\n")


def main() -> None:
    cli = argparse.ArgumentParser(description=__doc__)
    actions = cli.add_subparsers(dest="action", required=True)
    admit = actions.add_parser("admit-app")
    admit.add_argument("--tar", type=Path, required=True)
    admit.add_argument("--version", required=True)
    for parser in (admit, actions.add_parser("resign-runtime")):
        parser.add_argument("--work", type=Path, required=True)
    args = cli.parse_args()
    try:
        if args.action == "admit-app":
            admit_app(args.tar, args.work, args.version)
        else:
            resign_runtime(args.work)
    except (ValueError, OSError, zipfile.BadZipFile, tarfile.TarError, signing.SigningError, struct.error) as error:
        cli.exit(1, f"Acceptance signing refused: {error!r}\n")


if __name__ == "__main__":
    main()
