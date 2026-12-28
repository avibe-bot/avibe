from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import shlex
import stat
import tarfile
import urllib.error
from pathlib import Path
from types import SimpleNamespace

import pytest

from config import paths
from core import git_runtime, managed_runtime
from core.git_runtime import GitRuntimeManager


def _write_git_archive(tmp_path: Path, *, version: str = "2.55.0") -> Path:
    root = tmp_path / "archive-root" / "bin"
    root.mkdir(parents=True)
    binary = root / "git"
    binary.write_text(
        f"#!/bin/sh\n[ \"$1\" = \"--version\" ] || exit 2\necho git version {version}\n",
        encoding="utf-8",
    )
    binary.chmod(binary.stat().st_mode | stat.S_IXUSR)
    archive = tmp_path / "git-test.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(binary, arcname="bin/git")
    return archive


def _write_manifest(
    tmp_path: Path,
    archive: Path,
    *,
    sha256: str | None = None,
    binary_sha256: str | None = None,
    release_state: str = "published",
    version: str = "2.55.0",
) -> Path:
    if binary_sha256 is None:
        with tarfile.open(archive, "r:gz") as tar:
            binary = tar.extractfile("bin/git")
            if binary is None:
                raise ValueError("test archive is missing bin/git")
            binary_sha256 = hashlib.sha256(binary.read()).hexdigest()
    manifest = {
        "schema_version": 1,
        "git_version": version,
        "source": "test",
        "source_url": "file://test",
        "release_state": release_state,
        "archives": {
            managed_runtime.runtime_platform_tag(): {
                "name": archive.name,
                "url": archive.as_uri(),
                "sha256": sha256 or hashlib.sha256(archive.read_bytes()).hexdigest(),
                "binary_sha256": binary_sha256,
                "size": archive.stat().st_size,
                "bin_path": "bin/git",
            }
        },
    }
    path = tmp_path / "git_runtime_manifest.json"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    return path


def test_manifest_parses_and_exposes_archive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "home"))
    archive = _write_git_archive(tmp_path)
    manifest = _write_manifest(tmp_path, archive)

    status = GitRuntimeManager(manifest_path=manifest).status()

    assert status["version"] is None
    assert status["selected_version"] == "2.55.0"
    assert status["manifest"]["git_version"] == "2.55.0"
    assert status["archive"]["sha256"] == hashlib.sha256(archive.read_bytes()).hexdigest()
    assert status["archive"]["binary_sha256"] == json.loads(manifest.read_text(encoding="utf-8"))[
        "archives"
    ][managed_runtime.runtime_platform_tag()]["binary_sha256"]


def test_archive_download_retries_transient_network_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "home"))
    archive = _write_git_archive(tmp_path)
    manifest = _write_manifest(tmp_path, archive)
    payload = json.loads(manifest.read_text(encoding="utf-8"))
    payload["archives"][managed_runtime.runtime_platform_tag()]["url"] = "https://example.test/git.tar.gz"
    manifest.write_text(json.dumps(payload), encoding="utf-8")
    attempts = 0

    def opener(_request, timeout):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise urllib.error.URLError(ConnectionResetError("reset"))
        return io.BytesIO(archive.read_bytes())

    monkeypatch.setattr(managed_runtime.urllib.request, "urlopen", opener)
    monkeypatch.setattr("core.dependency_network.time.sleep", lambda _delay: None)

    result = GitRuntimeManager(manifest_path=manifest).ensure()

    assert result["ok"] is True
    assert attempts == 2


def test_archive_download_stops_at_the_manifest_size(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "home"))
    archive = _write_git_archive(tmp_path)
    manifest = _write_manifest(tmp_path, archive)
    payload = json.loads(manifest.read_text(encoding="utf-8"))
    payload["archives"][managed_runtime.runtime_platform_tag()]["url"] = "https://example.test/git.tar.gz"
    manifest.write_text(json.dumps(payload), encoding="utf-8")
    reads = 0

    class Endless(io.BytesIO):
        def read(self, size: int | None = -1) -> bytes:
            nonlocal reads
            reads += 1
            if reads > 3:
                pytest.fail("archive download kept reading past the manifest size")
            return b"x" * (size or 1)

    monkeypatch.setattr(managed_runtime.urllib.request, "urlopen", lambda _request, timeout: Endless())

    result = GitRuntimeManager(manifest_path=manifest).ensure()

    assert result["ok"] is False
    assert result["reason"] == "git_archive_download_failed"


