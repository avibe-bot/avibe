"""Resolve the Git executable used by platform-owned features."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class ResolvedGit:
    path: Path
    source: str  # "vendored" | "system"


def resolve_vendored_git() -> ResolvedGit | None:
    from core.git_runtime import get_git_runtime_manager

    path = get_git_runtime_manager().resolve_git_path()
    return ResolvedGit(path=path, source="vendored") if path is not None else None


def resolve_git() -> ResolvedGit | None:
    from core.git_runtime import resolve_system_git_path

    vendored = resolve_vendored_git()
    if vendored is not None:
        return vendored

    path = resolve_system_git_path()
    return ResolvedGit(path=path, source="system") if path is not None else None
