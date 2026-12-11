"""Security and regression tests for avault pre-execution verification, staging, and receipts."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import stat
import sys

import pytest

from core import avault_verification as av
from core import model_hub_engine_channel as channel
from vibe import api


def _patch_single_binary_table(
    monkeypatch,
    *,
    content: bytes,
    version: str,
    target: str | None = None,
    extra_entries: dict[str, tuple[bytes, str]] | None = None,
) -> tuple[str, str]:
    resolved_target = target or av.avault_platform_target()[0] or "linux-x64"
    releases: dict[str, dict[str, tuple[str, int]]] = {}
    by_target_digest: dict[str, dict[str, tuple[str, int]]] = {resolved_target: {}}
    sizes: set[int] = set()
    versions: list[str] = []

    def _add(ver: str, data: bytes) -> str:
        digest = hashlib.sha256(data).hexdigest()
        releases.setdefault(ver, {})[resolved_target] = (digest, len(data))
        by_target_digest[resolved_target][digest] = (ver, len(data))
        sizes.add(len(data))
        if ver not in versions:
            versions.append(ver)
        return digest

    main_digest = _add(version, content)
    for extra_ver, (extra_data, _) in (extra_entries or {}).items():
        _add(extra_ver, extra_data)

    table = av._DigestTable(
        releases=releases,
        by_target_digest=by_target_digest,
        by_target_sizes={resolved_target: frozenset(sizes)},
        versions=tuple(versions),
    )
    monkeypatch.setattr(av, "_load_digest_table", lambda: table)
    av.clear_avault_verification_cache()
    return resolved_target, main_digest


def test_shipped_digest_table_covers_all_releases_and_pinned_avault_version():
    av._DIGEST_TABLE_CACHE = None
    table = av._load_digest_table()
    expected_targets = {"linux-arm64", "linux-x64", "macos-arm64", "macos-x64", "windows-arm64", "windows-x64"}
    assert "0.1.8" in table.versions
    assert "0.1.15" in table.versions
    assert "0.1.16" in table.versions
    assert api.AVAULT_VERSION in table.releases
    assert len(table.versions) >= 8
    for version, targets in table.releases.items():
        assert set(targets) == expected_targets, version
        for target, (digest, size) in targets.items():
            assert len(digest) == 64
            assert size > 1_000_000
            assert av.lookup_verified_avault_version(target, digest) == version
    for target in api._AVAULT_ARCHIVES:
        assert av.expected_avault_binary_digest(api.AVAULT_VERSION, target) is not None


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell look-alike marker test")
def test_planted_lookalike_is_never_executed_across_status_capabilities_verifier_and_install(tmp_path, monkeypatch):
    marker = tmp_path / "executed.marker"
    lookalike = tmp_path / "avault"
    lookalike.write_text(
        f'#!/bin/sh\ntouch "{marker}"\necho "avault 9.9.9"\nexit 0\n',
        encoding="utf-8",
    )
    lookalike.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(api, "_configured_avault_cli_path", lambda: str(lookalike))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "empty-home"))
    av.clear_avault_verification_cache()

    # Status and capability probes must reject without executing lookalike.
    status = api.avault_status()
    assert status["installed"] is False and status["status"] == "missing"
    assert api.avault_supports_totp() is False
    assert api.avault_supports_system_secrets() is False
    assert api._hd_bitcoin_types_available() is False
    assert not marker.exists()

    # Engine channel AvaultVerifier (secure by default) rejects without executing lookalike.
    verifier = channel.AvaultVerifier(lambda: str(lookalike))
    assert verifier.verifies_binary_before_use is True
    with pytest.raises(channel.ChannelError) as err:
        verifier.verify(public_key="02" + "11" * 32, digest="22" * 32, signature="30" + "00" * 10)
    assert err.value.reason == "verifier_unavailable"
    assert not marker.exists()

    # Offline install fails closed without executing lookalike (no existing_newer_than_pin bypass).
    monkeypatch.setattr(
        api,
        "_download_pinned_release_file",
        lambda *_a, **_kw: (_ for _ in ()).throw(OSError("offline")),
    )
    res = api.ensure_avault_installed()
    assert res["ok"] is False and res["installed"] is False
    assert not marker.exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX PATH & FIFO test")
def test_bare_name_skips_earlier_lookalike_in_path_and_non_exec_or_fifo_fail_closed(tmp_path, monkeypatch):
    marker = tmp_path / "poisoned.marker"
    dir_bad = tmp_path / "bad-bin"
    dir_good = tmp_path / "good-bin"
    dir_bad.mkdir()
    dir_good.mkdir()

    bad = dir_bad / "avault"
    bad.write_text(f'#!/bin/sh\ntouch "{marker}"\necho "avault 0.1.16"\n', encoding="utf-8")
    bad.chmod(0o755)

    good_bytes = b"#!/bin/sh\necho genuine-0.1.16\n"
    good = dir_good / "avault"
    good.write_bytes(good_bytes)
    good.chmod(0o755)
    target, _digest = _patch_single_binary_table(monkeypatch, content=good_bytes, version="0.1.16")

    # Bare "avault" skips the earlier unverified look-alike and selects the later genuine binary.
    resolved = av.resolve_verified_avault_for_status(
        "avault",
        path_env=f"{dir_bad}{os.pathsep}{dir_good}",
        target=target,
    )
    assert resolved is not None
    assert resolved.resolved_path == str(good.resolve())
    assert resolved.version == "0.1.16"
    assert not marker.exists()

    # Non-executable file with genuine bytes is rejected.
    good.chmod(0o644)
    av.clear_avault_verification_cache()
    assert av.verify_avault_binary_for_status(str(good), target=target) is None

    # Named pipe (FIFO) fails closed immediately without hanging (O_NONBLOCK).
    fifo = tmp_path / "avault-fifo"
    os.mkfifo(fifo, 0o755)
    assert av.verify_avault_binary_for_status(str(fifo), target=target) is None


@pytest.mark.skipif(os.name == "nt", reason="POSIX staging permissions test")
def test_staging_no_replace_contamination_and_noexec_fallback(tmp_path, monkeypatch):
    src = tmp_path / "external" / "avault"
    src.parent.mkdir()
    content = b"#!/bin/sh\necho staged-0.1.16\n"
    src.write_bytes(content)
    src.chmod(0o755)
    target, digest = _patch_single_binary_table(monkeypatch, content=content, version="0.1.16")

    stage_root = tmp_path / "stage"
    launch = av.prepare_verified_avault_launch(candidate_path=str(src), stage_root=stage_root, target=target)
    gen_dir = Path(launch.exec_dir)
    gen_bin = Path(launch.exec_path)
    assert gen_dir == stage_root / f"0.1.16-{digest[:16]}"
    assert stat.S_IMODE(gen_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(gen_bin.stat().st_mode) == 0o500
    assert os.listdir(gen_dir) == ["avault"]

    # Deleting the original external file does not break the immutable staged copy.
    src.unlink()
    assert gen_bin.read_bytes() == content

    # Re-create source for negative staging checks:
    src.write_bytes(content)
    src.chmod(0o755)

    # Contaminated existing generation dir (extra file) must fail closed without repairing in place.
    (gen_dir / "extra.so").write_bytes(b"evil")
    with pytest.raises(av.AvaultStagingError):
        av.prepare_verified_avault_launch(candidate_path=str(src), stage_root=stage_root, target=target)
    assert (gen_dir / "extra.so").exists()

    # Pre-existing EMPTY generation dir must also fail closed (no os.rename overwrite!).
    stage_root_empty = tmp_path / "stage-empty"
    pre_existing_empty = stage_root_empty / f"0.1.16-{digest[:16]}"
    pre_existing_empty.mkdir(parents=True, mode=0o700)
    with pytest.raises(av.AvaultStagingError):
        av.prepare_verified_avault_launch(candidate_path=str(src), stage_root=stage_root_empty, target=target)
    assert os.listdir(pre_existing_empty) == []

    # When primary home staging root is mounted noexec, fallback selects another executable private root.
    fake_home = tmp_path / "home-noexec"
    (fake_home / "run").mkdir(parents=True)
    monkeypatch.setattr(av, "_physical_avibe_home", lambda: fake_home)
    real_noexec = av._path_is_noexec
    monkeypatch.setattr(
        av,
        "_path_is_noexec",
        lambda p: True if str(p).startswith(str(fake_home)) else real_noexec(p),
    )
    fallback_launch = av.prepare_verified_avault_launch(candidate_path=str(src), target=target)
    assert not str(fallback_launch.exec_path).startswith(str(fake_home))
    assert Path(fallback_launch.exec_path).read_bytes() == content


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission test")
def test_per_verb_min_version_bound_atomically_to_launched_image(tmp_path, monkeypatch):
    marker = tmp_path / "ran-0115.marker"
    bin_0115 = tmp_path / "avault"
    content = f'#!/bin/sh\ntouch "{marker}"\necho ok\n'.encode("utf-8")
    bin_0115.write_bytes(content)
    bin_0115.chmod(0o755)
    target, _digest = _patch_single_binary_table(monkeypatch, content=content, version="0.1.15")

    with pytest.raises(av.AvaultVersionTooOldError) as exc:
        av.prepare_verified_avault_launch(
            candidate_path=str(bin_0115),
            min_version="0.1.16",
            stage_root=tmp_path / "stage",
            target=target,
        )
    assert exc.value.actual_version == "0.1.15"
    assert exc.value.minimum_version == "0.1.16"
    assert not marker.exists()

    # Launch does NOT trust warm status cache if source bytes were tampered afterwards.
    assert av.verify_avault_binary_for_status(str(bin_0115), target=target) is not None
    bin_0115.write_bytes(b"#!/bin/sh\necho tampered\n")
    with pytest.raises(av.AvaultVerificationError):
        av.prepare_verified_avault_launch(
            candidate_path=str(bin_0115),
            stage_root=tmp_path / "stage",
            target=target,
        )


def test_loader_isolation_strips_override_vars_on_all_launches_and_restricts_windows_non_deliver_run(monkeypatch):
    poisoned = {
        "PATH": "/evil/dir:/usr/bin",
        "LD_PRELOAD": "/evil/preload.so",
        "LD_LIBRARY_PATH": "/evil/libs",
        "LD_AUDIT": "/evil/audit.so",
        "DYLD_INSERT_LIBRARIES": "/evil/insert.dylib",
        "DYLD_LIBRARY_PATH": "/evil/dylibs",
        "GCONV_PATH": "/evil/gconv",
        "IFS": ":",
        "BASH_ENV": "/evil/bash_env",
        "ENV": "/evil/env",
        "KEEP_ME": "yes",
    }
    for deliver_run in (False, True):
        env = av.build_avault_subprocess_env(base_env=poisoned, deliver_run=deliver_run)
        assert env["KEEP_ME"] == "yes"
        for forbidden in (
            "LD_PRELOAD",
            "LD_LIBRARY_PATH",
            "LD_AUDIT",
            "DYLD_INSERT_LIBRARIES",
            "DYLD_LIBRARY_PATH",
            "GCONV_PATH",
            "IFS",
            "BASH_ENV",
            "ENV",
        ):
            assert forbidden not in env

    # Windows non-deliver-run restricts PATH/SystemRoot/WINDIR to OS-derived trusted dirs.
    monkeypatch.setattr(av.os, "name", "nt")
    monkeypatch.setattr(av, "_windows_trusted_system_dirs", lambda: (r"C:\Windows\System32", r"C:\Windows"))
    win_env = av.build_avault_subprocess_env(
        base_env={"Path": r"C:\attacker", "SYSTEMROOT": r"C:\fake", "KEEP": "1"},
        deliver_run=False,
    )
    assert win_env["PATH"] == r"C:\Windows\System32"
    assert win_env["SystemRoot"] == r"C:\Windows"
    assert win_env["WINDIR"] == r"C:\Windows"
    assert win_env["KEEP"] == "1"


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS Darwin _CS_DARWIN_USER_TEMP_DIR lookup test")
def test_darwin_receipt_store_uses_real_confstr_outside_home(tmp_path):
    darwin_tmp = av._darwin_user_temp_dir()
    assert darwin_tmp is not None
    assert darwin_tmp.is_dir()
    home = tmp_path / "avibe-home"
    home.mkdir()
    sock = home / "run" / "avault.sock"
    sock.parent.mkdir()
    receipt_path = av.write_agent_launch_receipt(
        home_dir=home,
        socket_path=sock,
        pid=os.getpid(),
        start_token="tok-darwin-1",
        exec_path="/tmp/fake-staged/avault",
        sha256="a" * 64,
        target="macos-arm64",
        store_args=[],
        fingerprint="fp-darwin",
    )
    try:
        assert str(receipt_path).startswith(str(darwin_tmp))
        assert not str(receipt_path).startswith(str(home))
        assert stat.S_IMODE(receipt_path.stat().st_mode) == 0o600
        loaded = av.read_agent_launch_receipt(home_dir=home, socket_path=sock)
        assert loaded is not None and loaded["fingerprint"] == "fp-darwin"
    finally:
        av.clear_agent_launch_receipt(home_dir=home, socket_path=sock)


@pytest.mark.skipif(os.name == "nt", reason="POSIX receipt namespace test")
def test_linux_receipt_store_ignores_env_and_preserves_tmp_fallback_when_run_user_appears(tmp_path, monkeypatch):
    home = tmp_path / "avibe-home"
    (home / "run").mkdir(parents=True)
    sock = home / "run" / "avault.sock"

    fake_run_user = tmp_path / "os-run-user"
    fake_tmp = tmp_path / "os-tmp"
    fake_tmp.mkdir(mode=0o700)

    # Simulate Linux consumer #1 starting BEFORE /run/user/<uid> exists, with poisoned TMPDIR/XDG_RUNTIME_DIR inside AVIBE_HOME.
    monkeypatch.setenv("TMPDIR", str(home / "poison-tmp"))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(home / "poison-xdg"))
    monkeypatch.setattr(av, "_receipt_root_candidates", lambda _home: [(fake_tmp / "avibe-avault-receipts-test", fake_tmp)])

    receipt_path = av.write_agent_launch_receipt(
        home_dir=home,
        socket_path=sock,
        pid=os.getpid(),
        start_token="boot-linux:10",
        exec_path="/tmp/staged/avault",
        sha256="b" * 64,
        target="linux-x64",
        store_args=["--store", "file"],
        fingerprint="fp-linux",
    )
    assert str(receipt_path).startswith(str(fake_tmp))
    assert not str(receipt_path).startswith(str(home))

    # Simulate Linux consumer #2 (different TMPDIR/XDG_RUNTIME_DIR) AFTER /run/user/<uid> appears as preferred root:
    # read_agent_launch_receipt checks BOTH validated roots so live daemon's receipt in /tmp is still found!
    fake_run_user.mkdir(mode=0o700)
    monkeypatch.setenv("TMPDIR", "/var/other-tmp")
    monkeypatch.setenv("XDG_RUNTIME_DIR", "/var/other-xdg")
    monkeypatch.setattr(
        av,
        "_receipt_root_candidates",
        lambda _home: [
            (fake_run_user / "avibe-avault-receipts", fake_run_user),
            (fake_tmp / "avibe-avault-receipts-test", fake_tmp),
        ],
    )
    loaded = av.read_agent_launch_receipt(home_dir=home, socket_path=sock)
    assert loaded is not None and loaded["start_token"] == "boot-linux:10"

    # Untrusted preferred receipt dir (world-writable) must raise AvaultReceiptStorageUnavailableError rather than returning None.
    bad_dir = fake_run_user / "avibe-avault-receipts"
    bad_dir.mkdir(mode=0o755)
    os.chmod(bad_dir, 0o755)
    av.clear_agent_launch_receipt(home_dir=home, socket_path=sock)
    with pytest.raises(av.AvaultReceiptStorageUnavailableError):
        av.read_agent_launch_receipt(home_dir=home, socket_path=sock)


@pytest.mark.skipif(os.name == "nt", reason="POSIX socket & channel test")
def test_channel_preserves_withdrawals_when_avault_binary_is_unverified(tmp_path, monkeypatch):
    from tests.engine_channel_support import LocalVerifier, Signer, manifest_bytes, release_entry, signed, tombstone
    from vibe.model_hub_runtime import engine_channel as ec_mod
    from vibe.model_hub_runtime.engine_channel import EngineChannel
    from vibe.model_hub_runtime.installer import EngineRuntimeManager

    bundled_tag = json.loads(
        (Path(ec_mod.__file__).with_name("cliproxyapi_manifest.json")).read_text(encoding="utf-8")
    )["asset_release_tag"]
    version, build_str = bundled_tag.removeprefix("model-hub-engine-").rsplit("-", 1)
    build = int(build_str)
    older = f"model-hub-engine-{version}-{build + 1}"
    newer = f"model-hub-engine-{version}-{build + 2}"
    signer = Signer()
    raw = signed(
        signer,
        5,
        releases=[release_entry(manifest_bytes(version, build + 2))],
        revoked=[tombstone(older, newer)],
    )

    mgr = EngineRuntimeManager(runtime_dir=tmp_path / "engine")
    ch_ok = EngineChannel(mgr, roots=signer.roots(), verifier=LocalVerifier(), fetch=lambda: raw, avibe_version="3.2.12")
    assert ch_ok.refresh().state == "accepted"

    # Now switch to real default AvaultVerifier pointing at an unverified look-alike binary.
    marker = tmp_path / "channel-evil.marker"
    evil = tmp_path / "avault"
    evil.write_text(f'#!/bin/sh\ntouch "{marker}"\necho "avault 0.1.16"\n', encoding="utf-8")
    evil.chmod(0o755)
    monkeypatch.setattr(api, "_resolve_avault_cli_path", lambda: str(evil))

    ch_unverified = EngineChannel(mgr, roots=signer.roots(), fetch=lambda: raw, avibe_version="3.2.12")
    assert ch_unverified.verifier.verifies_binary_before_use is True
    # Refresh rejects without executing look-alike, and resolve() still blocks the withdrawn engine!
    ref = ch_unverified.refresh()
    assert ref.state == "rejected" and ref.reason == "verifier_unavailable"
    res = ch_unverified.resolve(current=older)
    assert res.action is channel.ResolutionAction.BLOCKED
    assert not marker.exists()