def test_packaged_manifest_matches_published_four_platform_release(tmp_path: Path) -> None:
    manager = GitRuntimeManager(runtime_dir=tmp_path / "runtime", offline=True)

    manifest = manager._load_manifest(allow_network=False)

    assert manifest is not None
    assert manifest.runtime_version == "2.55.0"
    assert manifest.payload["release_state"] == "published"
    assert manifest.payload["release_tag"] == "git-runtime-v2.55.0-1"
    assert manifest.payload["local_ops_only"] is True
    assert set(manifest.archives) == {
        "darwin-arm64",
        "darwin-x64",
        "linux-arm64",
        "linux-x64",
    }
    for platform_tag, archive in manifest.archives.items():
        assert archive.size is not None and archive.size > 0
        assert archive.sha256 != "0" * 64
        assert archive.binary_sha256 != "0" * 64
        assert archive.url == (
            "https://github.com/avibe-bot/avibe/releases/download/"
            f"git-runtime-v2.55.0-1/git-2.55.0-{platform_tag}.tar.gz"
        )


def test_manifest_requires_pinned_binary_sha256(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "home"))
    archive = _write_git_archive(tmp_path)
    manifest = _write_manifest(tmp_path, archive)
    payload = json.loads(manifest.read_text(encoding="utf-8"))
    del payload["archives"][managed_runtime.runtime_platform_tag()]["binary_sha256"]
    manifest.write_text(json.dumps(payload), encoding="utf-8")

    status = GitRuntimeManager(manifest_path=manifest).status()

    assert status["installed"] is False
    assert status["manifest"] is None
    assert status["reason"] == "git_manifest_invalid"


def test_install_verifies_archive_and_uses_versioned_layout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "home"
    monkeypatch.setenv("AVIBE_HOME", str(home))
    archive = _write_git_archive(tmp_path)
    manifest = _write_manifest(tmp_path, archive)
    manager = GitRuntimeManager(manifest_path=manifest)

    result = manager.ensure()

    assert result["ok"] is True
    installed = Path(result["path"])
    relative = installed.relative_to(home / "runtime" / "git")
    assert relative.parts[:3] == (
        "versions",
        "2.55.0",
        managed_runtime.runtime_platform_tag(),
    )
    assert len(relative.parts[3]) == 16
    assert relative.parts[4:] == ("bin", "git")
    assert manager.resolve_git_path() == installed


@pytest.mark.parametrize("pointer_payload", [None, "not-json"])
def test_reusing_install_repairs_current_pointer_before_clean(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pointer_payload: str | None,
) -> None:
    home = tmp_path / "home"
    monkeypatch.setenv("AVIBE_HOME", str(home))
    archive = _write_git_archive(tmp_path)
    manifest = _write_manifest(tmp_path, archive)
    manager = GitRuntimeManager(manifest_path=manifest)
    first = manager.ensure()
    assert first["ok"] is True
    pointer = home / "runtime" / "git" / "current.json"
    if pointer_payload is None:
        pointer.unlink()
    else:
        pointer.write_text(pointer_payload, encoding="utf-8")

    reused = manager.ensure()
    cleaned = manager.clean(keep_previous=0)

    assert reused["ok"] is True
    assert reused["changed"] is False
    assert json.loads(pointer.read_text(encoding="utf-8"))["install_dir"] == first["install_dir"]
    assert first["install_dir"] not in cleaned["removed"]
    assert Path(first["path"]).is_file()


def test_managers_for_same_runtime_share_install_lock(tmp_path: Path) -> None:
    first = GitRuntimeManager(runtime_dir=tmp_path / "first")
    second = GitRuntimeManager(runtime_dir=tmp_path / "second")

    assert first._install_lock is second._install_lock


