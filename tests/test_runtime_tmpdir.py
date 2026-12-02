import logging
import os
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

import main as service_main
from config import paths
from config.v2_config import V2Config
from core import managed_skills
from vibe import runtime_tmpdir


@pytest.fixture
def mounted_volume(monkeypatch, tmp_path):
    # CI's temporary filesystem need not itself be a separate mount. Simulate
    # the mount/device decision here, not the actual mkdir, mode or write checks.
    def check_volume(path, device):
        assert path.is_relative_to(tmp_path.resolve())
        assert device == tmp_path.stat().st_dev

    monkeypatch.setattr(runtime_tmpdir, "_check_volume", check_volume)
    return tmp_path.resolve()


def test_default_single_home_leaves_environment_and_python_temp_unchanged(monkeypatch, tmp_path, caplog):
    monkeypatch.delenv(paths.AVIBE_HOME_ENV, raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setenv("TMPDIR", "/caller/private/T/")
    caller_env = list(os.environ.items())
    old_temp = tempfile.tempdir
    config = V2Config.default()
    assert paths.get_config_path() == tmp_path / ".avibe" / "config" / "config.json"
    config.save()
    assert '"tmpdir"' not in paths.get_config_path().read_text(encoding="utf-8")
    runtime_tmpdir.configure_process_tmpdir(config.runtime.tmpdir, logging.getLogger(__name__))
    assert list(os.environ.items()) == caller_env
    assert tempfile.tempdir is old_temp
    assert not caplog.records


@pytest.mark.skipif(os.name != "posix", reason="POSIX temp permissions")
@pytest.mark.parametrize("problem,reason", [
    ("missing", "volume or parent directory is missing"),
    ("symlink", "not a real directory"),
    ("wrong mode", "directory mode is not 0700"),
    ("wrong owner", "not owned by the service user"),
    ("unwritable", "directory is not writable"),
])
def test_refuses_an_unsafe_directory_and_clears_stale_tmpdir(mounted_volume, monkeypatch, caplog, problem, reason):
    path = mounted_volume / "scratch"
    if problem == "missing":
        path = mounted_volume / "not-mounted" / "scratch"
    elif problem == "symlink":
        target = mounted_volume / "other"
        target.mkdir(mode=0o700)
        path.symlink_to(target, target_is_directory=True)
    else:
        path.mkdir(mode=0o755 if problem == "wrong mode" else 0o700)
        if problem == "wrong owner":
            monkeypatch.setattr(os, "geteuid", lambda: path.stat().st_uid + 1)
        elif problem == "unwritable":
            original_open = os.open

            def open_file(name, flags, *args, **kwargs):
                if flags & os.O_CREAT:
                    raise PermissionError(13, "Permission denied")
                return original_open(name, flags, *args, **kwargs)

            monkeypatch.setattr(os, "open", open_file)
    env = {"TMPDIR": str(path), "KEEP": "unchanged"}
    assert not runtime_tmpdir.apply_runtime_tmpdir(str(path), env, logging.getLogger(__name__))
    assert env == {"KEEP": "unchanged"}
    [record] = caplog.records
    assert "TMPDIR unset" in record.message and reason in record.message
    if problem == "wrong mode":
        assert stat.S_IMODE(path.stat().st_mode) == 0o755
    if problem == "missing":
        assert not path.parent.exists()


@pytest.mark.skipif(os.name != "posix", reason="POSIX temp permissions")
def test_service_entry_rechecks_config_on_each_start_and_child_inherits_it(mounted_volume, monkeypatch, caplog):
    # The first entry has a login-like environment; the second inherits an
    # Agent's stale override the way the restart supervisor would.
    home = mounted_volume / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.delenv(paths.AVIBE_HOME_ENV, raising=False)
    monkeypatch.delenv("TMPDIR", raising=False)
    monkeypatch.delenv("AVIBE_MANAGED_TMPDIR", raising=False)
    monkeypatch.setenv("TMPDIR", "")
    monkeypatch.delenv("TMPDIR")
    monkeypatch.setattr(tempfile, "tempdir", tempfile.tempdir)
    mount_parent = mounted_volume / "external"
    mount_parent.mkdir()
    scratch = mount_parent / "scratch"
    config = V2Config.default()
    config.runtime.tmpdir = str(scratch)
    config.save()

    class StopBeforeService(BaseException):
        pass

    def inspect_child():
        value = subprocess.check_output([sys.executable, "-c", "import os; print(os.getenv('TMPDIR'))"], text=True)
        inherited.append(value.strip())
        raise StopBeforeService

    inherited = []
    monkeypatch.setattr(service_main.device_channel_release, "SHIPS_V1", False)
    for name in ("observe_service_startup", "raise_open_file_limit", "acquire_service_instance_lock",
                 "clear_service_start_failure", "shutdown_service_logging", "release_service_instance_lock"):
        monkeypatch.setattr(service_main, name, lambda: None)
    monkeypatch.setattr(service_main, "setup_logging", lambda level: None)
    monkeypatch.setattr(managed_skills, "prepare_builtin_skills", inspect_child)

    with caplog.at_level(logging.INFO, logger="main"):
        with pytest.raises(StopBeforeService):
            service_main.main()
        assert stat.S_IMODE(scratch.stat().st_mode) == 0o700
        assert not list(scratch.iterdir())
        scratch.rmdir()
        mount_parent.rmdir()
        with pytest.raises(StopBeforeService):
            service_main.main()
    assert inherited == [str(scratch), "None"]
    first, second = [r.message for r in caplog.records if "runtime.tmpdir" in r.message]
    assert "Using runtime.tmpdir" in first
    assert "TMPDIR unset" in second
    assert not mount_parent.exists()


@pytest.mark.skipif(os.name != "posix", reason="POSIX volume check")
def test_visible_stub_on_startup_filesystem_is_not_treated_as_mounted(tmp_path, monkeypatch, caplog):
    # The stub is visible and writable; checking only exists()/mkdir would
    # create scratch on the startup filesystem when the disk is late.
    original_stat = os.stat
    tmp_path_stat = original_stat(tmp_path)

    def stat_path(path, *args, **kwargs):
        return tmp_path_stat if path == "/" else original_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", stat_path)
    scratch = tmp_path / "scratch"
    assert not runtime_tmpdir.apply_runtime_tmpdir(str(scratch), {}, logging.getLogger(__name__))
    assert not scratch.exists()
    assert "scratch volume is not mounted" in caplog.text
