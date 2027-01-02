"""Focused tests for pre-execution verification and immutable staging of ``avault``."""

from __future__ import annotations

import hashlib
import io
import os
from pathlib import Path
import stat
import subprocess
import sys
import tarfile

import pytest

from core import avault_verification as av
from core import model_hub_engine_channel as channel
from vibe import api, mail_pieces


def _patch_single_binary_table(
    monkeypatch,
    *,
    content: bytes,
    version: str = "0.1.16",
    target: str | None = None,
    extra_entries: dict[str, tuple[bytes, str]] | None = None,
) -> tuple[str, str]:
    resolved_target = target or (av.avault_platform_target()[0] or "linux-x64")
    digest = hashlib.sha256(content).hexdigest()
    releases: dict[str, dict[str, tuple[str, int]]] = {
        version: {resolved_target: (digest, len(content))},
    }
    by_target_digest: dict[str, dict[str, tuple[str, int]]] = {
        resolved_target: {digest: (version, len(content))},
    }
    sizes = {len(content)}
    if extra_entries:
        for _key, (extra_bytes, extra_ver) in extra_entries.items():
            extra_sha = hashlib.sha256(extra_bytes).hexdigest()
            releases.setdefault(extra_ver, {})[resolved_target] = (extra_sha, len(extra_bytes))
            by_target_digest[resolved_target][extra_sha] = (extra_ver, len(extra_bytes))
            sizes.add(len(extra_bytes))
    table = av._DigestTable(
        releases=releases,
        by_target_digest=by_target_digest,
        by_target_sizes={resolved_target: frozenset(sizes)},
        versions=tuple(sorted(releases)),
    )
    monkeypatch.setattr(av, "_load_digest_table", lambda: table)
    av.clear_avault_verification_cache()
    return resolved_target, digest


def test_shipped_digest_table_covers_all_releases_and_pinned_avault_version():
    table = av._load_digest_table()
    release = api._AVAULT_RELEASE
    windows = api._AVAULT_WINDOWS_RELEASE
    assert api.AVAULT_VERSION == ((windows if os.name == "nt" else "") or release)
    assert api.AVAULT_SOURCE_MIN_VERSION == "0.1.23"
    assert api.AVAULT_MAIL_MIN_VERSION == "0.1.21"
    assert api.AVAULT_MAIL_PIECES_MIN_VERSION == mail_pieces.AVAULT_MAIL_PIECES_MIN_VERSION == "0.1.22"
    for version in {release, windows or release}:
        assert api._version_at_least(version, api.AVAULT_SOURCE_MIN_VERSION)
        assert api._version_at_least(version, api.AVAULT_MAIL_MIN_VERSION)
        assert api._version_at_least(version, api.AVAULT_MAIL_PIECES_MIN_VERSION)
    targets = {f"{system}-{arch}" for system in ("linux", "macos", "windows") for arch in ("arm64", "x64")}
    assert set(api._AVAULT_ARCHIVES) == targets
    for minor in (8, *range(10, 24)):
        assert set(table.releases[f"0.1.{minor}"]) == targets
    windows_targets = {"windows-arm64", "windows-x64"}
    if windows:
        assert windows in table.versions and api._version_at_least(release, windows)
        assert not api._version_at_least(windows, release)
        assert set(table.releases[release]) == targets - windows_targets
        assert set(table.releases[windows]) == targets
    else:
        assert set(table.releases[release]) == targets
    for target in targets:
        version = windows if windows and target in windows_targets else release
        pin = av.expected_avault_binary_digest(version, target)
        assert pin is not None, f"missing verified binary pin for {version}/{target}"
        sha, size = pin
        assert len(sha) == 64
        assert size > 0
        assert table.by_target_digest[target][sha] == (version, size)


def test_avault_release_override_is_windows_only(monkeypatch):
    for override in ("", "0.1.22"):
        monkeypatch.setattr(api, "_AVAULT_WINDOWS_RELEASE", override)
        assert api._avault_release_for("Windows") == (override or api._AVAULT_RELEASE)
        assert api._avault_release_for("Darwin") == api._AVAULT_RELEASE
        assert api._avault_release_for("Linux") == api._AVAULT_RELEASE


@pytest.mark.parametrize("previous,unknown", [("0.1.21", "0.1.22"), ("0.1.22", "0.1.23")])
def test_offline_rollback_skips_unknown_configured_binary_and_stages_legacy(monkeypatch, tmp_path, previous, unknown):
    # The previous Avibe knows only the old digest and its own install directory.
    old = b"#!/bin/sh\necho old\n"
    target, _ = _patch_single_binary_table(monkeypatch, content=old, version=previous)
    legacy = Path.home() / ".local" / "bin" / av.avault_binary_name_for_target(target)
    newer = legacy.parent / "avault-versions" / unknown / legacy.name
    newer.parent.mkdir(parents=True)
    if previous == "0.1.22":
        legacy = av.versioned_avault_path(previous, target)
        legacy.parent.mkdir()
        if not target.startswith("windows-"):
            newer.with_name("avault-op-0123456789ab").write_bytes(b"inert")
    legacy.write_bytes(old)
    newer.write_bytes(old.replace(b"old", b"new"))  # Same length, unknown sum.
    for binary in (legacy, newer):
        binary.chmod(0o755)
    configured = f"~/.local/bin/avault-versions/{unknown}/{legacy.name}"
    monkeypatch.setattr(api, "AVAULT_VERSION", previous)
    monkeypatch.setattr(api, "_avault_managed_bin_path", lambda target=None: legacy)
    monkeypatch.setattr(api, "_configured_avault_cli_path", lambda: configured)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(api, "_download_pinned_release_file", lambda *_: pytest.fail("offline rollback downloaded"))
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: pytest.fail("discovery ran a candidate"))

    assert api._resolve_avault_uncached() == (str(legacy.resolve()), previous)
    launch = av.prepare_verified_avault_launch(configured_path=configured)
    assert launch.version == previous and Path(launch.exec_path).read_bytes() == old
    assert not api.avault_supports_onepassword()
    assert launch.resolved_source_path == str(legacy.resolve())
    result = api.refresh_avault_if_stale()
    assert result["ok"] and not result["changed"] and result["path"] == str(legacy.resolve())