def test_install_and_clean_refuse_runtime_file_lock_held_elsewhere(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    hold_migration_lock_elsewhere,
) -> None:
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "home"))
    archive = _write_git_archive(tmp_path)
    manifest = _write_manifest(tmp_path, archive)
    manager = GitRuntimeManager(manifest_path=manifest)
    # "Elsewhere" has to mean another thread. The lock is re-entrant per path and
    # thread, so holding it here would let ensure() take it again and report a
    # refusal that never happened.
    with hold_migration_lock_elsewhere(manager._install_file_lock_path):
        install_result = manager.ensure()
        clean_result = manager.clean()

    assert install_result["ok"] is False
    assert install_result["reason"] == "git_install_already_running"
    assert install_result["skipped"] is True
    assert clean_result == {
        "ok": False,
        "removed": [],
        "reason": "git_install_already_running",
    }


def test_checksum_mismatch_installs_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "home"))
    archive = _write_git_archive(tmp_path)
    manifest = _write_manifest(tmp_path, archive, sha256="1" * 64)
    manager = GitRuntimeManager(manifest_path=manifest)

    result = manager.ensure()

    assert result["ok"] is False
    assert result["reason"] == "git_archive_checksum_mismatch"
    assert manager.resolve_git_path() is None


def test_successful_archive_fetch_clears_stale_download_error_before_checksum_failure(tmp_path: Path) -> None:
    archive = _write_git_archive(tmp_path)
    manifest = _write_manifest(tmp_path, archive, sha256="1" * 64)
    manager = GitRuntimeManager(runtime_dir=tmp_path / "runtime", manifest_path=manifest)
    manager._download_error = {"kind": "timeout", "message": "old timeout"}

    result = manager.ensure()

    assert result["reason"] == "git_archive_checksum_mismatch"
    assert "old timeout" not in result["message"]
    assert result["download_error"] is None


def test_archive_probe_rejects_unsupported_scheme_before_network(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    archive = _write_git_archive(tmp_path)
    manifest = _write_manifest(tmp_path, archive)
    payload = json.loads(manifest.read_text(encoding="utf-8"))
    payload["archives"][managed_runtime.runtime_platform_tag()]["url"] = (
        "http://user:secret@example.test/git.tar.gz?token=secret"
    )
    manifest.write_text(json.dumps(payload), encoding="utf-8")
    monkeypatch.setattr(
        managed_runtime,
        "probe_url",
        lambda *_args, **_kwargs: pytest.fail("unsupported URL must not be probed"),
    )

    result = GitRuntimeManager(runtime_dir=tmp_path / "runtime", manifest_path=manifest).probe_archive_reachability()

    assert result == {
        "ok": False,
        "checked": False,
        "reason": "git_archive_url_unsupported",
        "url": "http://example.test/git.tar.gz",
    }


def test_binary_checksum_mismatch_installs_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "home"))
    archive = _write_git_archive(tmp_path)
    manifest = _write_manifest(tmp_path, archive, binary_sha256="1" * 64)
    manager = GitRuntimeManager(manifest_path=manifest)

    result = manager.ensure()

    assert result["ok"] is False
    assert result["reason"] == "git_binary_checksum_mismatch"
    assert manager.resolve_git_path() is None


def test_install_rejects_archive_path_traversal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    monkeypatch.setenv("AVIBE_HOME", str(home))
    archive = tmp_path / "git-test.tar.gz"
    payload = b"escape"
    with tarfile.open(archive, "w:gz") as tar:
        member = tarfile.TarInfo("../escaped")
        member.size = len(payload)
        tar.addfile(member, io.BytesIO(payload))
    manifest = _write_manifest(tmp_path, archive, binary_sha256="0" * 64)

    result = GitRuntimeManager(manifest_path=manifest).ensure()

    assert result["ok"] is False
    assert result["reason"] == "git_install_failed"
    assert not (home / "runtime" / "git" / "escaped").exists()


def test_resolve_rejects_tampered_installed_binary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "home"))
    archive = _write_git_archive(tmp_path)
    manifest = _write_manifest(tmp_path, archive)
    manager = GitRuntimeManager(manifest_path=manifest)
    result = manager.ensure()
    assert result["ok"] is True
    installed = Path(result["path"])

    installed.write_text(installed.read_text(encoding="utf-8") + "# tampered\n", encoding="utf-8")
    metadata_path = Path(result["install_dir"]) / manager.spec.metadata_filename
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    metadata["binary_sha256"] = hashlib.sha256(installed.read_bytes()).hexdigest()
    metadata_path.write_text(json.dumps(metadata), encoding="utf-8")

    assert manager.resolve_git_path() is None


