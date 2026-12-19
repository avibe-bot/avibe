"""Unsigned branch bytes never control a path, code identity, or program run by the signer."""

from __future__ import annotations

import hashlib
import io
import json
import os
import plistlib
import runpy
import stat
import struct
import sys
import tarfile
import warnings
import zipfile
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "desktop/scripts"
sys.path.insert(0, str(SCRIPTS))
import acceptance_archives as archives
import acceptance_wheel_layout as wheel_layout
import macos_acceptance_signing as acceptance

REVIEWED_MACHO = acceptance.LAYOUT["macho_types"]
ARGON2 = "python/lib/python3.12/site-packages/Crypto/Protocol/_argon2_core.abi3.so"

builder = runpy.run_path(str(SCRIPTS / "build-runtime-bundle.py"))
VERSION = "3.2.12-acceptance.1"
MAIN = "Contents/MacOS/avibe-desktop"
HELPER = "Contents/Helpers/cua-driver"
PYTHON = "python/bin/python3"
NODE = "tools/bin/node"
ALIASES = ("python/bin/python", "python/bin/python3.12")
NPM = "tools/npm/bin/npm-cli.js"
LIB = "python/lib/libpython3.12.dylib"
RUNTIME = "Contents/Resources/runtime"
NESTED = "python/lib/python3.12/ensurepip/_bundled/example.whl"
MACH = struct.pack("<8I", 0xfeedfacf, 0x0100000c, 0, 2, 0, 0, 0, 0)
DYLIB = struct.pack("<8I", 0xfeedfacf, 0x0100000c, 0, 6, 0, 0, 0, 0)
pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX archive modes and Python executable alias links")


def put(root, rel, data, mode=0o644):
    dest = root / rel
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data)
    dest.chmod(mode)
    return dest


def make_tar(app):
    path = app.parent / "app.tar"
    with tarfile.open(path, "w", format=tarfile.USTAR_FORMAT) as t:
        t.add(app, arcname="Avibe.app")
    return path