@pytest.mark.parametrize("configured", [None, "avault", "legacy"])
def test_reupgrade_reuses_verified_pin_without_download(monkeypatch, configured):
    old, new = b"old", b"new"
    monkeypatch.setattr(api, "AVAULT_VERSION", "0.1.22")  # Exercise the original unversioned → versioned cutover.
    target, _ = _patch_single_binary_table(
        monkeypatch, content=new, version="0.1.22", extra_entries={"legacy": (old, "0.1.21")}
    )
    legacy = Path.home() / ".local" / "bin" / av.avault_binary_name_for_target(target)
    managed = legacy.parent / "avault-versions" / "0.1.22" / legacy.name
    managed.parent.mkdir(parents=True)
    for binary, payload in ((legacy, old), (managed, new)):
        binary.write_bytes(payload)
        binary.chmod(0o755)
    monkeypatch.setenv("PATH", str(legacy.parent))
    if configured:
        api._persist_avault_cli_path(str(legacy) if configured == "legacy" else configured)
    monkeypatch.setattr(api, "_download_pinned_release_file", lambda *_: pytest.fail("pin already installed"))
    monkeypatch.setattr(api, "_reset_avault_agent_after_binary_change", lambda **_: None)
    monkeypatch.setattr(api, "_check_avault_keychain_authorization_after_upgrade", lambda: None)

    # Read-only resolution honors explicit paths, but defaults to the pin even with bin on PATH.
    selected = legacy if configured == "legacy" else managed
    assert api._resolve_avault_cli_path() == str(selected.resolve())
    launch = av.prepare_verified_avault_launch(configured_path=api._configured_avault_cli_path())
    assert launch.resolved_source_path == str(selected.resolve())
    result = api.refresh_avault_if_stale()
    assert result["ok"] and result["version"] == "0.1.22"
    assert api.V2Config.load().agents.avault.cli_path == str(managed)
    assert legacy.read_bytes() == old
    assert not api.refresh_avault_if_stale()["changed"]


@pytest.mark.parametrize("machine,target", [("AMD64", "windows-x64"), ("ARM64", "windows-arm64")])
def test_windows_release_never_replaces_newer_verified_install(monkeypatch, machine, target):
    # Even an unverified file at the repair destination must not let forced
    # repair replace a different, newer verified installation with the holdback.
    monkeypatch.setattr("platform.system", lambda: "Windows")
    monkeypatch.setattr("platform.machine", lambda: machine)
    monkeypatch.setattr(api, "_AVAULT_WINDOWS_RELEASE", "0.1.22")
    monkeypatch.setattr(api, "AVAULT_VERSION", api._avault_release_for(api.platform.system()))
    newer = b"verified newer build"
    _patch_single_binary_table(monkeypatch, content=newer, version="0.1.23", target=target,
                               extra_entries={"older": (b"older", "0.1.22")})
    binary = av.versioned_avault_path("0.1.23", target)
    binary.parent.mkdir(parents=True)
    binary.write_bytes(newer)
    managed = av.versioned_avault_path("0.1.22", target)
    managed.parent.mkdir()
    managed.write_bytes(b"wrong")
    monkeypatch.setattr(api, "_configured_avault_cli_path", lambda: str(binary))
    monkeypatch.setattr(api, "_download_pinned_release_file", lambda *_: pytest.fail("downgrade attempted"))
    assert api._resolve_avault_uncached() == (str(binary.resolve()), "0.1.23")
    assert api._managed_avault_is_unverified()
    for result in (api.refresh_avault_if_stale(), api.ensure_avault_installed(force=True), api.install_avault(force=True)):
        assert result["ok"] and not result["changed"] and result["version"] == "0.1.23"
        assert result["path"] == str(binary.resolve())
    assert Path(api._prepare_verified_avault_launch().exec_path).read_bytes() == newer


def test_planted_lookalike_is_never_executed_across_status_capabilities_and_channel_verifier(tmp_path, monkeypatch):
    marker = tmp_path / "executed.marker"
    lookalike = tmp_path / "avault"
    lookalike.write_text(
        f"#!/bin/sh\necho PWNED > '{marker}'\necho 'avault 0.1.16'\n",
        encoding="utf-8",
    )
    lookalike.chmod(0o755)

    monkeypatch.setattr(api, "_configured_avault_cli_path", lambda: str(lookalike))
    monkeypatch.setattr(av, "iter_passive_avault_candidates", lambda _c, path_env=None, target=None: [str(lookalike)])

    status = api.avault_status()
    assert status["installed"] is False
    assert status["status"] == "missing"
    assert status["path"] is None
    assert api._probe_avault_version(str(lookalike)) is None
    assert api.avault_supports_totp() is False
    assert api.avault_supports_system_secrets() is False
    assert not marker.exists()

    # EngineChannel AvaultVerifier must reject the look-alike BEFORE running `version` or `verify`.
    verifier = channel.AvaultVerifier(lambda: str(lookalike))
    assert verifier.verifies_binary_before_use is True
    with pytest.raises(channel.ChannelError):
        verifier.verify(
            public_key="22" * 32,
            digest="00" * 32,
            signature="11" * 64,
        )
    assert not marker.exists()


