from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import psutil
import pytest

from core import managed_runtime
from core.cloudflared_runtime import CloudflaredRuntimeManager
from tests.test_remote_access_vibe_cloud import _config
from vibe import remote_access, runtime

# Real fake-cloudflared connectors and their log sinks.
pytestmark = [pytest.mark.reap_processes, pytest.mark.usefixtures("reap_helper_spawns")]

UPSTREAM = "https://github.com/cloudflare/cloudflared/releases/download/2026.10.3"


def _fake_cloudflared(path: Path, version: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "#!/bin/sh\n"
        f'if [ "$1" = "--version" ]; then echo "cloudflared version {version} (built test)"; exit 0; fi\n'
        "while :; do sleep 0.2; done\n",
        encoding="utf-8",
    )
    path.chmod(0o755)
    return path


def _pin_test_cloudflared(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, version: str = "2026.10.0", **overrides
) -> Path:
    """Pin a stand-in raw cloudflared executable in a test manifest the default manager reads."""

    asset = _fake_cloudflared(tmp_path / "release" / version / "cloudflared-test", version)
    digest = hashlib.sha256(asset.read_bytes()).hexdigest()
    entry = {
        "name": asset.name,
        "url": asset.as_uri(),
        "format": "binary",
        "sha256": digest,
        "binary_sha256": digest,
        "size": asset.stat().st_size,
        "bin_path": "cloudflared",
        **overrides,
    }
    manifest = tmp_path / "cloudflared_runtime_manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "cloudflared_version": version,
                "source": "test",
                "release_tag": version,
                "archives": {managed_runtime.runtime_platform_tag(): entry},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("VIBE_CLOUDFLARED_MANIFEST_PATH", str(manifest))
    return asset


def test_packaged_manifest_pins_one_release_for_every_platform(tmp_path: Path) -> None:
    manifest = CloudflaredRuntimeManager(runtime_dir=tmp_path / "runtime", offline=True)._load_manifest(
        allow_network=False
    )

    assert manifest is not None
    assert manifest.runtime_version == manifest.payload["release_tag"] == "2026.10.3"
    assets = {
        "darwin-arm64": ("cloudflared-darwin-arm64.tgz", "tar.gz", "cloudflared"),
        "darwin-x64": ("cloudflared-darwin-amd64.tgz", "tar.gz", "cloudflared"),
        "linux-arm64": ("cloudflared-linux-arm64", "binary", "cloudflared"),
        "linux-x64": ("cloudflared-linux-amd64", "binary", "cloudflared"),
        "win32-x64": ("cloudflared-windows-amd64.exe", "binary", "cloudflared.exe"),
    }
    assert set(manifest.archives) == set(assets)
    for platform_tag, (name, archive_format, bin_path) in assets.items():
        archive = manifest.archives[platform_tag]
        assert (archive.name, archive.format, archive.bin_path) == (name, archive_format, bin_path)
        assert archive.url == f"{UPSTREAM}/{name}"
        # A raw asset is the executable; a darwin archive's digest is not the binary's.
        assert (archive.sha256 == archive.binary_sha256) == (archive_format == "binary")


def test_raw_binary_asset_installs_verified_at_its_bin_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    asset = _pin_test_cloudflared(tmp_path, monkeypatch)

    result = CloudflaredRuntimeManager().ensure()

    assert result["ok"] is True
    binary = CloudflaredRuntimeManager().resolve_binary()
    assert binary is not None and binary.name == "cloudflared"
    assert binary.read_bytes() == asset.read_bytes()
    assert os.access(binary, os.X_OK)


@pytest.mark.parametrize(
    ("override", "reason"),
    [
        ({"binary_sha256": "0" * 64}, "cloudflared_binary_checksum_mismatch"),
        ({"format": "tar.xz"}, "cloudflared_manifest_invalid"),
    ],
)
def test_unverifiable_or_unknown_assets_do_not_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, override: dict, reason: str
) -> None:
    _pin_test_cloudflared(tmp_path, monkeypatch, **override)

    result = CloudflaredRuntimeManager().ensure()

    assert result["ok"] is False
    assert result["reason"] == reason
    assert CloudflaredRuntimeManager().resolve_binary() is None


def test_windows_arm64_installs_the_x64_executable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    manager = CloudflaredRuntimeManager(runtime_dir=tmp_path / "runtime", offline=True)
    manifest = manager._load_manifest(allow_network=False)
    monkeypatch.setattr(managed_runtime, "runtime_platform_tag", lambda: "win32-arm64")

    archive = manager._manifest_archive_for_platform(manifest)

    assert archive is not None and archive.name == "cloudflared-windows-amd64.exe"


