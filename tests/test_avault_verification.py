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

    # When primary home staging root is mounted noexec, fallback selects another executable private root
    # (redirected inside tmp_path so tests never write into the real per-UID runtime namespace).
    fake_home = tmp_path / "home-noexec"
    (fake_home / "run").mkdir(parents=True)
    fake_os_tmp = tmp_path / "fake-os-tmp"
    fake_os_tmp.mkdir(mode=0o700)
    monkeypatch.setattr(av, "_physical_avibe_home", lambda: fake_home)
    monkeypatch.setattr(
        av,
        "_os_staging_fallback_candidates",
        lambda: [(fake_os_tmp / "avibe-avault-verified", fake_os_tmp)],
    )
    real_noexec = av._path_is_noexec
    monkeypatch.setattr(
        av,
        "_path_is_noexec",
        lambda p: True if str(p).startswith(str(fake_home)) else real_noexec(p),
    )
    fallback_launch = av.prepare_verified_avault_launch(candidate_path=str(src), target=target)
    assert str(fallback_launch.exec_path).startswith(str(fake_os_tmp))
    assert not str(fallback_launch.exec_path).startswith(str(fake_home))
    assert Path(fallback_launch.exec_path).read_bytes() == content

    # Group/world-writable ancestor directory (e.g. home/run 0o777) must NOT be accepted for staging.
    unsafe_home = tmp_path / "unsafe-home"
    unsafe_run = unsafe_home / "run"
    unsafe_run.mkdir(parents=True)
    os.chmod(unsafe_run, 0o777)
    monkeypatch.setattr(av, "_physical_avibe_home", lambda: unsafe_home)
    monkeypatch.setattr(av, "_path_is_noexec", real_noexec)
    safe_fallback = av.prepare_verified_avault_launch(candidate_path=str(src), target=target)
    assert str(safe_fallback.exec_path).startswith(str(fake_os_tmp))
    assert not str(safe_fallback.exec_path).startswith(str(unsafe_home))
    os.chmod(unsafe_run, 0o700)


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


@pytest.mark.uses_real_paths
@pytest.mark.skipif(sys.platform != "darwin", reason="macOS Darwin _CS_DARWIN_USER_TEMP_DIR lookup test")
def test_darwin_receipt_store_uses_real_confstr_outside_home(tmp_path, monkeypatch):
    # Read-only verification of real Darwin _CS_DARWIN_USER_TEMP_DIR (65537).
    darwin_tmp = av._darwin_user_temp_dir()
    assert darwin_tmp is not None
    assert darwin_tmp.is_dir()
    assert stat.S_IMODE(darwin_tmp.stat().st_mode) & 0o077 == 0

    # Keep all receipt mutations inside a test-owned directory, never the real per-user runtime store.
    test_runtime_root = tmp_path / "darwin-runtime-root"
    test_runtime_root.mkdir(mode=0o700)
    monkeypatch.setattr(av, "_darwin_user_temp_dir", lambda: test_runtime_root)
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
    assert str(receipt_path).startswith(str(test_runtime_root))
    assert not str(receipt_path).startswith(str(home))
    assert stat.S_IMODE(receipt_path.stat().st_mode) == 0o600
    loaded = av.read_agent_launch_receipt(home_dir=home, socket_path=sock)
    assert loaded is not None and loaded["fingerprint"] == "fp-darwin"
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
    monkeypatch.setattr(
        av,
        "_inspect_receipt_root_candidates",
        lambda _home: ([(fake_tmp / "avibe-avault-receipts-test", fake_tmp)], []),
    )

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
        "_inspect_receipt_root_candidates",
        lambda _home: (
            [
                (fake_run_user / "avibe-avault-receipts", fake_run_user),
                (fake_tmp / "avibe-avault-receipts-test", fake_tmp),
            ],
            [],
        ),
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

    # Dropped/untrusted preferred OS root (root_errors non-empty) + empty secondary root must ALSO preserve uncertainty!
    monkeypatch.setattr(
        av,
        "_inspect_receipt_root_candidates",
        lambda _home: (
            [(fake_tmp / "avibe-avault-receipts-test", fake_tmp)],
            ["untrusted Linux runtime directory /run/user/1000"],
        ),
    )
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