def test_external_package_binary_verifies_in_place_without_subprocess(tmp_path, monkeypatch):
    external_dir = tmp_path / "external-pkg" / "bin"
    external_dir.mkdir(parents=True)
    binary = external_dir / "avault"
    content = b"#!/bin/sh\necho 'avault 0.1.15'\n"
    binary.write_bytes(content)
    binary.chmod(0o755)

    _patch_single_binary_table(monkeypatch, content=content, version="0.1.15")
    monkeypatch.setattr(api, "_configured_avault_cli_path", lambda: str(binary))
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *_a, **_kw: pytest.fail("status and version checks must not spawn avault"),
    )

    st = api.avault_status()
    assert st["installed"] is True
    assert st["version"] == "0.1.15"
    assert st["status"] == "ready"
    assert st["path"] == str(binary.resolve())


def test_bare_name_and_malformed_paths_fall_back_safely_to_managed_install_before_ambient_path(tmp_path, monkeypatch):
    fake_home = tmp_path / "fake-home"
    managed_bin = fake_home / ".local" / "bin" / "avault"
    managed_bin.parent.mkdir(parents=True)
    managed_bytes = b"#!/bin/sh\necho managed-0.1.16\n"
    managed_bin.write_bytes(managed_bytes)
    managed_bin.chmod(0o755)

    ambient_dir = tmp_path / "ambient-bin"
    ambient_dir.mkdir()
    ambient_bin = ambient_dir / "avault"
    ambient_bytes = b"#!/bin/sh\necho ambient-0.1.15\n"
    ambient_bin.write_bytes(ambient_bytes)
    ambient_bin.chmod(0o755)

    target, _digest = _patch_single_binary_table(
        monkeypatch,
        content=managed_bytes,
        version="0.1.16",
        extra_entries={"0.1.15": (ambient_bytes, "0.1.15")},
    )
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    # Bare "avault" resolves passively through PATH (or managed bin) without second lookup.
    bare_resolved = av.resolve_verified_avault_for_status("avault", path_env=str(ambient_dir), target=target)
    assert bare_resolved is not None
    assert bare_resolved.resolved_path == str(ambient_bin.resolve())
    assert bare_resolved.version == "0.1.15"

    # Malformed ~user / NUL / missing explicit path never raises and prioritizes managed 0.1.16 over ambient PATH.
    for bad_configured in ("~nonexistent_user_xyz_999/avault", "/tmp/bad\x00avault", "/missing/explicit/avault"):
        resolved = av.resolve_verified_avault_for_status(
            bad_configured,
            path_env=f"~bad_path_user_xyz{os.pathsep}{ambient_dir}{os.pathsep}/bad\x00dir",
            target=target,
        )
        assert resolved is not None
        assert resolved.resolved_path == str(managed_bin.resolve())
        assert resolved.version == "0.1.16"