def test_clean_preserves_current_install_and_removes_stale_version(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "home"))
    archive = _write_git_archive(tmp_path)
    manifest = _write_manifest(tmp_path, archive)
    manager = GitRuntimeManager(manifest_path=manifest)
    first = manager.ensure()
    assert first["ok"] is True

    second_archive = _write_git_archive(tmp_path / "second", version="2.56.0")
    second_manifest = _write_manifest(tmp_path / "second", second_archive, version="2.56.0")
    manager.manifest_path = second_manifest
    second = manager.ensure()
    assert second["ok"] is True
    assert second["install_dir"] != first["install_dir"]

    cleaned = manager.clean(keep_previous=0)

    assert first["install_dir"] in cleaned["removed"]
    assert Path(second["path"]).is_file()


def test_offline_install_does_not_open_archive_url(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "home"))
    archive = _write_git_archive(tmp_path)
    manifest = _write_manifest(tmp_path, archive)
    monkeypatch.setattr(
        managed_runtime.urllib.request,
        "urlopen",
        lambda *args, **kwargs: pytest.fail("offline install attempted I/O"),
    )

    result = GitRuntimeManager(manifest_path=manifest, offline=True).ensure()

    assert result["ok"] is False
    assert result["reason"] == "git_archive_unavailable_offline"


def test_offline_environment_flag_is_honored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("VIBE_GIT_OFFLINE", "1")

    assert GitRuntimeManager().offline is True


def test_offline_manifest_upgrade_fails_closed_instead_of_trusting_previous_install(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "home"
    monkeypatch.setenv("AVIBE_HOME", str(home))
    first_archive = _write_git_archive(tmp_path / "first", version="2.55.0")
    first_manifest = _write_manifest(tmp_path / "first", first_archive, version="2.55.0")
    first = GitRuntimeManager(manifest_path=first_manifest).ensure()
    assert first["ok"] is True

    next_archive = _write_git_archive(tmp_path / "next", version="2.56.0")
    next_manifest = _write_manifest(tmp_path / "next", next_archive, version="2.56.0")
    upgraded = GitRuntimeManager(manifest_path=next_manifest, offline=True)

    assert upgraded.resolve_git_path() == Path(first["path"])
    status = upgraded.status()
    assert status["version"] == "2.55.0"
    assert status["selected_version"] == "2.56.0"
    assert status["matches_manifest"] is False
    result = upgraded.ensure()
    assert result["ok"] is False
    assert result["reason"] == "git_archive_unavailable_offline"
    assert Path(first["path"]).is_file()


def test_resolve_missing_runtime_never_fetches_remote_manifest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(
        managed_runtime.urllib.request,
        "urlopen",
        lambda *args, **kwargs: pytest.fail("resolve attempted network access"),
    )
    manager = GitRuntimeManager(manifest_url="https://example.invalid/git-manifest.json")

    assert manager.resolve_git_path() is None


def test_pending_manifest_fails_closed_before_download(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "home"))
    archive = _write_git_archive(tmp_path)
    manifest = _write_manifest(tmp_path, archive, release_state="pending")
    monkeypatch.setattr(
        managed_runtime.urllib.request,
        "urlopen",
        lambda *args, **kwargs: pytest.fail("pending manifest attempted archive download"),
    )

    result = GitRuntimeManager(manifest_path=manifest).ensure()

    assert result["ok"] is False
    assert result["reason"] == "git_runtime_unpublished"