@pytest.fixture(autouse=True)
def forbid_external_tools(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("the fixture may not run any external tool")
    monkeypatch.setattr(acceptance.signing.subprocess, "run", forbidden)


@pytest.fixture
def package(tmp_path, monkeypatch):
    payload = tmp_path / "builder"
    # Real release builder's input: two links, one regular versioned binary.
    put(payload, ALIASES[1], MACH, 0o755)
    for rel in (ALIASES[0], PYTHON):
        (payload / rel).symlink_to("python3.12")
    put(payload, NODE, MACH + b"node", 0o755)
    put(payload, LIB, DYLIB)
    put(payload, NPM, b"/* fixture */")
    nested = b"PK\x03\x04fixture data, never extracted"
    put(payload, NESTED, nested)
    monkeypatch.setattr(acceptance, "LAYOUT", {
        "macho_types": {p: 2 for p in (PYTHON, *ALIASES, NODE)} | {LIB: 6},
        "nested_sha256": {NESTED: hashlib.sha256(nested).hexdigest()},
    })
    app = tmp_path / "Avibe.app"
    put(app, MAIN, MACH, 0o755)
    put(app, HELPER, MACH, 0o755)
    info = dict(acceptance.BASE_INFO, **plistlib.loads((SCRIPTS.parent / "src-tauri/Info.plist").read_bytes()),
                CFBundleShortVersionString=VERSION, CFBundleVersion=VERSION)
    put(app, "Contents/Info.plist", plistlib.dumps(info))
    put(app, "Contents/embedded.provisionprofile", b"untrusted fixture profile")
    put(app, "Contents/_CodeSignature/CodeResources", b"untrusted fixture seal")
    directory = app / RUNTIME
    directory.mkdir(parents=True)
    for resource in ("icon.icns", "computer-use/LICENSE.md", "computer-use/driver-provenance.json", "computer-use/policy.yaml",
                     "computer-use/sources.json", "computer-use/tools-v0.31.0.json", "en.lproj/InfoPlist.strings",
                     "en.lproj/ServicesMenu.strings", "zh-Hans.lproj/InfoPlist.strings", "zh-Hans.lproj/ServicesMenu.strings"):
        put(app, "Contents/Resources/" + resource, b"synthetic resource")
    builder["create_runtime_zip"](payload, directory / "runtime.zip")
    reference = Path(__file__).parent / "fixtures/desktop_release/gh-v3.2.10rc1"
    manifest = json.loads(next(reference.glob("*aarch64*.runtime-manifest.json")).read_text())
    put(app, RUNTIME + "/runtime-manifest.json", json.dumps(manifest).encode())
    return app, payload


def put_profile(app, profile):
    for name in ("policy.yaml", "tools-v0.31.0.json"):
        put(app, f"Contents/Resources/computer-use/{profile}/{name}", b"synthetic resource")


@pytest.fixture
def profile_app(package):
    app, _ = package
    for profile in ("legacy", "menu"):
        put_profile(app, profile)
    return app


def test_admit_computer_use_profiles(profile_app, tmp_path):
    acceptance.admit_app(make_tar(profile_app), tmp_path / "work", VERSION)


def test_admit_desktop_control_profile(package, tmp_path):
    app, _ = package
    for profile in ("legacy", "menu", "desktop-control"):
        put_profile(app, profile)
    acceptance.admit_app(make_tar(app), tmp_path / "work", VERSION)


@pytest.mark.parametrize("profile", ["legacy", "menu"])
@pytest.mark.parametrize("complete", [False, True], ids=["empty", "complete"])
def test_refuse_single_computer_use_profile(package, tmp_path, profile, complete):
    app, _ = package
    if complete:
        put_profile(app, profile)
    else:
        (app / "Contents/Resources/computer-use" / profile).mkdir()
    with pytest.raises(archives.AdmissionError, match="missing app file: Contents/Resources/computer-use/"):
        acceptance.admit_app(make_tar(app), tmp_path / "work", VERSION)


@pytest.mark.parametrize(("path", "kind"), [
    ("legacy/extra.json", "file"), ("menu/extra.json", "file"), ("menu/extra/policy.yaml", "directory"),
    ("other/policy.yaml", "directory"), ("legacy2/policy.yaml", "directory"),
    ("legacy/policy.yaml.bak", "file"), ("menu/tools-v0.31.0.json.bak", "file"),
])
def test_refuse_extra_computer_use_resources(profile_app, tmp_path, path, kind):
    put(profile_app, f"Contents/Resources/computer-use/{path}", b"extra")
    with pytest.raises(archives.AdmissionError, match=f"unexpected app {kind}: Contents/Resources/computer-use/"):
        acceptance.admit_app(make_tar(profile_app), tmp_path / "work", VERSION)


@pytest.mark.parametrize("path", ["legacy/policy.yaml", "menu/tools-v0.31.0.json", "policy.yaml"])
def test_refuse_missing_computer_use_resources(profile_app, tmp_path, path):
    (profile_app / "Contents/Resources/computer-use" / path).unlink()
    with pytest.raises(archives.AdmissionError, match=f"missing app file: Contents/Resources/computer-use/{path}"):
        acceptance.admit_app(make_tar(profile_app), tmp_path / "work", VERSION)


def test_release_writer_keeps_before_move_bytes(tmp_path):
    payload = tmp_path / "tree"
    put(payload, "bin/node", b"fixture node\n", 0o755)
    put(payload, "notice", b"fixture notice\n")
    archive = tmp_path / "runtime.zip"
    # Recorded by the unmodified release builder, before factoring out the writer.
    assert builder["create_runtime_zip"](payload, archive) == (28, 2, "f05fa8d1297ca8843397ceb7d1fee295106bcc174dd7a511c8bffd826ec1ff68")
    assert hashlib.sha256(archive.read_bytes()).hexdigest() == "af5d2a3fa26ab70d93d1809b2b17e867a33e30140c1c00fd66bd9cce69c021f0"


def test_admission_then_resign_uses_only_canonical_programs_and_rewrites_host_manifest(package, tmp_path, monkeypatch):
    app, _ = package
    work = tmp_path / "work"
    acceptance.admit_app(make_tar(app), work, VERSION)
    admitted = work / "bundle/Avibe.app"
    assert not (admitted / "Contents/embedded.provisionprofile").exists()
    assert not (admitted / "Contents/_CodeSignature").exists()
    # No signing seam in production. Exercise the actual release classifier;
    # stub only the offline signing and verification operations it would call.
    signed = []
    def sign(command, *, label):
        path = Path(command[-1])
        signed.append(path.relative_to(work / "payload").as_posix())
        if path.name == "python3":
            assert command[command.index("--entitlements") + 1] == str(SCRIPTS.parent / "entitlements/runtime-python-aarch64.plist")
        path.write_bytes(path.read_bytes() + b"sealed by fixture")
    monkeypatch.setattr(acceptance.signing, "codesign", sign)
    monkeypatch.setattr(acceptance.signing, "verify_code", lambda *a, **kw: None)
    monkeypatch.setenv("AVIBE_CODESIGN_IDENTITY", "fixture identity")
    old = json.loads((admitted / RUNTIME / "runtime-manifest.json").read_bytes())
    acceptance.resign_runtime(work)
    assert sorted(signed) == sorted([PYTHON, NODE, LIB])
    archive = admitted / RUNTIME / "runtime.zip"
    manifest = json.loads((admitted / RUNTIME / "runtime-manifest.json").read_bytes())
    unpacked = tmp_path / "roundtrip"
    archives.read_runtime_zip(archive, unpacked)
    for name in (PYTHON, *ALIASES):
        path = unpacked / name
        assert path.read_bytes() == MACH + b"sealed by fixture"
        assert path.stat().st_mode & 0o777 == 0o755 and path.stat().st_nlink == 1
    # Independently reproduce the Rust installed-tree calculation, not just a
    # comparison of two calls to the same writer.
    tree = hashlib.sha256(b"avibe-runtime-tree-v1\0")
    files = sorted(p for p in unpacked.rglob("*") if p.is_file())
    for path in files:
        name = path.relative_to(unpacked).as_posix().encode()
        data = path.read_bytes()
        tree.update(len(name).to_bytes(8, "big") + name + len(data).to_bytes(8, "big") + data)
    derived = dict(archive_size=archive.stat().st_size, archive_sha256=hashlib.sha256(archive.read_bytes()).hexdigest(),
                   entry_count=len(files), unpacked_size=sum(p.stat().st_size for p in files), tree_sha256=tree.hexdigest())
    assert manifest == old | derived
    roundtrip = tmp_path / "roundtrip.zip"
    assert builder["create_runtime_zip"](unpacked, roundtrip)[2] == derived["tree_sha256"]
    assert archive.read_bytes() == roundtrip.read_bytes()


@pytest.mark.parametrize(("case", "reason"), [
    ("identifier", "CFBundleIdentifier"), ("executable", "CFBundleExecutable"), ("version", "CFBundleShortVersionString"),
    ("dispatch", "acceptance.N"), ("plist-key", "Info.plist key"), ("arch", "thin arm64"), ("main-mode", "thin arm64"),
    ("extra-code", "unexpected app Mach-O"), ("zip-in-icon", "nested archive"), ("entrypoint", "manifest python_entrypoint"),
    ("archive-path", "manifest archive"), ("extra-exec", "unreviewed runtime Mach-O"), ("extra-lib", "unreviewed runtime Mach-O"),
    ("foreign-alias", "unreviewed runtime Mach-O"), ("missing-alias", "missing Python alias"), ("alias-bytes", "alias differs"),
    ("runtime-nested", "unexpected nested archive"), ("nested-pin", "nested archive pin mismatch"),
])
def test_untrusted_package_refused_before_identity_or_signing(package, tmp_path, case, reason):
    app, payload = package
    info = app / "Contents/Info.plist"
    manifest_file = app / RUNTIME / "runtime-manifest.json"
    if case in {"identifier", "executable", "version", "plist-key"}:
        key, value = {"identifier": ("CFBundleIdentifier", "fixture.other"), "executable": ("CFBundleExecutable", "../unknown"),
                      "version": ("CFBundleShortVersionString", "3.2.12-rc.1"), "plist-key": ("ExtraFixtureKey", "fixture")}[case]
        info.write_bytes(plistlib.dumps(plistlib.loads(info.read_bytes()) | {key: value}))
    elif case in {"entrypoint", "archive-path"}:
        key = "python_entrypoint" if case == "entrypoint" else "archive"
        manifest_file.write_text(json.dumps(json.loads(manifest_file.read_bytes()) | {key: "outside"}))
    elif case == "arch":
        put(app, MAIN, MACH[:4] + struct.pack("<I", 0x01000007) + MACH[8:], 0o755)
    elif case == "main-mode":
        (app / MAIN).chmod(0o644)
    elif case == "extra-code":
        put(app, "Contents/Resources/extra", MACH)
    elif case == "zip-in-icon":
        put(app, "Contents/Resources/icon.icns", b"PK\x03\x04fixture")
    elif case not in {"dispatch"}:
        if case in {"extra-exec", "extra-lib", "foreign-alias"}:
            put(payload, "python/bin/unknown", DYLIB if case == "extra-lib" else MACH)
        elif case in {"missing-alias", "alias-bytes"}:
            (payload / ALIASES[0]).unlink()
            if case == "alias-bytes":
                put(payload, ALIASES[0], MACH + b"different", 0o755)
        elif case == "runtime-nested":
            put(payload, "python/opaque.data", b"PK\x03\x04fixture")
        else:
            put(payload, NESTED, b"PK\x03\x04changed data")
        builder["create_runtime_zip"](payload, app / RUNTIME / "runtime.zip")
    archive = make_tar(app)
    before = set(tmp_path.iterdir())
    with pytest.raises(archives.AdmissionError, match=reason):
        acceptance.admit_app(archive, tmp_path / "work", VERSION if case != "dispatch" else "3.2.12-rc.1")
    assert set(tmp_path.iterdir()) == before


@pytest.mark.parametrize(("case", "reason"), [
    ("unlisted", "unreviewed runtime Mach-O: python/lib/extra.dylib"),
    ("absent", "runtime Mach-O inventory"),
    ("wrong-type", "unreviewed runtime Mach-O: python/lib/libpython3.12.dylib"),
])
def test_runtime_inventory_requires_exact_paths_and_types(package, tmp_path, case, reason):
    app, _ = package
    payload = tmp_path / "admitted"
    archives.read_runtime_zip(app / RUNTIME / "runtime.zip", payload)
    _, target = acceptance.runtime_manifest(app)
    acceptance.inspect_payload(payload, target)
    if case == "unlisted":
        put(payload, "python/lib/extra.dylib", DYLIB)
    elif case == "absent":
        (payload / LIB).unlink()
    else:
        put(payload, LIB, MACH)
    with pytest.raises(archives.AdmissionError, match=reason):
        acceptance.inspect_payload(payload, target)


def test_reviewed_argon2_bundle_is_admitted(package, tmp_path):
    app, _ = package
    payload = tmp_path / "admitted"
    archives.read_runtime_zip(app / RUNTIME / "runtime.zip", payload)
    _, target = acceptance.runtime_manifest(app)
    # Type 8 is MH_BUNDLE, observed independently from the unsigned artifact.
    put(payload, ARGON2, struct.pack("<8I", 0xfeedfacf, 0x0100000c, 0, 8, 0, 0, 0, 0))
    acceptance.LAYOUT["macho_types"].update({path: kind for path, kind in REVIEWED_MACHO.items() if path == ARGON2})
    acceptance.inspect_payload(payload, target)


@pytest.mark.parametrize("case", ["added", "removed", "type-changed"])
def test_wheel_guard_reports_native_inventory_drift(tmp_path, case):
    prefix = "python/lib/python3.12/site-packages/"
    filename = "pkg/.dylibs/example.dylib"
    expected = {prefix + filename: 6} if case != "added" else {}
    if case != "removed":
        put(tmp_path, filename, MACH if case == "type-changed" else DYLIB)
    with pytest.raises(archives.AdmissionError) as error:
        wheel_layout.check_inventory(tmp_path, prefix, expected)
    expected_delta = {"added": "layout=absent, wheels=6", "removed": "layout=6, wheels=absent",
                      "type-changed": "layout=6, wheels=2"}
    assert f"{prefix}{filename}: {expected_delta[case]}" in str(error.value)


@pytest.mark.parametrize("container", ["tar", "zip"])
@pytest.mark.parametrize(("case", "reason"), [("traversal", "unsafe archive path"), ("absolute", "outside Avibe.app|unsafe archive path"),
    ("symlink", "links"), ("device", "special files"), ("fifo", "special files"), ("setuid", "setuid"),
    ("duplicate", "duplicate"), ("case", "case or Unicode collision"), ("size", "size limit"), ("count", "entry count|oversized"),
    ("appledouble", "unsafe archive path")])
def test_strict_archive_readers_write_only_bounded_regular_files(tmp_path, monkeypatch, container, case, reason):
    root = tmp_path / "work"
    root.mkdir()
    names = {"traversal": ["Avibe.app/../../../sentinel"], "absolute": ["/fixture"], "duplicate": ["Avibe.app/a"] * 2,
             "case": ["Avibe.app/Foo/a", "Avibe.app/foo/b"], "appledouble": ["Avibe.app/._file"]}.get(case, ["Avibe.app/file"])
    kind = {"symlink": stat.S_IFLNK, "device": stat.S_IFCHR, "fifo": stat.S_IFIFO}.get(case, stat.S_IFREG)
    mode = 0o4755 if case == "setuid" else 0o644
    archive = tmp_path / "input"
    if container == "tar":
        with tarfile.open(archive, "w", format=tarfile.USTAR_FORMAT) as t:
            for name in names:
                item = tarfile.TarInfo(name)
                item.type = {stat.S_IFREG: tarfile.REGTYPE, stat.S_IFLNK: tarfile.SYMTYPE, stat.S_IFCHR: tarfile.CHRTYPE,
                             stat.S_IFIFO: tarfile.FIFOTYPE}[kind]
                item.mode = mode
                item.size = 0 if kind != stat.S_IFREG else 4
                t.addfile(item, io.BytesIO(b"data"))
        reader = archives.read_app_tar
    else:
        with zipfile.ZipFile(archive, "w") as z, warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            for name in names:
                item = zipfile.ZipInfo(name)
                item.external_attr = (kind | mode) << 16
                z.writestr(item, b"data")
        reader = archives.read_runtime_zip
    if case in {"size", "count"}:
        monkeypatch.setattr(archives, "MAX_BYTES" if case == "size" else "MAX_ENTRIES", 1 if case == "size" else 0)
    (tmp_path / "sentinel").write_bytes(b"unchanged")
    before = set(tmp_path.iterdir())
    with pytest.raises(archives.AdmissionError, match=reason):
        reader(archive, root / "extracted")
    assert set(tmp_path.iterdir()) == before and (tmp_path / "sentinel").read_bytes() == b"unchanged"


def test_ustar_hardlink_refused_without_touching_target(tmp_path):
    archive = tmp_path / "input"
    with tarfile.open(archive, "w", format=tarfile.USTAR_FORMAT) as t:
        item = tarfile.TarInfo("Avibe.app/linked")
        item.type, item.linkname = tarfile.LNKTYPE, "fixture"
        t.addfile(item)
    with pytest.raises(archives.AdmissionError, match="tar links"):
        archives.read_app_tar(archive, tmp_path / "work")
    assert not list((tmp_path / "work").iterdir())


@pytest.mark.parametrize("link", ["symlink", "hardlink"])
def test_linked_python_alias_refused_before_signing(package, tmp_path, link):
    app, _ = package
    work = tmp_path / "work"
    acceptance.admit_app(make_tar(app), work, VERSION)
    alias = work / "payload" / ALIASES[0]
    alias.unlink()
    outside = tmp_path / "sentinel"
    outside.write_bytes(MACH)
    if link == "hardlink":
        os.link(outside, alias)
    else:
        alias.symlink_to(outside)
    with pytest.raises(archives.AdmissionError, match="Python alias must be a single-link regular file"):
        acceptance.resign_runtime(work)
    assert outside.read_bytes() == MACH
