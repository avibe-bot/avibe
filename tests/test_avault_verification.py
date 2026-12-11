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
from vibe import api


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
    assert api.AVAULT_VERSION in table.versions
    assert "0.1.15" in table.versions
    assert "0.1.8" in table.versions
    for target in api._AVAULT_ARCHIVES:
        pin = av.expected_avault_binary_digest(api.AVAULT_VERSION, target)
        assert pin is not None, f"missing verified binary pin for {api.AVAULT_VERSION}/{target}"
        sha, size = pin
        assert len(sha) == 64
        assert size > 0
        assert av.lookup_verified_avault_version(target, sha) == api.AVAULT_VERSION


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

    src.write_bytes(content)
    src.chmod(0o755)

    # Contaminated existing generation dir fails closed without overwriting.
    (gen_dir / "extra.so").write_bytes(b"evil")
    with pytest.raises(av.AvaultStagingError):
        av.prepare_verified_avault_launch(candidate_path=str(src), stage_root=stage_root, target=target)
    assert (gen_dir / "extra.so").exists()

    # Pre-existing empty generation dir also fails closed (no os.rename overwrite).
    stage_root_empty = tmp_path / "stage-empty"
    pre_existing_empty = stage_root_empty / f"0.1.16-{digest[:16]}"
    pre_existing_empty.mkdir(parents=True, mode=0o700)
    with pytest.raises(av.AvaultStagingError):
        av.prepare_verified_avault_launch(candidate_path=str(src), stage_root=stage_root_empty, target=target)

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
    install_target = tmp_path / ".local" / "bin" / "avault"
    monkeypatch.setattr(api, "_avault_managed_bin_path", lambda _t=None: install_target)

    out = api.install_avault(force=True)
    assert out["ok"] is False
    assert out["reason"] == "avault_checksum_mismatch"
    assert not install_target.exists()


def test_engine_channel_verifier_always_verifies_and_producer_uses_verified_launch(tmp_path, monkeypatch):
    # AvaultVerifier(resolve, verify_binary=None) still verifies before execution.
    verifier = channel.AvaultVerifier(lambda: str(tmp_path / "missing-avault"), verify_binary=None)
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