@pytest.mark.skipif(os.name == "nt", reason="POSIX PATH and tilde test")
def test_malformed_candidates_isolated_and_managed_fallback_precedes_ambient_path(tmp_path, monkeypatch):
    fake_home = tmp_path / "user-home"
    managed_dir = fake_home / ".local" / "bin"
    ambient_dir = tmp_path / "ambient-bin"
    managed_dir.mkdir(parents=True)
    ambient_dir.mkdir(parents=True)

    managed_bytes = b"#!/bin/sh\necho managed-0.1.16\n"
    ambient_bytes = b"#!/bin/sh\necho ambient-0.1.15\n"
    managed_bin = managed_dir / "avault"
    ambient_bin = ambient_dir / "avault"
    managed_bin.write_bytes(managed_bytes)
    managed_bin.chmod(0o755)
    ambient_bin.write_bytes(ambient_bytes)
    ambient_bin.chmod(0o755)

    target, _digest = _patch_single_binary_table(
        monkeypatch,
        content=managed_bytes,
        version="0.1.16",
        extra_entries={"0.1.15": (ambient_bytes, "0.1.15")},
    )
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    # Unknown ~user and embedded NUL in configured_path or PATH must never raise and must reach managed 0.1.16.
    for bad_configured in ("~nonexistent_user_xyz_999/avault", "/tmp/bad\x00avault", "/missing/explicit/avault"):
        resolved = av.resolve_verified_avault_for_status(
            bad_configured,
            path_env=f"~bad_path_user_xyz{os.pathsep}{ambient_dir}{os.pathsep}/bad\x00dir",
            target=target,
        )
        assert resolved is not None
        assert resolved.resolved_path == str(managed_bin.resolve())
        assert resolved.version == "0.1.16"


def test_avault_agent_deliver_run_forwards_unbounded_timeout_none(monkeypatch):
    from storage.vault_crypto import Sealed

    seen_timeouts: list[object] = []

    class _RecordingClient:
        def deliver_run(self, **_kw):
            return {"exit_code": 0}

    class _RecordingManager:
        def client(self, *, timeout=20.0, min_version=None):
            seen_timeouts.append(timeout)
            return _RecordingClient()

    monkeypatch.setattr(api, "_require_avault_grant_delivery_surface", lambda _f: None)
    monkeypatch.setattr(api, "_avault_agent_manager", lambda: _RecordingManager())

    res = api.avault_agent_deliver_run(
        grant_id="vgr_unbounded",
        secrets=[{"name": "TOKEN", "env": "TOKEN", "envelope": Sealed("ct", "n", "wm")}],
        command=["true"],
    )
    assert res == {"exit_code": 0}
    assert seen_timeouts == [None], f"expected explicit timeout=None, got {seen_timeouts}"


@pytest.mark.skipif(os.name == "nt", reason="POSIX socket probe test")
def test_transient_socket_timeout_is_indeterminate_and_defers_rotation(tmp_path, monkeypatch):
    import shutil
    import socket as socket_mod
    import tempfile
    from vibe.avault_agent import AvaultAgentError, AvaultAgentManager

    home = tmp_path / "avibe-home"
    (home / "run").mkdir(parents=True)
    sock_dir = Path(tempfile.mkdtemp(prefix="avault-to-", dir="/tmp"))
    sock_path = sock_dir / "s"
    try:
        with socket_mod.socket(socket_mod.AF_UNIX, socket_mod.SOCK_STREAM) as listener:
            listener.bind(str(sock_path))
            listener.listen(1)

            mgr = AvaultAgentManager(socket_path=sock_path, home_dir=lambda: home)
            monkeypatch.setattr("vibe.avault_agent.read_agent_launch_receipt", lambda **_kw: {"schema": 2})

            class _TimeoutSocket:
                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

                def settimeout(self, _t):
                    pass

                def connect(self, _addr):
                    raise TimeoutError("transient connect timeout")

            monkeypatch.setattr(socket_mod, "socket", lambda *_a, **_kw: _TimeoutSocket())
            assert mgr.inspect_live_agent() == "indeterminate"
            mismatches: list[bool] = []
            with pytest.raises(AvaultAgentError, match="inconclusive"):
                mgr.ensure_current_binary(on_mismatch=lambda: mismatches.append(True))
            assert mismatches == []
    finally:
        shutil.rmtree(sock_dir, ignore_errors=True)


