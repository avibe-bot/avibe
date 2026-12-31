"""An Agent speaks with ``vibe send``, so its commands have to find ``vibe``, however the service was started."""
import os
from pathlib import Path

import pytest

from core import agent_path


def _program(folder: Path, name: str) -> Path:
    folder.mkdir(exist_ok=True)
    (folder / name).write_text("#!/bin/sh\n", encoding="utf-8")
    (folder / name).chmod(0o755)
    return folder / name


@pytest.fixture(autouse=True)
def alone(monkeypatch, tmp_path):
    """Without Git and ripgrep of Avibe's own, and without the ``vibe`` of this machine."""
    monkeypatch.setattr("core.git_runtime.prepend_vendored_git_to_path", lambda env, **_: False)
    monkeypatch.setattr("core.ripgrep_runtime.prepend_managed_ripgrep_to_path", lambda env, **_: False)
    monkeypatch.setattr("sys.argv", ["pytest"])
    monkeypatch.setenv("PATH", str(tmp_path))


def test_where_vibe_is_missing_the_folder_of_the_running_one_is_added_at_the_end(monkeypatch, tmp_path):
    name = "vibe.exe" if os.name == "nt" else "vibe"
    mine, theirs = _program(tmp_path / "launcher", name), _program(tmp_path / "theirs", "python")
    monkeypatch.setenv("VIBE_CURRENT_EXECUTABLE", str(mine))
    env = {"PATH": str(theirs.parent)}
    assert agent_path.prepend_managed_tools_to_path(env, base_env={}, working_dir=None)
    assert env["PATH"].split(os.pathsep) == [str(theirs.parent), str(mine.parent)]
    assert not agent_path.prepend_managed_tools_to_path(env, base_env={}, working_dir=None)  # It is there now.
    # Without a PATH of its own the one it would inherit is what counts; an empty one is none.
    env = {}
    assert agent_path.prepend_managed_tools_to_path(env, base_env={"PATH": str(theirs.parent)}, working_dir=None) and env["PATH"].endswith(str(mine.parent))
    env = {"PATH": ""}
    assert agent_path.prepend_managed_tools_to_path(env, base_env={"PATH": str(mine.parent)}, working_dir=None) and env["PATH"] == str(mine.parent)


def test_a_vibe_that_is_found_stays_the_one(monkeypatch, tmp_path):
    name = "vibe.exe" if os.name == "nt" else "vibe"
    monkeypatch.setenv("VIBE_CURRENT_EXECUTABLE", str(_program(tmp_path / "launcher", name)))
    env = {"PATH": str(_program(tmp_path / "shim", name).parent)}  # As the App puts its own in front.
    assert not agent_path.prepend_managed_tools_to_path(env, base_env={}, working_dir=None) and env["PATH"] == str(tmp_path / "shim")


def test_without_a_launcher_that_is_known_nothing_is_changed(monkeypatch, tmp_path):
    env = {"PATH": str(tmp_path / "theirs")}
    for known in (None, str(_program(tmp_path / "other", "avibe-service")), str(tmp_path / "gone" / "vibe")):
        monkeypatch.delenv("VIBE_CURRENT_EXECUTABLE", raising=False)
        if known:
            monkeypatch.setenv("VIBE_CURRENT_EXECUTABLE", known)
        assert not agent_path.prepend_managed_tools_to_path(env, base_env={}, working_dir=None) and env == {"PATH": str(tmp_path / "theirs")}
