from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import urllib.error
import zipfile

import pytest


SCRIPT = Path(__file__).parents[1] / "ios/scripts/prepare_iroh_app.py"
spec = importlib.util.spec_from_file_location("prepare_iroh_app", SCRIPT)
assert spec and spec.loader
app = importlib.util.module_from_spec(spec)
spec.loader.exec_module(app)


BINARY_MEMBERS = {
    "Iroh.xcframework/Info.plist": b"plist",
    "Iroh.xcframework/ios-arm64/libiroh_ffi.a": b"device",
    "Iroh.xcframework/ios-arm64/Headers/Export.h": b"#include \"iroh_ffiFFI.h\"",
    "Iroh.xcframework/ios-arm64/Headers/iroh_ffiFFI.h": b"header",
    "Iroh.xcframework/ios-arm64/Headers/module.modulemap": b"module Iroh {}",
    "Iroh.xcframework/ios-arm64_x86_64-simulator/libiroh_ffi-ios-simulator.a": b"simulator",
    "Iroh.xcframework/ios-arm64_x86_64-simulator/Headers/Export.h": b"#include \"iroh_ffiFFI.h\"",
    "Iroh.xcframework/ios-arm64_x86_64-simulator/Headers/iroh_ffiFFI.h": b"header",
    "Iroh.xcframework/ios-arm64_x86_64-simulator/Headers/module.modulemap": b"module Iroh {}",
}


def archive(members: dict[str, bytes]) -> bytes:
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as result:
        for name, content in members.items():
            result.writestr(name, content)
    return output.getvalue()


def pin_for(staging: Path, *, published: bool = True) -> dict:
    binary = (staging / "IrohLib.xcframework.zip").read_bytes()
    binding = (staging / "IrohLib.swift").read_bytes()
    support = (staging / "IrohLib-support.zip").read_bytes()
    assets = {}
    for name, data in (
        (app.BINARY_NAME, binary),
        (app.BINDING_NAME, binding),
        (app.SUPPORT_NAME, support),
        (app.MANIFEST_NAME, (staging / app.MANIFEST_NAME).read_bytes()),
        *[(name, (staging / name).read_bytes()) for name in app.GRAPH_NAMES],
    ):
        assets[name] = {
            "url": f"https://github.com/avibe-bot/avibe/releases/download/iroh-apple-v1.2.0-1/{name}",
            "sha256": hashlib.sha256(data).hexdigest(),
            "size": len(data),
        }
    return {
        "schema_version": 1,
        "release_state": "published" if published else "pending",
        "release_tag": "iroh-apple-v1.2.0-1",
        "sha256": hashlib.sha256(binary).hexdigest(),
        "upstream_commit": "commit",
        "iroh_core_version": "1.4.1",
        "deployment_target": "17.0",
        "assets": assets,
    }


def make_staging(tmp_path: Path) -> Path:
    staging = tmp_path / "IrohLib"
    staging.mkdir(parents=True)
    binding = b"// generated wrapper\n"
    binary = archive(BINARY_MEMBERS)
    (staging / "IrohLib.xcframework.zip").write_bytes(binary)
    for name, content in BINARY_MEMBERS.items():
        path = staging / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    (staging / "IrohLib.swift").write_bytes(binding)
    (staging / "IrohLib-support.zip").write_bytes(archive({"IrohLib.swift": binding}))
    (staging / "manifest.json").write_text(json.dumps({
        "iroh_ffi_commit": "commit",
        "iroh_core_version": "1.4.1",
        "ios_deployment_target": "17.0",
        "features": ["metrics", "tls-ring"],
        "excluded_iroh_features": ["fast-apple-datapath", "portmapper"],
    }))
    for name in app.GRAPH_NAMES:
        (staging / name).write_text('iroh feature "metrics"\niroh feature "tls-ring"\n')
    (staging / "verified.json").write_text(json.dumps({
        "schema_version": 1,
        "release_tag": "iroh-apple-v1.2.0-1",
        "binary_sha256": hashlib.sha256((staging / "IrohLib.xcframework.zip").read_bytes()).hexdigest(),
        "binding_sha256": hashlib.sha256(binding).hexdigest(),
        "support_sha256": hashlib.sha256((staging / "IrohLib-support.zip").read_bytes()).hexdigest(),
        "manifest_sha256": hashlib.sha256((staging / "manifest.json").read_bytes()).hexdigest(),
        "graph_sha256": {
            name: hashlib.sha256((staging / name).read_bytes()).hexdigest()
            for name in app.GRAPH_NAMES
        },
    }))
    return staging