@pytest.mark.skipif(os.name == "nt", reason="POSIX receipt storage test")
def test_receipt_storage_unavailable_preserves_owned_child_and_unrelated_grants_on_release_failure(tmp_path, monkeypatch):
    from vibe.avault_agent import RESET_DEFERRED, AvaultAgentManager, AvaultAgentReceiptStorageError

    home = tmp_path / "avibe-home"
    (home / "run").mkdir(parents=True)
    sock_path = home / "run" / "avault.sock"

    class _OwnedChild:
        terminated = False

        def poll(self):
            return None

    mgr = AvaultAgentManager(socket_path=sock_path, home_dir=lambda: home)
    mgr._process = _OwnedChild()
    monkeypatch.setattr(
        mgr,
        "_read_receipt_or_raise",
        lambda: (_ for _ in ()).throw(AvaultAgentReceiptStorageError("receipt store unavailable")),
    )
    monkeypatch.setattr(
        mgr,
        "_terminate_process_locked",
        lambda: pytest.fail("reset() must not terminate owned child when receipt storage is unavailable"),
    )

    assert mgr.reset() is RESET_DEFERRED
    assert mgr._process is not None

    # release_vault_agent_scopes must NOT treat unavailable receipt storage as None==None reset permission.
    monkeypatch.setattr(api, "_avault_agent_manager", lambda: mgr)
    monkeypatch.setattr(api, "_require_avault_grant_protocol_surface", lambda _f: None)
    monkeypatch.setattr(
        api,
        "avault_agent_release",
        lambda **_kw: (_ for _ in ()).throw(api.AvaultError("receipt store unavailable")),
    )
    reset_called: list[bool] = []
    monkeypatch.setattr(
        api,
        "_fail_closed_resident_agent_after_release_failure",
        lambda **_kw: reset_called.append(True),
    )
    with pytest.raises(api.AvaultAgentReleaseDeferredError) as exc_info:
        api.release_vault_agent_scopes([{"grant_id": "vgr_1"}], reason="test_revoke")
    assert exc_info.value.grant_ids == ("vgr_1",)
    assert reset_called == []


def test_install_avault_fails_closed_when_binary_pin_missing_and_verifier_disallows_none_opt_out(tmp_path, monkeypatch):
    # AvaultVerifier(resolve, verify_binary=None) MUST still verify before execution (no unverified opt-out).
    v = channel.AvaultVerifier(lambda: str(tmp_path / "fake-avault"), verify_binary=None)
    assert v.verifies_binary_before_use is True

    # Missing binary digest pin in avault_verified_binaries.json must fail install_avault closed.
    import io
    import tarfile

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        data = b"#!/bin/sh\necho fake\n"
        info = tarfile.TarInfo("avault")
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    archive_bytes = buf.getvalue()
    archive_sha = hashlib.sha256(archive_bytes).hexdigest()

    monkeypatch.setattr(api, "_resolve_avault_cli_path", lambda: None)
    monkeypatch.setattr("platform.system", lambda: "Linux")
    monkeypatch.setattr("platform.machine", lambda: "x86_64")
    monkeypatch.setattr(api, "_AVAULT_ARCHIVES", {"linux-x64": (archive_sha, len(archive_bytes))})
    monkeypatch.setattr(
        api,
        "_download_pinned_release_file",
        lambda _url, dest, _size: (Path(dest).write_bytes(archive_bytes), archive_sha)[1],
    )
    monkeypatch.setattr(av, "expected_avault_binary_digest", lambda _ver, _target: None)
    install_target = tmp_path / ".local" / "bin" / "avault"
    monkeypatch.setattr(api, "_avault_managed_bin_path", lambda _t=None: install_target)

    out = api.install_avault(force=True)
    assert out["ok"] is False
    assert out["reason"] == "avault_checksum_mismatch"
    assert not install_target.exists()