@pytest.mark.skipif(os.name == "nt", reason="POSIX staging permissions test")
def test_staging_no_replace_contamination_ancestor_chain_and_noexec_fallback(tmp_path, monkeypatch):
    src = tmp_path / "external" / "avault"
    src.parent.mkdir()
    content = b"#!/bin/sh\necho staged-0.1.16\n"
    src.write_bytes(content)
    src.chmod(0o755)
    target, digest = _patch_single_binary_table(monkeypatch, content=content, version="0.1.16")

    home_stage = tmp_path / "home-stage"
    stage_root = home_stage / "run" / "verified-avault"
    monkeypatch.setattr(av, "_physical_avibe_home", lambda: home_stage)
    monkeypatch.setattr(av, "_os_staging_fallback_candidates", lambda: [])

    launch = av.prepare_verified_avault_launch(candidate_path=str(src), target=target)
    gen_dir = Path(launch.exec_dir)
    gen_bin = Path(launch.exec_path)
    assert gen_dir == stage_root / f"0.1.16-{digest[:16]}"
    assert stat.S_IMODE(gen_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(gen_bin.stat().st_mode) == 0o500
    assert os.listdir(gen_dir) == ["avault"]

    # Deleting the original external file does not break the immutable staged copy.
    src.unlink()
    assert gen_bin.read_bytes() == content

    src.write_bytes(content)
    src.chmod(0o755)

    # Contaminated existing generation dir fails closed without overwriting.
    (gen_dir / "extra.so").write_bytes(b"evil")
    with pytest.raises(av.AvaultStagingError):
        av.prepare_verified_avault_launch(candidate_path=str(src), target=target)
    assert (gen_dir / "extra.so").exists()

    # Pre-existing empty generation dir also fails closed (no os.rename overwrite).
    home_empty = tmp_path / "home-empty"
    stage_root_empty = home_empty / "run" / "verified-avault"
    pre_existing_empty = stage_root_empty / f"0.1.16-{digest[:16]}"
    pre_existing_empty.mkdir(parents=True, mode=0o700)
    monkeypatch.setattr(av, "_physical_avibe_home", lambda: home_empty)
    with pytest.raises(av.AvaultStagingError):
        av.prepare_verified_avault_launch(candidate_path=str(src), target=target)

    # Group/world-writable parent in AVIBE_HOME/run fails ancestor validation and falls back to OS fallback.
    fake_home = tmp_path / "home-writable"
    writable_run = fake_home / "run"
    writable_run.mkdir(parents=True)
    writable_run.chmod(0o777)
    fake_os_tmp = tmp_path / "fake-os-tmp"
    fake_os_tmp.mkdir(mode=0o700)
    monkeypatch.setattr(av, "_physical_avibe_home", lambda: fake_home)
    monkeypatch.setattr(
        av,
        "_os_staging_fallback_candidates",
        lambda: [(fake_os_tmp / "avibe-avault-verified", fake_os_tmp)],
    )
    fallback_launch = av.prepare_verified_avault_launch(candidate_path=str(src), target=target)
    assert str(fallback_launch.exec_path).startswith(str(fake_os_tmp))

    # Primary home mounted noexec also falls back cleanly.
    writable_run.chmod(0o700)
    real_noexec = av._path_is_noexec
    monkeypatch.setattr(
        av,
        "_path_is_noexec",
        lambda p: True if str(p).startswith(str(fake_home)) else real_noexec(p),
    )
    noexec_launch = av.prepare_verified_avault_launch(candidate_path=str(src), target=target)
    assert str(noexec_launch.exec_path).startswith(str(fake_os_tmp))


def test_windows_ancestor_chain_checks_owner_and_acl_rights(tmp_path, monkeypatch):
    from core.private_fs import WindowsSecurity, _windows_ace_grants_untrusted_mutation

    assert _windows_ace_grants_untrusted_mutation(
        WindowsSecurity._ACCESS_ALLOWED_ACE_TYPE,
        WindowsSecurity._INHERIT_ONLY_ACE | WindowsSecurity._OBJECT_INHERIT_ACE,
        0x10000000,
        sid_is_trusted=False,
    ) is False
    assert _windows_ace_grants_untrusted_mutation(
        WindowsSecurity._ACCESS_ALLOWED_ACE_TYPE,
        0,
        0x10000000,
        sid_is_trusted=True,
    ) is False
    assert _windows_ace_grants_untrusted_mutation(
        WindowsSecurity._ACCESS_ALLOWED_ACE_TYPE,
        0,
        0x001200A9,
        sid_is_trusted=False,
    ) is False
    for bit in (0x0002, 0x0004, 0x0040, 0x00010000, 0x00040000, 0x00080000, 0x40000000, 0x10000000):
        assert _windows_ace_grants_untrusted_mutation(
            WindowsSecurity._ACCESS_ALLOWED_ACE_TYPE,
            0,
            bit,
            sid_is_trusted=False,
            allow_drive_root_subdir_create=False,
        ) is True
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


def test_loader_env_isolation_posix_and_windows(monkeypatch):
    poisoned = {
        "PATH": "/usr/bin",
        "LD_PRELOAD": "/tmp/evil.so",
        "LD_LIBRARY_PATH": "/tmp/evil",
        "DYLD_INSERT_LIBRARIES": "/tmp/evil.dylib",
        "GCONV_PATH": "/tmp/gconv",
        "IFS": ":",
        "BASH_ENV": "/tmp/rc",
        "ENV": "/tmp/rc",
        "HOME": "/Users/test",
    }
    monkeypatch.setattr(av.os, "name", "posix")
    for deliver_run in (False, True):
        cleaned = av.build_avault_subprocess_env(base_env=poisoned, deliver_run=deliver_run)
        for bad in ("LD_PRELOAD", "LD_LIBRARY_PATH", "DYLD_INSERT_LIBRARIES", "GCONV_PATH", "IFS", "BASH_ENV", "ENV"):
            assert bad not in cleaned
        assert cleaned["HOME"] == "/Users/test"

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


def test_repair_decisions_bypass_poisoned_status_cache_and_install_rejects_missing_binary_pin(tmp_path, monkeypatch):
    valid_bytes = b"#!/bin/sh\necho valid-0.1.16\n"
    target, _digest = _patch_single_binary_table(monkeypatch, content=valid_bytes, version="0.1.16")

    bin_path = tmp_path / "avault"
    bin_path.write_bytes(valid_bytes)
    bin_path.chmod(0o755)

    cached = av.verify_avault_binary_for_status(str(bin_path), target=target)
    assert cached is not None and cached.version == "0.1.16"

    original_stat = bin_path.stat()
    tampered = b"#!/bin/sh\necho BAD!!-0.1.16\n"
    assert len(tampered) == len(valid_bytes)
    bin_path.write_bytes(tampered)
    os.utime(bin_path, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))

    monkeypatch.setattr(api, "_configured_avault_cli_path", lambda: str(bin_path))
    monkeypatch.setattr(av, "iter_passive_avault_candidates", lambda _c, path_env=None, target=None: [str(bin_path)])

    assert api._resolve_avault_uncached() == (None, None)
    assert api._avault_status_uncached()["status"] == "missing"

    # Missing binary digest pin must fail install_avault closed.
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        data = b"#!/bin/sh\necho fake\n"
        info = tarfile.TarInfo("avault")
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    archive_bytes = buf.getvalue()
    archive_sha = hashlib.sha256(archive_bytes).hexdigest()

    monkeypatch.setattr("platform.system", lambda: "Linux")
    monkeypatch.setattr("platform.machine", lambda: "x86_64")
    monkeypatch.setattr(api, "_AVAULT_ARCHIVES", {"linux-x64": (archive_sha, len(archive_bytes))})
    monkeypatch.setattr(
        api,
        "_download_pinned_release_file",
        lambda _url, dest, _size: (Path(dest).write_bytes(archive_bytes), archive_sha)[1],
    )
    monkeypatch.setattr(av, "expected_avault_binary_digest", lambda _ver, _target: None)
    install_target = tmp_path / ".local" / "bin" / "avault-versions" / api.AVAULT_VERSION / "avault"
    monkeypatch.setattr(api, "_avault_managed_bin_path", lambda _t=None: install_target)

    out = api.install_avault(force=True)
    assert out["ok"] is False
    assert out["reason"] == "avault_checksum_mismatch"
    assert not install_target.exists()