def test_pending_pin_is_rejected(tmp_path):
    staging = make_staging(tmp_path)
    pin = pin_for(staging, published=False)
    path = tmp_path / "release.json"
    path.write_text(json.dumps(pin))
    try:
        app.load_pin(path)
    except ValueError as error:
        assert "not published" in str(error)
    else:
        raise AssertionError("pending consumer pin was accepted")


def test_verify_local_requires_published_pin_and_matching_wrapper(tmp_path):
    staging = make_staging(tmp_path)
    pin = pin_for(staging)
    assert app.verify_local(staging, pin)["release_tag"] == pin["release_tag"]
    pending = {**pin, "release_state": "pending"}
    try:
        app.verify_local(staging, pending)
    except ValueError as error:
        assert "not published" in str(error)
    else:
        raise AssertionError("pending consumer pin was accepted")

    (staging / "IrohLib.swift").write_bytes(b"different")
    try:
        app.verify_local(staging, pin)
    except ValueError as error:
        assert "published pin" in str(error) or "support archive" in str(error)
    else:
        raise AssertionError("wrapper provenance mismatch was accepted")


def test_feature_graph_rejects_forbidden_discovery(tmp_path):
    staging = make_staging(tmp_path)
    (staging / app.GRAPH_NAMES[0]).write_text('iroh feature "metrics"\nmulticast\n')
    pin = pin_for(staging)
    try:
        app.verify_local(staging, pin)
    except ValueError as error:
        assert "local discovery" in str(error)
    else:
        raise AssertionError("forbidden feature graph was accepted")


def test_verify_local_rejects_extracted_framework_changes(tmp_path):
    staging = make_staging(tmp_path)
    pin = pin_for(staging)
    (staging / "Iroh.xcframework/ios-arm64/libiroh_ffi.a").write_bytes(b"tampered")
    try:
        app.verify_local(staging, pin)
    except ValueError as error:
        assert "staged xcframework file" in str(error)
    else:
        raise AssertionError("tampered extracted framework was accepted")

    staging = make_staging(tmp_path / "missing")
    (staging / "Iroh.xcframework/ios-arm64/Headers/module.modulemap").unlink()
    try:
        app.verify_local(staging, pin_for(staging))
    except ValueError as error:
        assert "staged xcframework files differ" in str(error)
    else:
        raise AssertionError("incomplete extracted framework was accepted")

    staging = make_staging(tmp_path / "extra")
    (staging / "Iroh.xcframework/extra.txt").write_bytes(b"unexpected")
    try:
        app.verify_local(staging, pin_for(staging))
    except ValueError as error:
        assert "unexpected staged xcframework file" in str(error)
    else:
        raise AssertionError("extra extracted framework file was accepted")


def test_verify_local_authenticates_manifest_and_provenance(tmp_path):
    staging = make_staging(tmp_path)
    pin = pin_for(staging)
    (staging / "manifest.json").write_text(json.dumps({"features": ["metrics"]}))
    try:
        app.verify_local(staging, pin)
    except ValueError as error:
        assert "staged manifest" in str(error)
    else:
        raise AssertionError("modified manifest was accepted")


def test_archive_expansion_bound_is_checked_before_decompression(monkeypatch):
    monkeypatch.setattr(app, "MAX_MEMBER_BYTES", 8)
    monkeypatch.setattr(zipfile.ZipFile, "testzip", lambda _archive: (_ for _ in ()).throw(AssertionError("testzip ran")))
    try:
        app.archive_members(archive({"large": b"0123456789"}), label="fixture")
    except ValueError as error:
        assert "oversized fixture member" in str(error)
    else:
        raise AssertionError("oversized archive member was accepted")