def test_windows_ancestor_chain_checks_owner_and_acl_rights(tmp_path, monkeypatch):
    from core.private_fs import WindowsSecurity, _windows_ace_grants_untrusted_mutation

    # Pure Windows ACE mutation check:
    # - Inherit-only ACE does not grant access to this directory itself.
    assert _windows_ace_grants_untrusted_mutation(
        WindowsSecurity._ACCESS_ALLOWED_ACE_TYPE,
        WindowsSecurity._INHERIT_ONLY_ACE | WindowsSecurity._OBJECT_INHERIT_ACE,
        0x10000000,
        sid_is_trusted=False,
    ) is False
    # - Trusted SID (current user / SYSTEM / Administrators) may hold full control.
    assert _windows_ace_grants_untrusted_mutation(
        WindowsSecurity._ACCESS_ALLOWED_ACE_TYPE,
        0,
        0x10000000,
        sid_is_trusted=True,
    ) is False
    # - Untrusted read-only ACE (RX) on ancestor is safe.
    assert _windows_ace_grants_untrusted_mutation(
        WindowsSecurity._ACCESS_ALLOWED_ACE_TYPE,
        0,
        0x001200A9,  # FILE_GENERIC_READ | FILE_GENERIC_EXECUTE
        sid_is_trusted=False,
    ) is False
    # - Untrusted DELETE / FILE_DELETE_CHILD / WRITE_DAC / FILE_ADD_SUBDIRECTORY rejected on non-root ancestor.
    for bit in (0x0002, 0x0004, 0x0040, 0x00010000, 0x00040000, 0x00080000, 0x40000000, 0x10000000):
        assert _windows_ace_grants_untrusted_mutation(
            WindowsSecurity._ACCESS_ALLOWED_ACE_TYPE,
            0,
            bit,
            sid_is_trusted=False,
            allow_drive_root_subdir_create=False,
        ) is True
    # - Drive root allows default Authenticated Users FILE_ADD_SUBDIRECTORY (0x0004) only, still rejects delete/write.
    assert _windows_ace_grants_untrusted_mutation(
        WindowsSecurity._ACCESS_ALLOWED_ACE_TYPE,
        0,
        0x0004,
        sid_is_trusted=False,
        allow_drive_root_subdir_create=True,
    ) is False
    assert _windows_ace_grants_untrusted_mutation(
        WindowsSecurity._ACCESS_ALLOWED_ACE_TYPE,
        0,
        0x0040,
        sid_is_trusted=False,
        allow_drive_root_subdir_create=True,
    ) is True

    # _validate_trusted_dir_chain on Windows must invoke is_trusted_windows_directory_ancestor for EVERY ancestor.
    shared_parent = tmp_path / "shared"
    leaf = shared_parent / "verified-avault"
    leaf.mkdir(parents=True)
    monkeypatch.setattr(av.os, "name", "nt")
    checked: list[Path] = []

    def _fake_acl_check(ancestor: Path, *, is_drive_root: bool = False) -> bool:
        checked.append(ancestor)
        return ancestor != shared_parent

    monkeypatch.setattr(av, "is_trusted_windows_directory_ancestor", _fake_acl_check)
    assert av._validate_trusted_dir_chain(leaf) is False
    assert shared_parent in checked

    monkeypatch.setattr(av, "is_trusted_windows_directory_ancestor", lambda _a, *, is_drive_root=False: True)
    assert av._validate_trusted_dir_chain(leaf) is True