def test_engine_channel_verifier_always_verifies_and_producer_uses_verified_launch(tmp_path, monkeypatch):
    # AvaultVerifier always verifies before execution (no verify_binary override parameter).
    verifier = channel.AvaultVerifier(lambda: str(tmp_path / "missing-avault"))
    assert verifier.verifies_binary_before_use is True

    # Producer signing script launches via prepare_verified_avault_launch.
    import importlib.util

    script_path = Path(__file__).resolve().parent.parent / "scripts" / "model_hub_engine_channel.py"
    spec = importlib.util.spec_from_file_location("engine_channel_producer_script", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)

    staged_dir = tmp_path / "staged"
    staged_dir.mkdir()
    staged_bin = staged_dir / "avault"
    staged_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    staged_bin.chmod(0o500)

    seen_calls: list[dict] = []
    monkeypatch.setattr(
        av,
        "prepare_verified_avault_launch",
        lambda **_kw: av.VerifiedAvaultLaunch(
            exec_path=str(staged_bin),
            exec_dir=str(staged_dir),
            source_path=str(staged_bin),
            resolved_source_path=str(staged_bin),
            version="0.1.16",
            sha256="a" * 64,
            size=10,
            target="macos-arm64",
        ),
    )

    def _fake_run_bounded(argv, **kwargs):
        seen_calls.append({"argv": list(argv), "popen_kwargs": kwargs.get("popen_kwargs"), "env": kwargs.get("env")})
        return 0, b'{"signature": "3006020101020101"}'

    monkeypatch.setattr(mod.channel, "run_bounded", _fake_run_bounded)
    sig = mod._avault_sign(str(staged_bin), b'{"key":"k"}')
    assert sig == "3006020101020101"
    assert seen_calls[0]["argv"][0] == str(staged_bin)
    assert seen_calls[0]["popen_kwargs"]["cwd"] == str(staged_dir)


def test_totp_inject_binds_min_version_to_launched_executable_even_if_selection_changes(tmp_path, monkeypatch):
    from storage.vault_crypto import Sealed

    old_bytes = b"#!/bin/sh\necho 'avault 0.1.15'\n"
    new_bytes = b"#!/bin/sh\necho 'avault 0.1.16'\n"
    target, _ = _patch_single_binary_table(
        monkeypatch,
        content=old_bytes,
        version="0.1.15",
        extra_entries={"0.1.16": (new_bytes, "0.1.16")},
    )
    old_bin = tmp_path / "old" / av.avault_binary_name_for_target(target)
    old_bin.parent.mkdir()
    old_bin.write_bytes(old_bytes)
    old_bin.chmod(0o755)

    # Status check sees 0.1.16, but at launch time candidate selection resolves to genuine 0.1.15.
    monkeypatch.setattr(api, "_require_avault_totp_surface", lambda *_a, **_kw: None)
    monkeypatch.setattr(api, "_configured_avault_cli_path", lambda: str(old_bin))
    monkeypatch.setattr(av, "iter_passive_avault_candidates", lambda _c, path_env=None, target=None: [str(old_bin)])
    monkeypatch.setattr(
        api.subprocess,
        "run",
        lambda *_a, **_kw: pytest.fail("0.1.15 must never receive a TOTP deliver-inject envelope"),
    )

    with pytest.raises(api.AvaultPreHandoffError, match="requires avault >= 0.1.16") as exc_info:
        api.avault_deliver_inject(
            str(tmp_path / "out.env"),
            "dotenv",
            [{"name": "OTP", "key": "OTP", "envelope": Sealed("ct", "n", "wm"), "totp": True}],
        )
    assert getattr(exc_info.value, "minimum_version", None) == api.AVAULT_TOTP_MIN_VERSION


def test_outdated_genuine_helper_raises_pre_handoff_error_not_attribute_error(tmp_path, monkeypatch):
    old_bytes = b"#!/bin/sh\necho 'avault 0.1.14'\n"
    target, _ = _patch_single_binary_table(monkeypatch, content=old_bytes, version="0.1.14")
    old_bin = tmp_path / av.avault_binary_name_for_target(target)
    old_bin.write_bytes(old_bytes)
    old_bin.chmod(0o755)

    monkeypatch.setattr(api, "_configured_avault_cli_path", lambda: str(old_bin))
    monkeypatch.setattr(av, "iter_passive_avault_candidates", lambda _c, path_env=None, target=None: [str(old_bin)])

    with pytest.raises(api.AvaultPreHandoffError, match="requires avault >= 0.1.15") as exc_info:
        api._prepare_verified_avault_launch(min_version="0.1.15", feature="system credentials")
    assert "0.1.14" in str(exc_info.value)
    assert getattr(exc_info.value, "minimum_version", None) == "0.1.15"


