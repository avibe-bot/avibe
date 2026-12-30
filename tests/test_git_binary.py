from __future__ import annotations

from pathlib import Path

from core import git_binary, git_runtime
from core.git_binary import ResolvedGit


def test_resolve_vendored_uses_managed_git_runtime(monkeypatch):
    vendored = Path("/managed/runtime/git/bin/git")

    class FakeManager:
        @staticmethod
        def resolve_git_path() -> Path:
            return vendored

    monkeypatch.setattr(git_runtime, "get_git_runtime_manager", lambda: FakeManager())

    assert git_binary.resolve_vendored_git() == ResolvedGit(path=vendored, source="vendored")


def test_resolve_vendored_degrades_when_runtime_is_not_installed(monkeypatch):
    class FakeManager:
        @staticmethod
        def resolve_git_path() -> None:
            return None

    monkeypatch.setattr(git_runtime, "get_git_runtime_manager", lambda: FakeManager())

    assert git_binary.resolve_vendored_git() is None


def test_resolve_git_prefers_vendored(monkeypatch):
    vendored = ResolvedGit(path=Path("/managed/git"), source="vendored")
    monkeypatch.setattr(git_binary, "resolve_vendored_git", lambda: vendored)
    monkeypatch.setattr(git_runtime, "resolve_system_git_path", lambda: (_ for _ in ()).throw(AssertionError()))

    assert git_binary.resolve_git() == vendored


def test_resolve_git_uses_system_git_after_vendored(monkeypatch):
    monkeypatch.setattr(git_binary, "resolve_vendored_git", lambda: None)
    monkeypatch.setattr(git_runtime, "resolve_system_git_path", lambda: Path("/opt/bin/git"))

    assert git_binary.resolve_git() == ResolvedGit(path=Path("/opt/bin/git"), source="system")


def test_resolve_git_degrades_when_no_binary_exists(monkeypatch):
    monkeypatch.setattr(git_binary, "resolve_vendored_git", lambda: None)
    monkeypatch.setattr(git_runtime, "resolve_system_git_path", lambda: None)

    assert git_binary.resolve_git() is None