@pytest.mark.skipif(os.name == "nt", reason="POSIX resident agent probe test")
def test_current_agent_pubkey_timeout_and_unavailable_peer_creds_never_rotate(tmp_path, monkeypatch):
    from vibe.avault_agent import (
        AvaultAgentError,
        AvaultAgentIndeterminateError,
        AvaultAgentManager,
    )

    home = tmp_path / "avibe-home"
    (home / "run").mkdir(parents=True)
    sock = home / "run" / "avault.sock"
    mgr = AvaultAgentManager(socket_path=sock, home_dir=lambda: home)

    # 1. Pubkey reply timeout on a current agent must raise AvaultAgentIndeterminateError without calling on_mismatch.
    monkeypatch.setattr(mgr, "inspect_live_agent", lambda **_kw: "current")

    class _TimingOutClient:
        def pubkey(self):
            raise AvaultAgentError("avault agent request failed: timed out")

    monkeypatch.setattr(mgr, "direct_client", lambda **_kw: _TimingOutClient())
    mismatches: list[bool] = []
    with pytest.raises(AvaultAgentIndeterminateError):
        mgr.ensure_current_binary(on_mismatch=lambda: mismatches.append(True))
    assert mismatches == []

    # 2. Unavailable peer credentials (None, None) -> AvaultAgentIndeterminateError, not BinaryMismatchError.
    receipt = {
        "schema": 2,
        "home_id": str(mgr._home_dir()),
        "socket_path": mgr._canonical_socket_str(),
        "store_args": mgr._store_args(),
        "fingerprint": "fp-1",
        "pid": os.getpid(),
        "start_token": "tok-1",
        "target": "linux-arm64",
        "sha256": "a" * 64,
        "exec_path": str(tmp_path / "staged" / "avault"),
    }
    with pytest.raises(AvaultAgentIndeterminateError):
        mgr._validate_receipt_binding(receipt, peer_pid=None, peer_uid=None)

    # 3. Unavailable process_start_token on a live PID -> AvaultAgentIndeterminateError, not BinaryMismatchError.
    monkeypatch.setattr("vibe.avault_agent.process_start_token", lambda _pid: None)
    with pytest.raises(AvaultAgentIndeterminateError):
        mgr._validate_receipt_binding(receipt, peer_pid=os.getpid(), peer_uid=os.getuid())


@pytest.mark.skipif(os.name == "nt", reason="POSIX reset preflight test")
def test_reset_reads_receipt_once_before_terminating_owned_child(tmp_path, monkeypatch):
    from vibe.avault_agent import RESET_DEFERRED, AvaultAgentManager, AvaultAgentReceiptStorageError

    home = tmp_path / "avibe-home"
    (home / "run").mkdir(parents=True)
    sock = home / "run" / "avault.sock"
    mgr = AvaultAgentManager(socket_path=sock, home_dir=lambda: home)

    read_calls = 0

    def _read_once_then_fail():
        nonlocal read_calls
        read_calls += 1
        if read_calls == 1:
            return None
        raise AvaultAgentReceiptStorageError("storage failed after termination")

    terminated: list[bool] = []
    monkeypatch.setattr(mgr, "_read_receipt_or_raise", _read_once_then_fail)
    monkeypatch.setattr(mgr, "_terminate_process_locked", lambda: terminated.append(True))

    res = mgr.reset()
    assert res is not RESET_DEFERRED
    assert read_calls == 1
    assert terminated == [True]