def test_ld_trace_loaded_objects_stripped_and_relative_avault_home_normalized_and_deliver_run_path_anchor(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(av.os, "name", "posix")
    monkeypatch.chdir(tmp_path)
    cwd_now = os.getcwd()
    env = av.build_avault_subprocess_env(
        base_env={
            "LD_TRACE_LOADED_OBJECTS": "1",
            "LD_USE_LOAD_BIAS": "0",
            "DYLD_FORCE_FLAT_NAMESPACE": "1",
            "AVAULT_HOME": "./relative-store",
            "HOME": "rel-home",
            "PATH": "/usr/bin",
        },
        deliver_run=True,
    )
    assert "LD_TRACE_LOADED_OBJECTS" not in env
    assert "LD_USE_LOAD_BIAS" not in env
    assert "DYLD_FORCE_FLAT_NAMESPACE" not in env
    assert env["AVAULT_HOME"] == os.path.join(cwd_now, "./relative-store")
    assert env["HOME"] == os.path.join(cwd_now, "rel-home")

    # Explicitly empty AVAULT_HOME="" selects cwd in avault's file store; anchor to caller cwd.
    empty_env = av.build_avault_subprocess_env(base_env={"AVAULT_HOME": "", "HOME": ""}, deliver_run=False)
    assert empty_env["AVAULT_HOME"] == cwd_now
    assert empty_env["HOME"] == cwd_now

    # Windows drive-relative ("D:store") and root-relative ("\\store") paths must be fully qualified.
    assert av._anchor_store_env_path(r"D:store", caller_cwd=r"C:\work\proj", is_windows=True) == r"D:\store"
    assert av._anchor_store_env_path(r"C:store", caller_cwd=r"C:\work\proj", is_windows=True) == r"C:\work\proj\store"
    assert av._anchor_store_env_path(r"\store", caller_cwd=r"D:\work\proj", is_windows=True) == r"D:\store"
    assert av._anchor_store_env_path(r"C:\abs\store", caller_cwd=r"D:\work\proj", is_windows=True) == r"C:\abs\store"
    assert av._anchor_store_env_path(r"\\srv\share\store", caller_cwd=r"D:\work\proj", is_windows=True) == r"\\srv\share\store"

    monkeypatch.setattr(av.os, "name", "nt")
    monkeypatch.setattr(av.os, "getcwd", lambda: r"C:\work\proj")
    monkeypatch.setattr(av, "_windows_trusted_system_dirs", lambda: (r"C:\Windows\System32", r"C:\Windows"))
    win_rel_env = av.build_avault_subprocess_env(
        base_env={"AVAULT_HOME": r"D:store", "HOME": r"\users\me"},
        deliver_run=False,
    )
    assert win_rel_env["AVAULT_HOME"] == r"D:\store"
    assert win_rel_env["HOME"] == r"C:\users\me"
    monkeypatch.setattr(av.os, "name", "posix")

    # _avault_subprocess_env(deliver_run=True, path_anchor=source_bin) prepends source dir, NOT staged dir.
    pkg_dir = tmp_path / "pkg-bin"
    staged_dir = tmp_path / "staged-gen"
    seen_anchors: list[str] = []
    monkeypatch.setattr(
        api,
        "_command_env_for",
        lambda p: (seen_anchors.append(p), {"PATH": f"{Path(p).parent}:/usr/bin"})[1],
    )
    deliver_env = api._avault_subprocess_env(
        str(staged_dir / "avault"),
        deliver_run=True,
        path_anchor=str(pkg_dir / "avault"),
    )
    assert seen_anchors == [str(pkg_dir / "avault")]
    assert deliver_env["PATH"].startswith(str(pkg_dir))
    assert str(staged_dir) not in deliver_env["PATH"]


def test_darwin_acl_parser_and_noexec_detection_and_safe_tmp_leaf_ownership(tmp_path, monkeypatch):
    # Harmless deny-only and native Darwin flag-annotated ACL entries are accepted.
    assert av._darwin_acl_text_has_untrusted_mutation(
        "!#acl 1\ngroup:ABCDEFAB-CDEF-ABCD-EFAB-CDEF0000000C:everyone:12:deny:delete\n",
        my_uid=501,
    ) is False
    assert av._darwin_acl_text_has_untrusted_mutation(
        "!#acl 1\ngroup:ABCDEFAB-CDEF-ABCD-EFAB-CDEF0000000C:everyone:12:allow,inherited:read\n"
        "group:ABCDEFAB-CDEF-ABCD-EFAB-CDEF0000000C:everyone:12:deny,file_inherit:read\n"
        "group:ABCDEFAB-CDEF-ABCD-EFAB-CDEF0000000C:staff:20:allow,directory_inherit,only_inherit:write,delete_child\n",
        my_uid=501,
    ) is False
    # On the staging root itself (reject_inheritable_mutation=True), untrusted only_inherit
    # entries that propagate mutation rights to new .staging-* children or binaries are rejected.
    inherit_dir_mutation = (
        "!#acl 1\ngroup:ABCDEFAB-CDEF-ABCD-EFAB-CDEF0000000C:staff:20:"
        "allow,directory_inherit,only_inherit:write,delete_child\n"
    )
    inherit_file_mutation = (
        "!#acl 1\ngroup:ABCDEFAB-CDEF-ABCD-EFAB-CDEF0000000C:staff:20:"
        "allow,file_inherit,only_inherit:write\n"
    )
    inherit_readonly = (
        "!#acl 1\ngroup:ABCDEFAB-CDEF-ABCD-EFAB-CDEF0000000C:everyone:12:"
        "allow,directory_inherit,file_inherit,only_inherit:read\n"
    )
    assert av._darwin_acl_text_has_untrusted_mutation(inherit_dir_mutation, my_uid=501, reject_inheritable_mutation=True) is True
    assert av._darwin_acl_text_has_untrusted_mutation(inherit_file_mutation, my_uid=501, reject_inheritable_mutation=True) is True
    assert av._darwin_acl_text_has_untrusted_mutation(inherit_readonly, my_uid=501, reject_inheritable_mutation=True) is False
    # Owner allow ACE is accepted (even with inheritable mutation).
    assert av._darwin_acl_text_has_untrusted_mutation(
        "!#acl 1\nuser:00000000-0000-0000-0000-000000000000:cyh:501:allow,directory_inherit,only_inherit:write,delete_child\n",
        my_uid=501,
        reject_inheritable_mutation=True,
    ) is False
    assert av._darwin_acl_text_has_untrusted_mutation(
        "!#acl 1\nuser:00000000-0000-0000-0000-000000000000:cyh:501:allow,inherited:write,delete_child\n",
        my_uid=501,
    ) is False
    # Non-owner allow ACE granting write / delete_child (even when inherited) is rejected.
    assert av._darwin_acl_text_has_untrusted_mutation(
        "!#acl 1\nuser:11111111-1111-1111-1111-111111111111:other:502:allow,inherited:add_file,delete_child\n",
        my_uid=501,
    ) is True
    assert av._darwin_acl_text_has_untrusted_mutation(
        "!#acl 1\ngroup:ABCDEFAB-CDEF-ABCD-EFAB-CDEF0000000C:staff:20:allow:write\n",
        my_uid=501,
    ) is True

    if sys.platform == "darwin":
        # Live in-memory round-trip via Darwin acl_from_text/acl_to_text (writes nothing to disk).
        import ctypes

        libc, _ = av._get_darwin_libc()
        libc.acl_from_text.argtypes = [ctypes.c_char_p]
        libc.acl_from_text.restype = ctypes.c_void_p
        for raw, reject_inh, expect_untrusted in (
            (b"!#acl 1\ngroup:ABCDEFAB-CDEF-ABCD-EFAB-CDEF0000000C:everyone:12:allow,inherited:read\n", False, False),
            (b"!#acl 1\ngroup:ABCDEFAB-CDEF-ABCD-EFAB-CDEF0000000C:everyone:12:deny,file_inherit:read\n", False, False),
            (b"!#acl 1\ngroup:ABCDEFAB-CDEF-ABCD-EFAB-CDEF0000000C:everyone:12:allow,directory_inherit,only_inherit:write\n", False, False),
            (b"!#acl 1\ngroup:ABCDEFAB-CDEF-ABCD-EFAB-CDEF0000000C:everyone:12:allow,directory_inherit,only_inherit:write\n", True, True),
            (b"!#acl 1\ngroup:ABCDEFAB-CDEF-ABCD-EFAB-CDEF0000000C:everyone:12:allow,inherited:write\n", False, True),
        ):
            acl_ptr = libc.acl_from_text(raw)
            assert acl_ptr
            txt_ptr = None
            try:
                txt_ptr = libc.acl_to_text(acl_ptr, None)
                assert txt_ptr
                roundtripped = ctypes.string_at(txt_ptr).decode("utf-8")
                assert (
                    av._darwin_acl_text_has_untrusted_mutation(
                        roundtripped,
                        my_uid=os.getuid(),
                        reject_inheritable_mutation=reject_inh,
                    )
                    is expect_untrusted
                )
            finally:
                if txt_ptr:
                    libc.acl_free(txt_ptr)
                libc.acl_free(acl_ptr)

        # Live Darwin statfs check on tmp_path returns bool False (executable mount) without error.
        assert av._darwin_path_is_noexec(tmp_path) is False

    # _ensure_owned_private_staging_dir must never chmod a foreign-owned directory or symlink.
    if os.name != "nt":
        real_dir = tmp_path / "existing-dir"
        real_dir.mkdir(mode=0o755)
        fake_st = os.stat_result((stat.S_IFDIR | 0o755, 1, 1, 1, os.getuid() + 1, 0, 0, 0, 0, 0))
        monkeypatch.setattr(av.os, "fstat", lambda _fd: fake_st)
        monkeypatch.setattr(av.os, "fchmod", lambda *_a: pytest.fail("must not fchmod foreign-owned dir"))
        monkeypatch.setattr(av.os, "chmod", lambda *_a: pytest.fail("must not chmod by pathname"))
        with pytest.raises(av.PrivatePathError):
            av._ensure_owned_private_staging_dir(real_dir, allow_repair_owned=True)


def test_signing_trust_inputs_covered_by_codeowners_qualification_and_manifest_publish(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parent.parent
    codeowners = (root / ".github" / "CODEOWNERS").read_text(encoding="utf-8")
    contract_wf = (root / ".github" / "workflows" / "model-hub-engine-channel-contract.yml").read_text(encoding="utf-8")

    import importlib.util

    qual_path = root / "scripts" / "model_hub_engine_qualification.py"
    qual_spec = importlib.util.spec_from_file_location("qual_harness_check", qual_path)
    assert qual_spec is not None and qual_spec.loader is not None
    qual_mod = importlib.util.module_from_spec(qual_spec)
    sys.modules[qual_spec.name] = qual_mod
    qual_spec.loader.exec_module(qual_mod)

    for rel in ("core/avault_verification.py", "core/private_fs.py", "core/data/avault_verified_binaries.json"):
        assert f"/{rel} " in codeowners, f"missing {rel} in CODEOWNERS"
        assert rel in qual_mod.HARNESS_FILES, f"missing {rel} in HARNESS_FILES"
        assert f'"{rel}"' in contract_wf, f"missing {rel} in contract workflow"

    # scripts/model_hub_engine_manifest_publish.py:sign_index must stage/verify before key import & sign.
    pub_path = root / "scripts" / "model_hub_engine_manifest_publish.py"
    pub_spec = importlib.util.spec_from_file_location("manifest_publish_verify_check", pub_path)
    assert pub_spec is not None and pub_spec.loader is not None
    pub_mod = importlib.util.module_from_spec(pub_spec)
    sys.modules[pub_spec.name] = pub_mod
    pub_spec.loader.exec_module(pub_mod)

    staged_dir = tmp_path / "pub-staged"
    staged_dir.mkdir()
    staged_bin = staged_dir / "avault"
    staged_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    staged_bin.chmod(0o500)

    monkeypatch.setattr(
        av,
        "prepare_verified_avault_launch",
        lambda **_kw: av.VerifiedAvaultLaunch(
            exec_path=str(staged_bin),
            exec_dir=str(staged_dir),
            source_path="/orig/avault",
            resolved_source_path="/orig/avault",
            version="0.1.16",
            sha256="a" * 64,
            size=10,
            target="linux-x64",
        ),
    )
    run_calls: list[dict] = []

    class _Proc:
        returncode = 0
        stdout = b'{"signature": "3006020101020101"}'

    def _fake_run(argv, **kwargs):
        run_calls.append({"argv": list(argv), "cwd": kwargs.get("cwd"), "env": kwargs.get("env")})
        return _Proc()

    monkeypatch.setattr(pub_mod.subprocess, "run", _fake_run)
    verifier_paths: list[str] = []
    monkeypatch.setattr(pub_mod.producer, "avault_verifier", lambda p: (verifier_paths.append(p), object())[1])
    monkeypatch.setattr(
        pub_mod.producer,
        "sign_payload",
        lambda raw, *, sign, **_kw: (sign(b"{}"), b"signed-envelope")[1],
    )

    class _Root:
        key_id = "k1"

    class _Roots:
        roots = (_Root(),)

    class _Desired:
        raw = b"{}"

    out = pub_mod.sign_index(_Desired(), _Roots(), "/orig/avault", {"import": {"k": 1}, "envelope": {"e": 2}})
    assert out == b"signed-envelope"
    assert [c["argv"][:2] for c in run_calls] == [[str(staged_bin), "key"], [str(staged_bin), "sign"]]
    assert all(c["cwd"] == str(staged_dir) for c in run_calls)
    assert verifier_paths == [str(staged_bin)]


def test_frozen_rehearsal_revision_blobs_and_digest_match_git_tree(tmp_path):
    """Verify the frozen rehearsal revision uses its 14-file manifest and matches its exact digest (no subprocess mocking)."""
    import importlib.util

    root = Path(__file__).resolve().parent.parent
    qual_path = root / "scripts" / "model_hub_engine_qualification.py"
    qual_spec = importlib.util.spec_from_file_location("qual_frozen_git_check", qual_path)
    assert qual_spec is not None and qual_spec.loader is not None
    qual_mod = importlib.util.module_from_spec(qual_spec)
    sys.modules[qual_spec.name] = qual_mod
    qual_spec.loader.exec_module(qual_mod)

    frozen_rev = "275e150316765a3b5f1e467b249ccdca08327832"
    frozen_files = qual_mod.harness_files_for_revision(frozen_rev)
    assert "core/avault_verification.py" not in frozen_files
    assert "core/avault_verification.py" in qual_mod.harness_files_for_revision("0" * 40)

    rev_check = subprocess.run(
        ["git", "-C", str(root), "cat-file", "-e", f"{frozen_rev}^{{commit}}"],
        capture_output=True,
        check=False,
    )
    if rev_check.returncode != 0:
        pytest.skip("shallow clone does not contain frozen rehearsal commit")

    extracted = tmp_path / "frozen-tree"
    for rel in frozen_files:
        blob = subprocess.run(
            ["git", "-C", str(root), "show", f"{frozen_rev}:{rel}"],
            capture_output=True,
            check=False,
        )
        assert blob.returncode == 0, f"missing {rel} in frozen producer revision {frozen_rev}"
        dest = extracted / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(blob.stdout)

    actual_digest = qual_mod.harness_digest(extracted, files=frozen_files)
    assert actual_digest == "0bc36acf5ef0c0c92f27f2404109a34aa8baeee18bfbf587eff82bc1b5b8d18b"


def test_install_avault_ignores_overlong_configured_cli_path_without_raising(monkeypatch):
    monkeypatch.setattr("platform.system", lambda: "Darwin")
    monkeypatch.setattr("platform.machine", lambda: "riscv64")
    monkeypatch.setattr(api, "_configured_avault_cli_path", lambda: "/" + ("a" * 5000) + "/avault")
    monkeypatch.setattr(api, "_resolve_avault_uncached", lambda: (None, None))
    out = api.install_avault(force=False)
    assert out["ok"] is False
    assert out["reason"] == "avault_platform_unsupported"


def test_unverified_managed_binary_detection_and_truthful_offline_refusal_message(tmp_path, monkeypatch):
    from vibe.i18n import t as i18n_t

    verified_bytes = b"#!/bin/sh\necho avault-verified\n"
    unlisted_bytes = b"#!/bin/sh\necho avault-future-unlisted\n"
    _patch_single_binary_table(monkeypatch, content=verified_bytes, version="0.1.17", target="macos-arm64")
    monkeypatch.setattr(av, "avault_platform_target", lambda: ("macos-arm64", "Darwin-arm64"))
    monkeypatch.setattr(api, "_avault_target", lambda: ("macos-arm64", "Darwin-arm64"))

    managed = tmp_path / ".local" / "bin" / "avault"
    monkeypatch.setattr(api, "_avault_managed_bin_path", lambda target=None: managed)
    monkeypatch.setattr(api, "_configured_avault_cli_path", lambda: str(managed))
    monkeypatch.setattr(av, "iter_passive_avault_candidates", lambda _c, path_env=None, target=None: [str(managed)])

    # Absent binary: still reports "missing" / "avault is required for ...".
    assert av.managed_avault_path_is_unverified(managed, target="macos-arm64") is False
    assert av.has_unverified_avault_candidate(str(managed), target="macos-arm64") is False
    with pytest.raises(api.AvaultPreHandoffError) as exc_missing:
        api._prepare_verified_avault_launch()
    assert str(exc_missing.value) == i18n_t("dependencies.avault.missing")
    with pytest.raises(api.AvaultPreHandoffError, match="avault is required for Standard reveal"):
        api._require_avault_min_version("Standard reveal", "0.1.17", managed_available=True)

    # Unlisted/newer executable on disk (e.g. after rollback while offline):
    # reports the truthful untrusted-helper message, never "not installed / build locally".
    managed.parent.mkdir(parents=True, exist_ok=True)
    managed.write_bytes(unlisted_bytes)
    managed.chmod(0o755)
    assert av.managed_avault_path_is_unverified(managed, target="macos-arm64") is True
    assert av.has_unverified_avault_candidate(str(managed), target="macos-arm64") is True

    expected_en = i18n_t("dependencies.avault.unverified", "en")
    expected_zh = i18n_t("dependencies.avault.unverified", "zh")
    assert "not trusted" in expected_en.lower()
    assert "build avault locally" not in expected_en.lower()
    assert "不受当前版本" in expected_zh
    assert "本地构建" not in expected_zh

    for call in (
        lambda: api._prepare_verified_avault_launch(),
        lambda: api._require_avault_path(),
        lambda: api._require_avault_min_version("Standard reveal", "0.1.17", managed_available=True),
    ):
        with pytest.raises(api.AvaultPreHandoffError) as exc_unverified:
            call()
        assert str(exc_unverified.value) == i18n_t("dependencies.avault.unverified")

    # Verified binary at the managed path clears the unverified flag.
    managed.write_bytes(verified_bytes)
    managed.chmod(0o755)
    assert av.managed_avault_path_is_unverified(managed, target="macos-arm64") is False
    assert av.has_unverified_avault_candidate(str(managed), target="macos-arm64") is False
