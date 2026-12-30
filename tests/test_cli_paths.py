"""Tests for CLI executable discovery when PATH or candidate folders are unreadable."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from vibe import api, cli_paths


@pytest.fixture
def closed_dir(tmp_path: Path):
    locked = tmp_path / "closed"
    locked.mkdir()
    locked.chmod(0o000)
    try:
        try:
            (locked / "probe").exists()
        except PermissionError:
            pass
        else:
            pytest.skip("Host permits directory traversal despite chmod(0o000)")
        yield locked
    finally:
        locked.chmod(0o755)


def test_resolve_cli_path_skips_closed_folder_before_executable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, closed_dir: Path
) -> None:
    second = tmp_path / "second"
    second.mkdir()
    executable = second / "codex"
    executable.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    executable.chmod(0o755)

    monkeypatch.setenv("PATH", f"{closed_dir}{os.pathsep}{second}")

    assert (
        cli_paths.resolve_cli_path(
            "codex",
            include_npm_global=False,
            candidate_paths=lambda binary, **_kwargs: [closed_dir / binary],
            include_desktop=False,
        )
        == str(executable)
    )


def test_resolve_cli_path_and_detection_return_missing_when_all_folders_closed(
    monkeypatch: pytest.MonkeyPatch, closed_dir: Path
) -> None:
    monkeypatch.setenv("PATH", str(closed_dir))
    monkeypatch.setattr(api, "_candidate_cli_paths", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(cli_paths, "_candidate_cli_paths", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(cli_paths, "_npm_global_prefixes", lambda: [])

    assert (
        cli_paths.resolve_cli_path(
            "codex",
            include_npm_global=False,
            candidate_paths=lambda *_args, **_kwargs: [],
            include_desktop=False,
        )
        is None
    )
    assert api._cli_detection_target("codex", "codex") == ("codex", None)
    assert api._cli_detection_target(str(closed_dir / "codex"), "codex") == ("codex", None)


def test_non_executable_file_after_closed_folder_is_not_runnable_but_detected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, closed_dir: Path
) -> None:
    second = tmp_path / "second"
    second.mkdir()
    non_exec = second / "codex"
    non_exec.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    non_exec.chmod(0o644)

    monkeypatch.setenv("PATH", f"{closed_dir}{os.pathsep}{second}")
    monkeypatch.setattr(api, "_candidate_cli_paths", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(cli_paths, "_candidate_cli_paths", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(cli_paths, "_npm_global_prefixes", lambda: [])

    assert cli_paths._is_executable_file(non_exec) is False
    assert (
        cli_paths.resolve_cli_path(
            "codex",
            include_npm_global=False,
            candidate_paths=lambda *_args, **_kwargs: [],
            include_desktop=False,
        )
        is None
    )
    assert api._cli_detection_target("codex", "codex") == ("codex", str(non_exec.absolute()))


def test_candidate_cli_paths_includes_windows_opencode_exe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Contract: Windows CLI discovery expands ~/.opencode/bin/opencode to .exe and recognizes opencode.exe."""
    class _FakePath(type(tmp_path)):
        @classmethod
        def home(cls) -> Path:
            return tmp_path

    monkeypatch.setattr(cli_paths, "Path", _FakePath)
    monkeypatch.setattr(cli_paths.os, "name", "nt")
    monkeypatch.setattr(cli_paths, "_nvm_binary_candidates", lambda _b: [])

    expected = tmp_path / ".opencode" / "bin" / "opencode.exe"
    assert expected in cli_paths._candidate_cli_paths("opencode", include_npm_global=False)
    assert expected in cli_paths._candidate_cli_paths("opencode.exe", include_npm_global=False)