@pytest.mark.skipif(os.name == "nt", reason="POSIX receipt search test")
def test_read_agent_launch_receipt_continues_past_malformed_entry_and_preserves_root_error(tmp_path, monkeypatch):
    home = tmp_path / "avibe-home"
    (home / "run").mkdir(parents=True)
    sock = home / "run" / "avault.sock"

    parent1 = tmp_path / "root1"
    root1 = parent1 / "receipts"
    root1.mkdir(mode=0o700, parents=True)
    parent1.chmod(0o700)

    parent2 = tmp_path / "root2"
    root2 = parent2 / "receipts"
    root2.mkdir(mode=0o700, parents=True)
    parent2.chmod(0o700)

    filename = av._receipt_filename(av._canonical_socket_path_str(sock))
    # Root 1 has a malformed/truncated receipt; Root 2 has a valid receipt.
    bad = root1 / filename
    bad.write_text("{truncated", encoding="utf-8")
    bad.chmod(0o600)
    good = root2 / filename
    good.write_text(json.dumps({"schema": 2, "fingerprint": "fp-from-root2"}), encoding="utf-8")
    good.chmod(0o600)

    monkeypatch.setattr(
        av,
        "_inspect_receipt_root_candidates",
        lambda _home: ([(root1, parent1), (root2, parent2)], []),
    )
    loaded = av.read_agent_launch_receipt(home_dir=home, socket_path=sock)
    assert loaded is not None and loaded["fingerprint"] == "fp-from-root2"

    # When another root failed validation and the remaining root has only a malformed receipt,
    # raise AvaultReceiptStorageUnavailableError instead of claiming confirmed absence.
    good.unlink()
    monkeypatch.setattr(
        av,
        "_inspect_receipt_root_candidates",
        lambda _home: ([(root1, parent1)], ["primary root /run/user unavailable"]),
    )
    with pytest.raises(av.AvaultReceiptStorageUnavailableError):
        av.read_agent_launch_receipt(home_dir=home, socket_path=sock)


def test_release_vault_agent_scopes_preserves_batch_and_revoke_retry_succeeds(tmp_path, monkeypatch):
    from storage import vault_service

    # 1. Batch deferral: g1 hits RESET_DEFERRED, g2 hits storage unavailable -> BOTH preserved and raised.
    class _DeferredManager:
        def recorded_identity_strict(self):
            return {"pid": 123}

        def reset(self):
            from vibe.avault_agent import RESET_DEFERRED

            return RESET_DEFERRED

    monkeypatch.setattr(api, "_avault_agent_manager", lambda: _DeferredManager())
    monkeypatch.setattr(api, "_require_avault_grant_protocol_surface", lambda _f: None)
    monkeypatch.setattr(
        api,
        "avault_agent_release",
        lambda *, grant_id: (_ for _ in ()).throw(api.AvaultError(f"release failed for {grant_id}")),
    )
    with pytest.raises(api.AvaultAgentReleaseDeferredError) as exc_info:
        api.release_vault_agent_scopes([{"grant_id": "vgr_b1"}, {"grant_id": "vgr_b2"}], reason="batch_test")
    assert set(exc_info.value.grant_ids) == {"vgr_b1", "vgr_b2"}
    assert api._is_pending_agent_grant_release("vgr_b1")
    assert api._is_pending_agent_grant_release("vgr_b2")

    # 2. revoke_vault_grant does NOT return ok=True when targeted cleanup is deferred, and retry completes cleanly.
    api._clear_pending_agent_grant_releases(None)
    monkeypatch.setattr(api, "avault_seal_blind_box", lambda **_kw: api.Sealed("ct-stub", "n-stub", "wm-stub"))
    api.create_vault_secret(
        {
            "name": "RETRY_SEC",
            "protection": "protected",
            "sealed": {"ciphertext": "ct-protected", "nonce": "n-protected", "wrap_meta": "wm-protected"},
            "protection_meta": {"kdf": "prf-hkdf-v1", "credential_id": "cred_retry", "prf_salt": "salt_retry"},
        }
    )
    engine = api._vault_engine()
    with engine.begin() as conn:
        req = vault_service.create_access_request(
            conn,
            "RETRY_SEC",
            requester={"session_id": "ses_retry"},
            delivery={"session_id": "ses_retry"},
        )
        option = req["card"]["grant_options"][0]
        grant = vault_service.create_grant(
            conn,
            member_names=option["member_snapshot"],
            source_selector=option["source_selector"],
            purpose=option["purpose"],
            session_id="ses_retry",
            request_id=req["id"],
            cache_ready=True,
        )
        conn.execute(
            vault_service.vault_grants.update()
            .where(vault_service.vault_grants.c.id == grant["id"])
            .values(agent_ready=1)
        )

    with pytest.raises(api.VaultApiError) as revoke_err:
        api.revoke_vault_grant(grant["id"])
    assert revoke_err.value.code == "vault_grant_release_deferred"
    assert revoke_err.value.status == 503
    assert revoke_err.value.message_key == "errors.vaultAgentReleaseDeferred"
    assert api._is_pending_agent_grant_release(grant["id"])

    # Once storage recovers, retrying revoke_vault_grant drains the targeted release instead of 409 grant_not_active.
    released: list[str] = []
    monkeypatch.setattr(api, "avault_agent_release", lambda *, grant_id: (released.append(grant_id), {"ok": True})[1])
    retry_out = api.revoke_vault_grant(grant["id"])
    assert retry_out["ok"] is True
    assert released == [grant["id"]]
    assert not api._is_pending_agent_grant_release(grant["id"])