@pytest.fixture
def remote_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    # No pin until a test sets one: nothing downloads from the network.
    monkeypatch.setenv("VIBE_CLOUDFLARED_MANIFEST_PATH", str(tmp_path / "no-pin.json"))
    config = _config()
    config.remote_access.vibe_cloud.tunnel_token = "tunnel-token"
    config.save()
    # These install and restart tests run shell scripts, not native stock
    # images. Use the same ordinary launch path for the stand-ins on every OS.
    monkeypatch.setattr(remote_access.connector_policy, "managed_macos", lambda config, binary: False)
    monkeypatch.setattr(remote_access, "_PREFERRED_PROTOCOL", None)
    monkeypatch.setattr(remote_access, "_report_runtime_status_async", lambda *args, **kwargs: None)

    def process_command(pid: int) -> str | None:
        # The macOS fallback runs setuid ``ps``, which a sandboxed test cannot exec.
        try:
            return " ".join(psutil.Process(pid).cmdline()) or None
        except psutil.Error:
            return None

    monkeypatch.setattr(runtime, "get_process_command", process_command)
    yield config
    remote_access.stop()


@pytest.mark.parametrize("entry", ["page", "cli"])
def test_restart_restores_legacy_intent_once_then_respects_explicit_stop(remote_home, tmp_path, monkeypatch, entry):
    from types import SimpleNamespace

    from vibe import cli, ui_server

    _pin_test_cloudflared(tmp_path, monkeypatch)
    request = remote_access._connector_requested_path()
    events = []
    monkeypatch.setattr(remote_access, "_record_device_access_switch", lambda config, enabled: events.append(enabled))
    assert not request.exists()  # Old shutdown, with enabled still true on disk.
    ui_server._reconcile_remote_access_for_ui_start(remote_home)
    first = remote_access._read_pid()
    assert first and remote_access._is_cloudflared_pid(first)
    stamp = request.stat()
    assert runtime.stop_remote_access_connector()
    assert not remote_access._is_cloudflared_pid(first)
    assert (request.stat().st_ino, request.stat().st_mtime_ns) == (stamp.st_ino, stamp.st_mtime_ns)
    ui_server._reconcile_remote_access_for_ui_start(remote_home)
    second = remote_access._read_pid()
    assert second and remote_access._is_cloudflared_pid(second)
    assert events == []

    if entry == "cli":
        assert cli.cmd_remote_stop(SimpleNamespace(json=False)) == 0
    else:
        monkeypatch.setattr(ui_server, "_remote_status_for_viewer", lambda result: result)
        with ui_server.app.test_request_context("/api/remote-access/stop", method="POST"):
            assert ui_server.remote_access_stop()[1] == 200
    assert events == [False]
    assert not request.exists() and not remote_access._is_cloudflared_pid(second)
    for _ in range(2):
        ui_server._reconcile_remote_access_for_ui_start(remote_home)
        assert not request.exists() and remote_access._read_pid() is None
    assert events == [False]
    assert remote_access.start()["ok"] and events == [False, True]


def test_first_disabled_start_consumes_upgrade_default(remote_home, monkeypatch):
    cloud = remote_home.remote_access.vibe_cloud
    cloud.enabled = False
    remote_home.save()
    def unexpected(*args, **kwargs):
        pytest.fail("restore attempted a download or recorded a switch without a request")
    monkeypatch.setattr(remote_access, "_ensure_cloudflared_pin", unexpected)
    monkeypatch.setattr(remote_access, "_record_device_access_switch", unexpected)
    assert remote_access.restore_connector()["ok"]
    cloud.enabled = True
    remote_home.save()
    assert remote_access.restore_connector()["ok"]
    assert not remote_access._connector_requested_path().exists()


def test_explicit_stop_before_first_ui_start_overrides_upgrade_default(remote_home):
    assert remote_access.stop()["ok"]
    assert remote_access.restore_connector()["ok"]
    assert not remote_access._connector_requested_path().exists()
    assert remote_access._read_pid() is None


def _start_released_connector(monkeypatch: pytest.MonkeyPatch, binary: Path) -> int:
    """Run a connector from ``binary`` the way a released version resolved it."""

    with monkeypatch.context() as patched:
        patched.setattr(remote_access, "_resolve_binary", lambda config=None: str(binary))
        result = remote_access.start()
    assert result["ok"] is True and result["started"] is True
    return int(result["pid"])