def test_product_verifier_phase_propagates_pending_pin_failure(tmp_path):
    checkout = tmp_path / "checkout"
    scripts = checkout / "ios/scripts"
    checker = checkout / "packaging/iroh-apple/check-private-apple-datapath.sh"
    scripts.mkdir(parents=True)
    checker.parent.mkdir(parents=True)
    shutil.copyfile(SCRIPT, scripts / "prepare_iroh_app.py")
    product_script = scripts / "verify_iroh_app_product.sh"
    shutil.copyfile(SCRIPT.parent / "verify_iroh_app_product.sh", product_script)
    product_script.chmod(0o755)

    shutil.copyfile(
        SCRIPT.parents[2] / "packaging/iroh-apple/check-private-apple-datapath.sh",
        checker,
    )
    checker.chmod(0o755)
    (checkout / "packaging/iroh-apple/release.json").write_text(json.dumps({
        "schema_version": 1,
        "release_state": "pending",
    }))
    result = subprocess.run(
        [
            str(scripts / "verify_iroh_app_product.sh"),
            str(tmp_path / "staging"),
            str(tmp_path / "Avibe"),
            "",
            "NO",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "not published" in result.stderr

    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    fake_python = fake_bin / "python3"
    fake_python.write_text("#!/bin/sh\nexit 0\n")
    fake_python.chmod(0o755)
    fake_env = {**os.environ, "PATH": f"{fake_bin}:{os.environ['PATH']}"}
    result = subprocess.run(
        [
            str(product_script),
            str(tmp_path / "staging"),
            str(tmp_path / "Avibe"),
            str(tmp_path / "missing-debug.dylib"),
            "YES",
        ],
        capture_output=True,
        text=True,
        env=fake_env,
        check=False,
    )
    assert result.returncode != 0
    assert "Debug dylib does not exist" in result.stderr

    result = subprocess.run(
        [
            str(product_script),
            str(tmp_path / "staging"),
            str(tmp_path / "Avibe"),
            "",
            "YES",
        ],
        capture_output=True,
        text=True,
        env=fake_env,
        check=False,
    )
    assert result.returncode != 0
    assert "has no configured Debug dylib input" in result.stderr

    result = subprocess.run(
        [
            str(product_script),
            str(tmp_path / "staging"),
            str(tmp_path / "Avibe"),
            str(tmp_path / "unexpected-debug.dylib"),
            "NO",
        ],
        capture_output=True,
        text=True,
        env=fake_env,
        check=False,
    )
    assert result.returncode != 0
    assert "incompatible Debug dylib input" in result.stderr

    project = (Path(__file__).parents[1] / "ios/Avibe.xcodeproj/project.pbxproj").read_text()
    assert "name = IrohLib;" in project
    assert "PRODUCT_MODULE_NAME = IrohLib;" in project
    group = project.split("700000000000000000000008 /* IrohLib */ = {", 1)[1].split(
        "700000000000000000000003 /* Resources */ = {", 1
    )[0]
    assert "path = IrohLib;" in group
    assert "200000000000000000000130 /* IrohLib.swift */" in group
    assert "200000000000000000000131 /* Iroh.xcframework */" in group
    assert "$(SRCROOT)/../packaging/iroh-apple/release.json" in project
    assert "$(SRCROOT)/../packaging/iroh-apple/check-private-apple-datapath.sh" in project
    assert "$(TARGET_BUILD_DIR)/$(EXECUTABLE_PATH)" in project
    debug_config = project.split("C00000000000000000000003 /* Debug */ = {", 1)[1].split(
        "C00000000000000000000004 /* Release */ = {", 1
    )[0]
    release_config = project.split("C00000000000000000000004 /* Release */ = {", 1)[1].split(
        "C00000000000000000000005 /* Debug */ = {", 1
    )[0]
    assert 'ENABLE_DEBUG_DYLIB = YES;' in debug_config
    assert 'IROH_DEBUG_DYLIB_INPUT = "$(TARGET_BUILD_DIR)/$(WRAPPER_NAME)/$(EXECUTABLE_NAME).debug.dylib";' in debug_config
    assert 'IROH_DEBUG_DYLIB_PATH = "$(TARGET_BUILD_DIR)/$(WRAPPER_NAME)/$(EXECUTABLE_NAME).debug.dylib";' in debug_config
    assert "ENABLE_DEBUG_DYLIB = NO;" in release_config
    assert "IROH_DEBUG_DYLIB_INPUT = /dev/null;" in release_config
    assert 'IROH_DEBUG_DYLIB_PATH = "";' in release_config
    final_phase = project.split("D00000000000000000000003 /* Verify linked Iroh artifact */ = {", 1)[1].split(
        "/* Begin PBXSourcesBuildPhase section */", 1
    )[0]
    assert "verify_iroh_app_product.sh" in final_phase
    assert "IROH_DEBUG_DYLIB_INPUT" in final_phase
    assert "IROH_DEBUG_DYLIB_PATH" in final_phase
    assert "$ENABLE_DEBUG_DYLIB" in final_phase

    notification = project.split("500000000000000000000003 /* NotificationService */ = {", 1)[1].split(
        "500000000000000000000004 /* IrohLib */ = {", 1
    )[0]
    assert "IrohLib" not in notification
    assert "Iroh.xcframework" not in notification


def _make_asset_bundle(tmp_path: Path) -> tuple[dict, Path, dict[str, bytes]]:
    seed = make_staging(tmp_path / "seed")
    pin = pin_for(seed)
    pin_path = tmp_path / "release.json"
    pin_path.write_text(json.dumps(pin), encoding="utf-8")
    assets_by_url = {
        pin["assets"][name]["url"]: (seed / name).read_bytes()
        for name in app.ASSET_NAMES
    }
    return pin, pin_path, assets_by_url


def test_stage_reuses_verified_staging_without_downloading(tmp_path, monkeypatch, capsys):
    staging = make_staging(tmp_path)
    pin = pin_for(staging)
    pin_path = tmp_path / "release.json"
    pin_path.write_text(json.dumps(pin), encoding="utf-8")

    def fail_download(item: dict, *, limit: int) -> bytes:
        raise AssertionError(f"download should not run on verified cache hit: {item['url']}")

    monkeypatch.setattr(app, "download", fail_download)
    app.stage(staging, pin_path=pin_path)

    captured = capsys.readouterr()
    assert f"reused verified published iroh Apple artifact {pin['release_tag']}" in captured.out
    assert captured.err == ""
    assert app.verify_local(staging, pin)["release_tag"] == pin["release_tag"]


@pytest.mark.parametrize("tamper", [
    "extracted_file",
    "extra_framework_file",
    "extra_framework_dir",
    "tampered_zip",
    "stale_verified_json",
    "corrupt_verified_json",
    "stray_top_level_file",
    "top_level_symlink",
    "framework_symlink",
    "staging_is_symlink",
])
def test_stage_rejects_tampered_cache_and_restages_cleanly(tmp_path, monkeypatch, capsys, tamper):
    pin, pin_path, assets_by_url = _make_asset_bundle(tmp_path)
    staging = make_staging(tmp_path / "cached")
    victim_dir = tmp_path / "victim"
    victim_dir.mkdir()
    victim_sentinel = victim_dir / "keep.txt"
    victim_sentinel.write_text("untouched", encoding="utf-8")

    if tamper == "extracted_file":
        (staging / "Iroh.xcframework/ios-arm64/libiroh_ffi.a").write_bytes(b"evil00")
    elif tamper == "extra_framework_file":
        (staging / "Iroh.xcframework/extra.txt").write_bytes(b"extra")
    elif tamper == "extra_framework_dir":
        (staging / "Iroh.xcframework/extra-dir").mkdir()
    elif tamper == "tampered_zip":
        (staging / app.BINARY_NAME).write_bytes(b"not-a-valid-zip")
    elif tamper == "stale_verified_json":
        stale = json.loads((staging / "verified.json").read_text(encoding="utf-8"))
        stale["release_tag"] = "iroh-apple-v0.0.1-1"
        (staging / "verified.json").write_text(json.dumps(stale), encoding="utf-8")
    elif tamper == "corrupt_verified_json":
        (staging / "verified.json").write_text("{broken json", encoding="utf-8")
    elif tamper == "stray_top_level_file":
        (staging / "stray.swift").write_text("// untrusted\n", encoding="utf-8")
    elif tamper == "top_level_symlink":
        external = tmp_path / "external.swift"
        external.write_bytes((staging / app.BINDING_NAME).read_bytes())
        (staging / app.BINDING_NAME).unlink()
        (staging / app.BINDING_NAME).symlink_to(external)
    elif tamper == "framework_symlink":
        target = staging / "Iroh.xcframework/ios-arm64/libiroh_ffi.a"
        external = tmp_path / "external.a"
        external.write_bytes(target.read_bytes())
        target.unlink()
        target.symlink_to(external)
    elif tamper == "staging_is_symlink":
        shutil.rmtree(staging)
        staging.symlink_to(victim_dir)

    # First verify fail-closed when the cache is tampered and network download fails.
    def blocked_download(item: dict, *, limit: int) -> bytes:
        raise urllib.error.URLError("offline")

    monkeypatch.setattr(app, "download", blocked_download)
    with pytest.raises(urllib.error.URLError, match="offline"):
        app.stage(staging, pin_path=pin_path)

    downloaded_urls: list[str] = []

    def fake_download(item: dict, *, limit: int) -> bytes:
        downloaded_urls.append(item["url"])
        return assets_by_url[item["url"]]

    monkeypatch.setattr(app, "download", fake_download)
    app.stage(staging, pin_path=pin_path)

    assert set(downloaded_urls) == set(assets_by_url)
    assert not staging.is_symlink()
    assert victim_sentinel.read_text(encoding="utf-8") == "untouched"
    assert f"staged published iroh Apple artifact {pin['release_tag']}" in capsys.readouterr().out
    assert app.verify_local(staging, pin)["release_tag"] == pin["release_tag"]


def test_cold_miss_stage_decompresses_binary_once_and_verifies_disk_readback(tmp_path, monkeypatch, capsys):
    pin, pin_path, assets_by_url = _make_asset_bundle(tmp_path)
    staging = tmp_path / "cold-miss"

    real_validate_binary = app.validate_binary
    validate_calls = 0

    def counting_validate_binary(data: bytes) -> dict[str, bytes]:
        nonlocal validate_calls
        validate_calls += 1
        return real_validate_binary(data)

    monkeypatch.setattr(app, "validate_binary", counting_validate_binary)
    monkeypatch.setattr(app, "download", lambda item, *, limit: assets_by_url[item["url"]])

    app.stage(staging, pin_path=pin_path)

    assert validate_calls == 1
    assert f"staged published iroh Apple artifact {pin['release_tag']}" in capsys.readouterr().out
    assert app.verify_local(staging, pin)["release_tag"] == pin["release_tag"]

    # Even with single-pass decompression, disk corruption during staging must fail closed.
    corrupt_staging = tmp_path / "corrupt-write"
    real_write_bytes = Path.write_bytes

    def corrupting_write_bytes(self: Path, data: bytes) -> int:
        if self.name == "libiroh_ffi.a" and corrupt_staging in self.parents:
            return real_write_bytes(self, b"X" * len(data))
        return real_write_bytes(self, data)

    monkeypatch.setattr(Path, "write_bytes", corrupting_write_bytes)
    with pytest.raises(ValueError, match="staged xcframework file differs"):
        app.stage(corrupt_staging, pin_path=pin_path)


def _build_static_archive(tmp_path: Path, name: str, c_source: str) -> Path:
    src = tmp_path / f"{name}.c"
    obj = tmp_path / f"{name}.o"
    archive_path = tmp_path / f"lib{name}.a"
    src.write_text(c_source, encoding="utf-8")
    subprocess.run(["cc", "-c", str(src), "-o", str(obj)], check=True, capture_output=True, text=True)
    subprocess.run(["ar", "rcs", str(archive_path), str(obj)], check=True, capture_output=True, text=True)
    return archive_path


def test_private_apple_datapath_checker_streaming_detection_and_controls(tmp_path):
    checker = SCRIPT.parents[2] / "packaging/iroh-apple/check-private-apple-datapath.sh"
    assert shutil.which("cc") and shutil.which("ar"), "cc and ar are required to build test archives"

    # 1. Clean archive passes negative check and fails --expect-hit positive control.
    clean = _build_static_archive(tmp_path, "clean", "int avibe_safe_datapath(void) { return 42; }\n")
    clean_neg = subprocess.run(["bash", str(checker), str(clean)], capture_output=True, text=True)
    assert clean_neg.returncode == 0, clean_neg.stderr
    assert "private Apple datapath check passed: scanned 1 binary/archive candidate(s)" in clean_neg.stdout

    clean_pos = subprocess.run(["bash", str(checker), "--expect-hit", str(clean)], capture_output=True, text=True)
    assert clean_pos.returncode == 1
    assert "positive control failed" in clean_pos.stderr

    # 2. Forbidden symbol hit (both sendmsg_x and recvmsg_x) fails negative check and passes --expect-hit.
    for sym in ("sendmsg_x", "recvmsg_x"):
        sym_archive = _build_static_archive(
            tmp_path,
            f"sym_{sym}",
            f"extern int {sym}(void);\nint avibe_call_{sym}(void) {{ return {sym}(); }}\n",
        )
        sym_neg = subprocess.run(["bash", str(checker), str(sym_archive)], capture_output=True, text=True)
        assert sym_neg.returncode == 1
        assert f"forbidden symbol hit in {sym_archive}" in sym_neg.stdout
        assert sym in sym_neg.stdout
        assert "private Apple datapath check failed" in sym_neg.stderr

        sym_pos = subprocess.run(
            ["bash", str(checker), "--expect-hit", str(sym_archive)],
            capture_output=True,
            text=True,
        )
        assert sym_pos.returncode == 0, sym_pos.stderr
        assert "positive control passed" in sym_pos.stdout

    # 3. String-only hit (with a substring-containing non-exact symbol name) triggers only string hit.
    str_archive = _build_static_archive(
        tmp_path,
        "str_only",
        'const char *avibe_note = "uses sendmsg_x datapath";\n'
        "int avibe_sendmsg_x_wrapper(void) { return 1; }\n",
    )
    str_neg = subprocess.run(["bash", str(checker), str(str_archive)], capture_output=True, text=True)
    assert str_neg.returncode == 1
    assert "forbidden symbol hit" not in str_neg.stdout
    assert f"forbidden string hit in {str_archive}" in str_neg.stdout
    assert "uses sendmsg_x datapath" in str_neg.stdout

    str_pos = subprocess.run(["bash", str(checker), "--expect-hit", str(str_archive)], capture_output=True, text=True)
    assert str_pos.returncode == 0, str_pos.stderr
    assert "positive control passed: found 1 forbidden symbol/string hit(s)" in str_pos.stdout

    # 4. Symbol-only hit without string hit (covers leading-underscore and bare symbol matching).
    fake_bin = tmp_path / "fake-nm-bin"
    fake_bin.mkdir()
    fake_nm = fake_bin / "nm"
    fake_nm.write_text(
        "#!/usr/bin/env bash\n"
        "printf '0000000000000000 T _avibe_sendmsg_x_helper\\n'\n"
        "printf '                 U _sendmsg_x\\n'\n"
        "printf '                 U recvmsg_x\\n'\n",
        encoding="utf-8",
    )
    fake_nm.chmod(0o755)
    env_with_fake_nm = {**os.environ, "PATH": f"{fake_bin}:{os.environ['PATH']}"}
    sym_only = subprocess.run(
        ["bash", str(checker), str(clean)],
        capture_output=True,
        text=True,
        env=env_with_fake_nm,
    )
    assert sym_only.returncode == 1
    assert f"forbidden symbol hit in {clean}" in sym_only.stdout
    assert "forbidden string hit" not in sym_only.stdout
    assert "_sendmsg_x" in sym_only.stdout
    assert "recvmsg_x" in sym_only.stdout
    assert "_avibe_sendmsg_x_helper" not in sym_only.stdout

    # 5. Grep tool failure (exit 2) fails closed rather than reporting clean.
    broken_grep_bin = tmp_path / "broken-grep-bin"
    broken_grep_bin.mkdir()
    broken_grep = broken_grep_bin / "grep"
    broken_grep.write_text("#!/usr/bin/env bash\nexit 2\n", encoding="utf-8")
    broken_grep.chmod(0o755)
    env_with_broken_grep = {**os.environ, "PATH": f"{broken_grep_bin}:{os.environ['PATH']}"}
    broken_res = subprocess.run(
        ["bash", str(checker), str(clean)],
        capture_output=True,
        text=True,
        env=env_with_broken_grep,
    )
    assert broken_res.returncode != 0
    assert "private Apple datapath check passed" not in broken_res.stdout