def test_repair_activates_checkpoints_in_the_running_service(tmp_path, monkeypatch):
    from core import show_git
    from core.handlers.cli_requests import handle_control_request
    from core.inbox_events import bus
    from vibe import cli, internal_client, runtime

    monkeypatch.setenv("PATH", "")
    monkeypatch.setenv("VIBE_GIT_MANIFEST_PATH", str(_write_manifest(tmp_path, _write_git_archive(tmp_path))))
    monkeypatch.setenv("AVIBE_SHOW_GIT_DORMANT_SWEEP", "0")
    monkeypatch.setattr(git_runtime, "_manager", None)
    monkeypatch.setattr(runtime, "resolve_service_owner_pid", lambda **_: os.getpid())
    service = show_git.ShowGitCheckpointService()
    controller = SimpleNamespace(show_git_checkpoint_service=service)
    checkpointed = []
    monkeypatch.setattr(service, "_checkpoint_turn_end", lambda session_id, _: checkpointed.append(session_id))

    def request(payload, **_):
        return asyncio.run(handle_control_request(controller, payload))

    monkeypatch.setattr(internal_client, "control_request_sync", request)
    service.start()
    try:
        assert cli._show_git_checkpoint_items()[0]["code"] == "runtime.show_git_unavailable"
        repair = cli._repair_git_runtime()
        assert repair["status"] == "repaired"
        assert repair["checkpointing_active"] is True

        state = json.loads(paths.get_show_git_runtime_status_path().read_text())
        assert state["active"] is True
        assert state["service_pid"] == os.getpid()
        assert service.git is not None
        assert service.git.path == GitRuntimeManager().resolve_git_path()
        bus.publish("turn.end", {"session_id": "ses_git_repair"})
        assert service._worker.drain(2)
        assert checkpointed == ["ses_git_repair"]
        with monkeypatch.context() as cli_process:
            cli_process.setattr(show_git, "_checkpoint_service_active", None)
            assert cli._show_git_checkpoint_items() == []
            assert "show_git_checkpoints" not in json.loads(runtime.render_status(detect_extra_processes=False))
    finally:
        service.stop()


@pytest.mark.parametrize("clt_available", [False, True], ids=["without-clt", "with-clt"])
def test_managed_git_diagnostics_and_agent_path_on_mac(tmp_path, monkeypatch, clt_available):
    from vibe import api, cli

    manifest = _write_manifest(tmp_path, _write_git_archive(tmp_path))
    manager = GitRuntimeManager(manifest_path=manifest)
    installed = manager.ensure()
    assert installed["ok"], installed
    monkeypatch.setattr(git_runtime, "_manager", manager)
    monkeypatch.setattr(api, "dependencies_status", lambda **_: {"deps": []})

    marker = tmp_path / "system-probes"
    shims = tmp_path / "shims"
    shims.mkdir()
    for name in ("git", "python3"):
        shim = shims / name
        shim.write_text(f"#!/bin/sh\nprintf '%s\\n' {name} >> {shlex.quote(str(marker))}\nexit 1\n")
        shim.chmod(0o755)
    xcode_select = shims / "xcode-select"
    xcode_select.write_text(
        "#!/bin/sh\nprintf '%s\\n' /Library/Developer/CommandLineTools\n"
        if clt_available else "#!/bin/sh\nexit 1\n"
    )
    xcode_select.chmod(0o755)
    later_bin = tmp_path / "later"
    later_bin.mkdir()
    (later_bin / "git").write_text("#!/bin/sh\nexit 0\n")
    (later_bin / "git").chmod(0o755)

    # Model the Apple shim ahead of a standalone Git under an isolated home.
    original_path = os.pathsep.join(["/usr/bin", str(later_bin)])
    monkeypatch.setenv("PATH", original_path)
    monkeypatch.setattr(git_runtime.platform, "system", lambda: "Darwin")
    real_which = git_runtime.shutil.which

    def macos_which(name, mode=os.F_OK | os.X_OK, path=None):
        if name == "git" and path in {"/usr/bin", original_path}:
            return "/usr/bin/git"
        return real_which(name, mode=mode, path=path)

    monkeypatch.setattr(git_runtime.shutil, "which", macos_which)
    real_popen = git_runtime.subprocess.Popen
    clt_probes = []

    def redirected_popen(argv, *args, **kwargs):
        executable = Path(argv[0])
        if executable.parent in {Path("."), Path("/usr/bin")} and (shims / executable.name).is_file():
            if executable.name == "xcode-select":
                clt_probes.append(argv)
            argv = [str(shims / executable.name), *argv[1:]]
        return real_popen(argv, *args, **kwargs)

    monkeypatch.setattr(git_runtime.subprocess, "Popen", redirected_popen)
    status = cli._git_runtime_status()
    assert status["path"] == installed["path"]
    assert status["agent"]["path"] == ("/usr/bin/git" if clt_available else installed["path"])
    assert [item["code"] for item in cli._managed_dependencies_doctor_items()] == ["dependencies.git-runtime.ready"]
    env = {"PATH": original_path}
    changed = git_runtime.prepend_vendored_git_to_path(env, base_env={}, working_dir=tmp_path / "workspace")
    assert changed == (not clt_available)
    expected_path = original_path if clt_available else os.pathsep.join([str(Path(installed["path"]).parent), original_path])
    assert env["PATH"] == expected_path
    assert clt_probes and all(probe == ["/usr/bin/xcode-select", "-p"] for probe in clt_probes)
    assert not marker.exists(), marker.read_text() if marker.exists() else ""