def _recorded_binary() -> str | None:
    return (remote_access._read_state() or {}).get("binary_path")


@pytest.mark.parametrize("released_source", ["unpinned_managed_copy", "homebrew_on_path"])
def test_existing_connector_moves_to_the_pinned_copy(
    remote_home, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, released_source: str
) -> None:
    if released_source == "unpinned_managed_copy":
        released = _fake_cloudflared(remote_access._legacy_cloudflared_path(), "2026.8.0")
    else:
        released = _fake_cloudflared(tmp_path / "homebrew" / "bin" / "cloudflared", "2026.3.0")
        monkeypatch.setenv("PATH", f"{released.parent}{os.pathsep}{os.environ.get('PATH', '')}")
    released_pid = _start_released_connector(monkeypatch, released)
    _pin_test_cloudflared(tmp_path, monkeypatch)

    # UI-start reconcile after the upgrade.
    result = remote_access.restore_connector()

    pinned = CloudflaredRuntimeManager().resolve_binary()
    assert result["ok"] is True and result["started"] is True
    assert pinned is not None and _recorded_binary() == str(pinned)
    assert remote_access._is_cloudflared_pid(result["pid"])
    assert not remote_access._is_cloudflared_pid(released_pid)
    assert remote_access._legacy_cloudflared_path().exists() is False
    if released_source == "homebrew_on_path":
        assert released.exists()  # never touched


@pytest.mark.parametrize("released_source", ["unpinned_managed_copy", "homebrew_on_path"])
def test_failed_download_keeps_the_running_connector_and_its_binary(
    remote_home, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, released_source: str
) -> None:
    if released_source == "unpinned_managed_copy":
        released = _fake_cloudflared(remote_access._legacy_cloudflared_path(), "2026.8.0")
    else:
        released = _fake_cloudflared(tmp_path / "homebrew" / "bin" / "cloudflared", "2026.3.0")
        monkeypatch.setenv("PATH", f"{released.parent}{os.pathsep}{os.environ.get('PATH', '')}")
    released_pid = _start_released_connector(monkeypatch, released)
    _pin_test_cloudflared(tmp_path, monkeypatch, url=(tmp_path / "missing").as_uri())

    result = remote_access.start()

    assert result["ok"] is True and result["started"] is False
    assert remote_access._read_pid() == released_pid
    assert remote_access._is_cloudflared_pid(released_pid)
    assert released.exists()
    # status, settings, recovery, and restart resolve the binary the tracked connector runs.
    assert remote_access._resolve_binary(remote_home) == str(released)
    assert remote_access.status(remote_home)["binary_found"] is True

    remote_access.stop()

    # Without a tracked connector nothing falls back to that binary, and PATH is never searched.
    assert remote_access._resolve_binary(remote_home) is None