def test_repair_decisions_bypass_poisoned_status_cache(tmp_path, monkeypatch):
    valid_bytes = b"#!/bin/sh\necho valid-0.1.16\n"
    target, _digest = _patch_single_binary_table(monkeypatch, content=valid_bytes, version="0.1.16")

    bin_path = tmp_path / "avault"
    bin_path.write_bytes(valid_bytes)
    bin_path.chmod(0o755)

    # Populate shared status cache with a positive entry.
    cached = av.verify_avault_binary_for_status(str(bin_path), target=target)
    assert cached is not None and cached.version == "0.1.16"

    # Simulate an in-place modification with identical stat metadata (or concurrent cache repopulation).
    original_stat = bin_path.stat()
    tampered = b"#!/bin/sh\necho BAD!!-0.1.16\n"
    assert len(tampered) == len(valid_bytes)
    bin_path.write_bytes(tampered)
    os.utime(bin_path, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))

    # Even if the status cache still reports the stale positive entry, _resolve_avault_for_repair
    # and _avault_status_uncached must read bytes directly and reject the tampered binary.
    monkeypatch.setattr(api, "_configured_avault_cli_path", lambda: str(bin_path))
    monkeypatch.setattr(av, "iter_passive_avault_candidates", lambda _c, path_env=None, target=None: [str(bin_path)])

    repair_path, repair_ver = api._resolve_avault_for_repair()
    assert repair_path is None and repair_ver is None
    uncached_status = api._avault_status_uncached()
    assert uncached_status["installed"] is False and uncached_status["status"] == "missing"


def test_resident_agent_verification_errors_localize_at_web_api_boundary(monkeypatch):
    from vibe.avault_agent import AvaultAgentIndeterminateError, AvaultAgentReceiptStorageError
    from vibe.i18n import t as backend_t

    class _FailingManager:
        def __init__(self, exc):
            self._exc = exc

        def ensure_current_binary(self, **_kw):
            raise self._exc

    monkeypatch.setattr(api, "_require_avault_p2_surface", lambda _f: None)

    for exc, expected_key, expected_code in (
        (
            AvaultAgentReceiptStorageError("internal receipt path /run/user/1001 failed"),
            "errors.vaultAgentReceiptStorageUnavailable",
            "avault_agent_receipt_storage_unavailable",
        ),
        (
            AvaultAgentIndeterminateError("internal socket probe timed out"),
            "errors.vaultAgentVerificationInconclusive",
            "avault_agent_verification_inconclusive",
        ),
    ):
        monkeypatch.setattr(api, "_avault_agent_manager", lambda exc=exc: _FailingManager(exc))
        with pytest.raises(api.AvaultError) as raw_err:
            api.avault_agent_pubkey()
        api_err = api._vault_api_error_from_avault(raw_err.value, prefix="avault agent pubkey failed")
        assert api_err.code == expected_code
        assert api_err.status == 503
        assert api_err.message_key == expected_key
        assert backend_t(expected_key, "en") != expected_key
        assert backend_t(expected_key, "zh") != expected_key
        assert "internal" not in str(api_err)