def test_status_reports_platform_and_agent_resolution_orders(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vendored = tmp_path / "runtime" / "bin" / "git"
    system = tmp_path / "system" / "bin" / "git"

    class FakeManager:
        def status(self) -> dict[str, object]:
            return {"installed": True, "path": str(vendored), "version": "vendored-version"}

    monkeypatch.setattr(git_runtime, "get_git_runtime_manager", lambda: FakeManager())
    monkeypatch.setenv("PATH", str(system.parent))
    monkeypatch.setattr(git_runtime.shutil, "which", lambda name, path: str(system) if name == "git" else None)
    monkeypatch.setattr(git_runtime, "_probe_git_version", lambda path: pytest.fail("status executed Git"))

    status = git_runtime.git_runtime_status()

    assert status["resolution"] == "vendored"
    assert status["path"] == str(vendored)
    assert status["version"] == "vendored-version"
    assert status["agent"] == {
        "resolution": "system",
        "path": str(system),
        "version": None,
    }


def test_macos_system_git_checks_clt_before_executing_git(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(git_runtime.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(
        git_runtime.shutil,
        "which",
        lambda name, path=None: "/usr/bin/git"
        if name == "git"
        else pytest.fail("unexpected PATH lookup for a support tool"),
    )

    class MissingCLT:
        returncode = 2
        stdout = ""
        stderr = "missing"

    def fake_run(argv, **kwargs):
        calls.append(argv)
        return MissingCLT()

    monkeypatch.setattr(git_runtime.subprocess, "run", fake_run)

    assert git_runtime.resolve_system_git_path(env={"PATH": "/usr/bin"}) is None
    assert calls == [["/usr/bin/xcode-select", "-p"]]


def test_system_git_explicit_env_never_falls_back_to_parent_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PATH", "/parent/process/bin")
    monkeypatch.setattr(
        git_runtime.shutil,
        "which",
        lambda *args, **kwargs: pytest.fail("explicit empty env must not search parent PATH"),
    )

    assert git_runtime.resolve_system_git_path(env={}) is None
    assert git_runtime.resolve_system_git_path(env={"PATH": ""}) is None


def test_macos_system_git_is_available_after_clt_check(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(git_runtime.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(
        git_runtime.shutil,
        "which",
        lambda name, path=None: "/usr/bin/git"
        if name == "git"
        else pytest.fail("unexpected PATH lookup for a support tool"),
    )

    def fake_run(argv, **kwargs):
        calls.append(argv)

        class Result:
            returncode = 0
            stdout = (
                "/Library/Developer/CommandLineTools\n"
                if argv[-1] == "-p"
                else "git version 2.55.0\n"
            )
            stderr = ""

        return Result()

    monkeypatch.setattr(git_runtime.subprocess, "run", fake_run)

    assert git_runtime.resolve_system_git_path(env={"PATH": "/usr/bin"}) == Path("/usr/bin/git")
    assert calls == [["/usr/bin/xcode-select", "-p"]]


def test_macos_system_git_ignores_decoy_xcode_select(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    decoy = tmp_path / "xcode-select"
    marker = tmp_path / "decoy-ran"
    decoy.write_text(f"#!/bin/sh\ntouch {marker}\n", encoding="utf-8")
    decoy.chmod(decoy.stat().st_mode | stat.S_IXUSR)
    target_path = os.pathsep.join([str(tmp_path), "/usr/bin"])
    lookups: list[tuple[str, str | None]] = []
    calls: list[list[str]] = []

    monkeypatch.setattr(git_runtime.platform, "system", lambda: "Darwin")

    def fake_which(name, path=None):
        lookups.append((name, path))
        if name == "git":
            return "/usr/bin/git"
        if name == "xcode-select":
            return str(decoy)
        return None

    def fake_run(argv, **kwargs):
        calls.append(argv)
        if argv[0] == str(decoy):
            marker.touch()

        class Result:
            returncode = 0
            stdout = (
                "/Library/Developer/CommandLineTools\n"
                if argv[-1] == "-p"
                else "git version 2.55.0\n"
            )
            stderr = ""

        return Result()

    monkeypatch.setattr(git_runtime.shutil, "which", fake_which)
    monkeypatch.setattr(git_runtime.subprocess, "run", fake_run)

    assert git_runtime.resolve_system_git_path(env={"PATH": target_path}) == Path("/usr/bin/git")
    assert lookups == [("git", target_path)]
    assert calls == [["/usr/bin/xcode-select", "-p"]]
    assert not marker.exists()


def test_macos_non_system_git_is_classified_without_execution(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(git_runtime.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(
        git_runtime.shutil,
        "which",
        lambda name, path=None: "/opt/homebrew/bin/git" if name == "git" else pytest.fail("unexpected CLT lookup"),
    )

    def fake_run(argv, **kwargs):
        calls.append(argv)

        class Result:
            returncode = 0
            stdout = "git version 2.55.0\n"
            stderr = ""

        return Result()

    monkeypatch.setattr(git_runtime.subprocess, "run", fake_run)

    assert git_runtime.resolve_system_git_path(env={"PATH": "/opt/homebrew/bin"}) == Path(
        "/opt/homebrew/bin/git"
    )
    assert calls == []


def test_agent_path_injection_uses_explicit_fallback_when_path_is_absent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vendored = tmp_path / "runtime" / "bin" / "git"

    class FakeManager:
        @staticmethod
        def resolve_git_path() -> Path:
            return vendored

    seen_paths: list[str] = []

    def missing_system_git(name, *, path):
        assert name == "git"
        seen_paths.append(path)
        return None

    monkeypatch.setattr(git_runtime.platform, "system", lambda: "Linux")
    monkeypatch.setattr(git_runtime.shutil, "which", missing_system_git)
    env: dict[str, str] = {}
    base_path = os.pathsep.join(["/usr/local/bin", "/usr/bin"])

    changed = git_runtime.prepend_vendored_git_to_path(
        env,
        base_env={"PATH": base_path},
        working_dir=tmp_path / "workspace",
        manager=FakeManager(),  # type: ignore[arg-type]
    )

    assert changed is True
    assert seen_paths == ["/usr/local/bin", "/usr/bin"]
    assert env["PATH"] == f"{vendored.parent}{os.pathsep}{base_path}"


def test_agent_path_injection_preserves_empty_path_and_never_leaks_parent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vendored = tmp_path / "runtime" / "bin" / "git"

    class FakeManager:
        @staticmethod
        def resolve_git_path() -> Path:
            return vendored

    monkeypatch.setenv("PATH", "/parent/process/bin")
    monkeypatch.setattr(
        git_runtime.shutil, "which",
        lambda *args, **kwargs: pytest.fail("empty target PATH must not probe parent PATH"),
    )
    env = {"PATH": ""}

    changed = git_runtime.prepend_vendored_git_to_path(
        env,
        base_env={"PATH": "/explicit/base/bin"},
        working_dir=tmp_path / "workspace",
        manager=FakeManager(),  # type: ignore[arg-type]
    )

    assert changed is True
    assert env["PATH"] == str(vendored.parent)


def test_agent_path_injection_absent_path_does_not_leak_parent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vendored = tmp_path / "runtime" / "bin" / "git"

    class FakeManager:
        @staticmethod
        def resolve_git_path() -> Path:
            return vendored

    monkeypatch.setenv("PATH", "/parent/process/bin")
    monkeypatch.setattr(
        git_runtime.shutil, "which",
        lambda *args, **kwargs: pytest.fail("explicit empty fallback must not probe parent PATH"),
    )
    env: dict[str, str] = {}

    changed = git_runtime.prepend_vendored_git_to_path(
        env,
        base_env={},
        working_dir=tmp_path / "workspace",
        manager=FakeManager(),  # type: ignore[arg-type]
    )

    assert changed is True
    assert env["PATH"] == str(vendored.parent)


def test_agent_path_injection_never_shadows_safe_system_git(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        git_runtime.shutil, "which",
        lambda name, *, path: "/usr/local/bin/git" if name == "git" and path == "/usr/local/bin" else None,
    )

    class UnexpectedManager:
        @staticmethod
        def resolve_git_path() -> Path:
            pytest.fail("vendored Git must not resolve when safe system Git is first")

    env: dict[str, str] = {}

    changed = git_runtime.prepend_vendored_git_to_path(
        env,
        base_env={"PATH": "/usr/local/bin:/usr/bin"},
        working_dir=tmp_path / "workspace",
        manager=UnexpectedManager(),  # type: ignore[arg-type]
    )

    assert changed is False
    assert "PATH" not in env


def test_agent_path_injection_shadows_workspace_prefix_before_system_git(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = tmp_path / "workspace"
    workspace_bin = workspace / "bin"
    vendored = tmp_path / "runtime" / "bin" / "git"

    class FakeManager:
        @staticmethod
        def resolve_git_path() -> Path:
            return vendored

    monkeypatch.setattr(
        git_runtime.shutil, "which",
        lambda *args, **kwargs: pytest.fail("workspace prefix must fail closed before probing later PATH entries"),
    )
    original_path = f"{workspace_bin}{os.pathsep}/usr/bin"
    env = {"PATH": original_path}

    changed = git_runtime.prepend_vendored_git_to_path(
        env,
        base_env={},
        working_dir=workspace,
        manager=FakeManager(),  # type: ignore[arg-type]
    )

    assert changed is True
    assert env["PATH"] == f"{vendored.parent}{os.pathsep}{original_path}"


def test_agent_path_injection_rejects_workspace_symlink_to_system_bin(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    workspace_bin = workspace / "bin"
    workspace_bin.symlink_to("/usr/bin", target_is_directory=True)
    vendored = tmp_path / "runtime" / "bin" / "git"

    class FakeManager:
        @staticmethod
        def resolve_git_path() -> Path:
            return vendored

    monkeypatch.setattr(
        git_runtime.shutil, "which",
        lambda *args, **kwargs: pytest.fail("workspace symlink must be rejected before Git lookup"),
    )
    original_path = f"{workspace_bin}{os.pathsep}/usr/bin"
    env = {"PATH": original_path}

    changed = git_runtime.prepend_vendored_git_to_path(
        env,
        base_env={},
        working_dir=workspace,
        manager=FakeManager(),  # type: ignore[arg-type]
    )

    assert changed is True
    assert env["PATH"] == f"{vendored.parent}{os.pathsep}{original_path}"


def test_agent_path_injection_shadows_symlink_to_macos_shim(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vendored = tmp_path / "runtime" / "bin" / "git"
    symlink = tmp_path / "git"
    symlink.symlink_to("/usr/bin/git")

    class FakeManager:
        @staticmethod
        def resolve_git_path() -> Path:
            return vendored

    monkeypatch.setattr(git_runtime.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(git_runtime.shutil, "which", lambda name, path=None: str(symlink))

    def no_developer_tools(argv, **kwargs):
        assert argv == ["/usr/bin/xcode-select", "-p"]
        return git_runtime.subprocess.CompletedProcess(argv, 1, "", "")

    monkeypatch.setattr(git_runtime.subprocess, "run", no_developer_tools)
    env = {"PATH": str(tmp_path)}

    changed = git_runtime.prepend_vendored_git_to_path(
        env,
        base_env={},
        working_dir=tmp_path / "workspace",
        manager=FakeManager(),  # type: ignore[arg-type]
    )

    assert changed is True
    assert env["PATH"] == f"{vendored.parent}{os.pathsep}{tmp_path}"