def test_failed_download_does_not_start_from_the_unpinned_copy(
    remote_home, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    legacy = _fake_cloudflared(remote_access._legacy_cloudflared_path(), "2026.8.0")
    _pin_test_cloudflared(tmp_path, monkeypatch, url=(tmp_path / "missing").as_uri())

    result = remote_access.start()

    # Same as a fresh install: the install error, and the request lets the monitor retry.
    assert result["ok"] is False and result["error"] == "cloudflared_install_failed"
    assert remote_access._read_pid() is None
    assert remote_access._connector_requested_path().is_file()
    assert legacy.exists()


def test_explicit_cloudflared_path_wins_and_path_is_not_consulted(
    remote_home, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    homebrew = _fake_cloudflared(tmp_path / "homebrew" / "bin" / "cloudflared", "2026.3.0")
    monkeypatch.setenv("PATH", f"{homebrew.parent}{os.pathsep}{os.environ.get('PATH', '')}")
    explicit = _fake_cloudflared(tmp_path / "explicit" / "cloudflared", "2026.9.0")

    assert remote_access._resolve_binary(remote_home) is None  # nothing pinned installed, PATH ignored
    remote_home.remote_access.vibe_cloud.cloudflared_path = str(explicit)
    remote_home.save()

    result = remote_access.start()

    assert result["ok"] is True and _recorded_binary() == str(explicit)
    assert remote_access._is_cloudflared_pid(result["pid"])


def test_prepare_installs_the_pin_only_while_remote_access_is_enabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from vibe import cli

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    _pin_test_cloudflared(tmp_path, monkeypatch)
    config = _config()
    config.remote_access.vibe_cloud.enabled = False
    config.save()

    assert cli._ensure_cloudflared_during_prepare() == {"ok": True, "skipped": True, "reason": "remote_access_disabled"}
    assert CloudflaredRuntimeManager().resolve_binary() is None

    config.remote_access.vibe_cloud.enabled = True
    config.remote_access.vibe_cloud.tunnel_token = "tunnel-token"
    config.save()

    assert cli._ensure_cloudflared_during_prepare()["ok"] is True
    assert CloudflaredRuntimeManager().resolve_binary() is not None


def test_prepare_skips_the_pin_when_an_explicit_cloudflared_path_resolves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from vibe import cli

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    _pin_test_cloudflared(tmp_path, monkeypatch)
    config = _config()
    config.remote_access.vibe_cloud.tunnel_token = "tunnel-token"
    config.remote_access.vibe_cloud.cloudflared_path = str(
        _fake_cloudflared(tmp_path / "explicit" / "cloudflared", "2026.9.0")
    )
    config.save()

    assert cli._ensure_cloudflared_during_prepare() == {
        "ok": True,
        "skipped": True,
        "reason": "explicit_cloudflared_path",
    }
    assert CloudflaredRuntimeManager().resolve_binary() is None


def test_version_probe_runs_without_a_console(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from core import cloudflared_runtime

    consoles = []

    def isolated_subprocess_kwargs(*, console: bool = True) -> dict:
        consoles.append(console)
        return {}

    monkeypatch.setattr(cloudflared_runtime, "isolated_subprocess_kwargs", isolated_subprocess_kwargs)

    version = cloudflared_runtime._probe_cloudflared_version(_fake_cloudflared(tmp_path / "cloudflared", "2026.10.0"))

    assert version == "2026.10.0"
    assert consoles == [False]


def test_reading_the_status_again_does_not_start_the_same_binary_again(
    remote_home, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from core import cloudflared_runtime

    _pin_test_cloudflared(tmp_path, monkeypatch)
    assert CloudflaredRuntimeManager().ensure()["ok"] is True
    binary = CloudflaredRuntimeManager().resolve_binary()
    os.utime(binary, (1, 1))  # Installed a while ago.
    started, run = [], cloudflared_runtime.subprocess.run

    def counted(command, *args, **kwargs):
        started.extend(command[-1:] if str(command[0]) == str(binary) else [])
        return run(command, *args, **kwargs)

    monkeypatch.setattr(cloudflared_runtime.subprocess, "run", counted)

    readings = [remote_access.status(remote_home) for _ in range(3)]

    assert {each["binary_version"] for each in readings} == {"cloudflared version 2026.10.0 (built test)"}
    assert started == ["--version"]


def test_another_file_in_the_same_place_is_asked_anew(tmp_path: Path) -> None:
    path = tmp_path / "cloudflared"
    for version in ("2026.10.0", "2026.10.1"):  # The same length, and both written long ago.
        os.utime(_fake_cloudflared(path, version), (int(version[-1]) + 1, int(version[-1]) + 1))
        assert remote_access._version(str(path)) == f"cloudflared version {version} (built test)"
    path.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    os.utime(path, (9, 9))
    assert remote_access._version(str(path)) is None


def test_a_new_pin_replaces_an_earlier_verified_install(remote_home, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _pin_test_cloudflared(tmp_path, monkeypatch, version="2026.9.0")
    first = remote_access.start()
    earlier = CloudflaredRuntimeManager().resolve_binary()
    assert first["ok"] is True and earlier is not None and _recorded_binary() == str(earlier)

    # The next Avibe release packages a newer pin; UI-start reconcile moves to it.
    _pin_test_cloudflared(tmp_path, monkeypatch, version="2026.10.0")
    result = remote_access.start()

    pinned = CloudflaredRuntimeManager().resolve_binary()
    assert result["ok"] is True and result["started"] is True
    assert pinned is not None and pinned != earlier
    assert "2026.10.0" in str(pinned) and _recorded_binary() == str(pinned)
    assert not remote_access._is_cloudflared_pid(first["pid"])


def test_explicit_legacy_path_through_an_alias_is_never_removed(
    remote_home, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    legacy = _fake_cloudflared(remote_access._legacy_cloudflared_path(), "2026.8.0")
    alias = tmp_path / "vibe_remote_alias"
    alias.symlink_to(legacy.parent.parent, target_is_directory=True)
    remote_home.remote_access.vibe_cloud.cloudflared_path = str(alias / "bin" / legacy.name)
    remote_home.save()

    result = remote_access.start()

    assert result["ok"] is True and result["started"] is True
    assert legacy.exists()
