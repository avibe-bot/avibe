from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from config import paths
from core import show_git
from core import inbox_events
from core.git_binary import ResolvedGit
from core.inbox_events import InboxEventBus
from core.message_context import resolve_turn_sink_key
from core.session_turns import SessionTurnManager
from core.show_git import (
    POST_TURN,
    PRE_TURN,
    ShowGitCheckpointService,
    ShowGitRepository,
    TurnCheckpointContext,
    show_history_status,
    sanitize_checkpoint_subject,
)
from tests.fixtures.checkpoint_git import checkpoint_git as resolved_git  # noqa: F401


def _workspace(session_id: str = "ses_show_git") -> Path:
    workspace = paths.get_show_page_dir(session_id)
    workspace.mkdir(parents=True, exist_ok=True)
    return workspace


def _repo(session_id: str, resolved_git: ResolvedGit) -> ShowGitRepository:
    return ShowGitRepository(session_id, resolved_git)


def _platform_git(repo: ShowGitRepository, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    env = {key: os.environ[key] for key in ("PATH", "HOME", "TMPDIR", "LANG", "LC_ALL") if key in os.environ}
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY"):
        env.pop(key, None)
    env.update(
        {
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_SYSTEM": os.devnull,
        }
    )
    return subprocess.run(
        [
            str(repo.git.path),
            f"--git-dir={repo.gitdir}",
            f"--work-tree={repo.workspace}",
            *args,
        ],
        check=check,
        capture_output=True,
        text=True,
        env=env,
    )


def _native_git(workspace: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    env = {key: os.environ[key] for key in ("PATH", "HOME", "TMPDIR", "LANG", "LC_ALL") if key in os.environ}
    env.update(
        {
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_SYSTEM": os.devnull,
        }
    )
    return subprocess.run(
        [shutil.which("git") or "git", "-C", str(workspace), *args],
        check=check,
        capture_output=True,
        text=True,
        env=env,
    )


def _commit_count(repo: ShowGitRepository) -> int:
    return int(_platform_git(repo, "rev-list", "--count", "refs/heads/main").stdout.strip())


def _head_message(repo: ShowGitRepository) -> str:
    return _platform_git(repo, "log", "-1", "--format=%B").stdout.rstrip()




def test_checkpoint_git_discovery_is_lazy_and_cached(monkeypatch, resolved_git):
    from concurrent.futures import ThreadPoolExecutor
    from unittest.mock import Mock

    lookup = Mock(return_value=None)
    monkeypatch.setattr("core.show_git.resolve_git", lookup)
    service = ShowGitCheckpointService()
    lookup.assert_not_called()
    with ThreadPoolExecutor(max_workers=2) as workers:
        assert not any(workers.map(lambda _: service.enabled, range(4)))
    lookup.assert_called_once_with()
    service.git = resolved_git
    assert service.enabled and service.git is resolved_git
    assert ShowGitCheckpointService(None).git is None
    lookup.assert_called_once_with()


def test_repack_with_config_prefix_is_detected_as_packing(resolved_git, monkeypatch):
    repo = _repo("ses_repack_detection", resolved_git)
    captured = {}

    def fake_run_raw(args, **kwargs):
        captured.update(kwargs)
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(repo, "_run_raw", fake_run_raw)
    repo._run(
        ["-c", "pack.threads=1", "-c", "pack.windowMemory=128m", "repack", "-d"],
        check=True,
    )

    assert captured["packing"] is True


def test_pack_loose_objects_bounds_threads_and_window_memory(resolved_git, monkeypatch):
    repo = _repo("ses_repack_limits", resolved_git)
    commands = []
    monkeypatch.setattr(
        repo,
        "_run_checked",
        lambda args, **_kwargs: commands.append(args) or subprocess.CompletedProcess(args, 0, "", ""),
    )

    repo._pack_loose_objects(consolidate=True)

    assert commands == [[
        "-c", "pack.threads=1", "-c", "pack.windowMemory=128m", "repack", "-A", "-d",
    ]]


def test_missing_workspace_never_creates_checkpoint_paths(resolved_git):
    repo = _repo("ses_missing", resolved_git)

    assert repo.checkpoint(PRE_TURN) is False
    assert not repo.workspace.exists()
    assert not repo.gitdir.exists()
    assert not repo.gitdir.parent.exists()


def test_history_status_never_creates_workspace_or_repository():
    session_id = "ses_guidance_missing"
    workspace = paths.get_show_page_dir(session_id)
    gitdir = paths.get_show_git_dir(session_id)

    status = show_history_status(session_id)

    assert status["mode"] == "managed"
    assert status["git_dir"] == str(gitdir)
    assert not workspace.exists()
    assert not gitdir.exists()
    assert not gitdir.parent.exists()


@pytest.mark.parametrize("session_id", ["", "../other", "ses/name", "ses\\name"])
def test_history_status_rejects_invalid_session_ids(session_id):
    with pytest.raises(ValueError, match="Invalid Show Page session id"):
        show_history_status(session_id)


def test_lazy_adoption_is_idempotent_and_native_git_works(resolved_git):
    session_id = "ses_adopt"
    workspace = _workspace(session_id)
    (workspace / "src").mkdir()
    (workspace / "src" / "App.tsx").write_text("export default 1\n", encoding="utf-8")
    repo = _repo(session_id, resolved_git)

    assert repo.checkpoint(PRE_TURN, run_id="run-adopt") is True
    pointer = workspace / ".git"
    original_pointer = pointer.read_text(encoding="utf-8")
    original_pointer_mtime = pointer.stat().st_mtime_ns

    assert repo.checkpoint(PRE_TURN, run_id="run-adopt") is False
    assert pointer.read_text(encoding="utf-8") == original_pointer
    assert pointer.stat().st_mtime_ns == original_pointer_mtime
    assert _commit_count(repo) == 1
    assert _native_git(workspace, "status", "--porcelain").stdout == ""
    assert _native_git(workspace, "log", "-1", "--format=%s").stdout.strip() == "adopt existing workspace"
    assert "Avibe-Run: run-adopt" in _head_message(repo)
    assert "Avibe-Checkpoint: adopt" in _head_message(repo)
    exclude = (repo.gitdir / "info" / "exclude").read_text(encoding="utf-8")
    assert all(pattern in exclude.splitlines() for pattern in ("node_modules/", "/dist/", ".vite/", ".cache/"))


def test_lazy_adoption_does_not_require_initial_branch_option(resolved_git, monkeypatch):
    session_id = "ses_adopt_old_git"
    workspace = _workspace(session_id)
    (workspace / "page.txt").write_text("content\n", encoding="utf-8")
    commands = []
    real_run = subprocess.run

    def reject_new_init_option(command, **kwargs):
        commands.append(command)
        if any(str(part).startswith("--initial-branch") for part in command):
            return subprocess.CompletedProcess(command, 129, "", "unknown option: initial-branch")
        return real_run(command, **kwargs)

    monkeypatch.setattr(show_git.subprocess, "run", reject_new_init_option)
    repo = _repo(session_id, resolved_git)

    assert repo.checkpoint(PRE_TURN) is True
    assert _platform_git(repo, "symbolic-ref", "HEAD").stdout.strip() == "refs/heads/main"
    init_command = next(command for command in commands if "init" in command)
    assert "--bare" in init_command
    assert not any(str(part).startswith("--initial-branch") for part in init_command)


def test_user_git_directory_is_untouched_while_shadow_checkpoints_continue(resolved_git):
    session_id = "ses_shadow"
    workspace = _workspace(session_id)
    (workspace / "app.txt").write_text("user v1\n", encoding="utf-8")
    _native_git(workspace, "init", "--initial-branch=trunk")
    _native_git(workspace, "add", "app.txt")
    _native_git(
        workspace,
        "-c",
        "user.name=user-owner",
        "-c",
        "user.email=user@example.test",
        "commit",
        "-m",
        "user baseline",
    )
    user_git = workspace / ".git"
    before = {
        "HEAD": (user_git / "HEAD").read_bytes(),
        "config": (user_git / "config").read_bytes(),
        "index": (user_git / "index").read_bytes(),
        "ref": (user_git / "refs" / "heads" / "trunk").read_bytes(),
    }
    repo = _repo(session_id, resolved_git)

    assert repo.checkpoint(PRE_TURN) is True
    (workspace / "app.txt").write_text("user v2\n", encoding="utf-8")
    assert repo.checkpoint(POST_TURN, message="shadow update") is True

    assert user_git.is_dir()
    assert before == {
        "HEAD": (user_git / "HEAD").read_bytes(),
        "config": (user_git / "config").read_bytes(),
        "index": (user_git / "index").read_bytes(),
        "ref": (user_git / "refs" / "heads" / "trunk").read_bytes(),
    }
    assert _native_git(workspace, "status", "--porcelain").stdout.strip() == "M app.txt"
    assert _commit_count(repo) == 2

    shutil.rmtree(user_git)
    (workspace / "app.txt").write_text("user v3\n", encoding="utf-8")
    assert repo.checkpoint(POST_TURN, message="return to managed") is True
    assert (workspace / ".git").is_file()
    assert _native_git(workspace, "log", "-1", "--format=%s").stdout.strip() == "return to managed"


def test_user_git_pointer_is_never_overwritten(resolved_git, tmp_path):
    session_id = "ses_user_pointer"
    workspace = _workspace(session_id)
    (workspace / "app.txt").write_text("content\n", encoding="utf-8")
    user_gitdir = tmp_path / "owner-repository.git"
    subprocess.run(
        [str(resolved_git.path), "init", "--bare", str(user_gitdir)],
        check=True,
        capture_output=True,
        text=True,
    )
    pointer = workspace / ".git"
    pointer.write_text(f"gitdir: {user_gitdir}\n", encoding="utf-8")
    before = pointer.read_bytes()

    assert _repo(session_id, resolved_git).checkpoint(PRE_TURN) is True
    assert pointer.read_bytes() == before


def test_existing_user_git_pointer_with_managed_path_shape_is_never_overwritten(resolved_git, tmp_path):
    session_id = "ses_user_shaped_pointer"
    workspace = _workspace(session_id)
    (workspace / "app.txt").write_text("content\n", encoding="utf-8")
    user_gitdir = tmp_path / "show-git" / f"{session_id}.git"
    user_gitdir.parent.mkdir()
    subprocess.run(
        [str(resolved_git.path), "init", "--bare", str(user_gitdir)],
        check=True,
        capture_output=True,
        text=True,
    )
    pointer = workspace / ".git"
    pointer.write_text(f"gitdir: {user_gitdir}\n", encoding="utf-8")
    before = pointer.read_bytes()

    repo = _repo(session_id, resolved_git)
    assert repo.checkpoint(PRE_TURN) is True

    assert pointer.read_bytes() == before
    assert repo.gitdir != user_gitdir
    assert _commit_count(repo) == 1
    status = show_history_status(session_id)
    assert status["mode"] == "self-managed"
    assert status["git_dir"] == str(repo.gitdir)
    assert pointer.read_bytes() == before


def test_pre_and_post_turn_commit_only_when_dirty_with_frozen_messages(resolved_git):
    session_id = "ses_turns"
    workspace = _workspace(session_id)
    target = workspace / "page.txt"
    target.write_text("v1\n", encoding="utf-8")
    repo = _repo(session_id, resolved_git)
    repo.checkpoint(PRE_TURN)

    target.write_text("manual\n", encoding="utf-8")
    assert repo.checkpoint(PRE_TURN, run_id="run-pre") is True
    assert _head_message(repo).startswith("out-of-band changes\n\n")
    assert "Avibe-Run: run-pre" in _head_message(repo)
    assert "Avibe-Checkpoint: pre-turn" in _head_message(repo)
    count = _commit_count(repo)
    assert repo.checkpoint(POST_TURN, message="unchanged") is False
    assert _commit_count(repo) == count

    driving_message = "  Build\n\tthe\x1b   new page " + ("x" * 100)
    target.write_text("agent\n", encoding="utf-8")
    assert repo.checkpoint(POST_TURN, message=driving_message, run_id="run-post") is True
    assert _platform_git(repo, "log", "-1", "--format=%s").stdout.strip() == sanitize_checkpoint_subject(
        driving_message
    )
    assert "Avibe-Run: run-post" in _head_message(repo)
    assert "Avibe-Checkpoint: post-turn" in _head_message(repo)

    target.write_text("fallback\n", encoding="utf-8")
    assert repo.checkpoint(POST_TURN, message="\n\t") is True
    assert _platform_git(repo, "log", "-1", "--format=%s").stdout.strip() == "checkpoint"


def test_snapshot_skips_large_files_but_keeps_sources_and_screenshots(resolved_git):
    repo = _repo("ses_size_filter", resolved_git)
    workspace = _workspace(repo.session_id)
    source = workspace / "source.ts"
    source.write_text("first")
    (workspace / "screenshot.png").write_bytes(b"small")
    (workspace / "small.mp4").write_bytes(b"short")
    with (workspace / "boundary.bin").open("wb") as file:
        file.truncate(10 * 1024 * 1024)
    with (workspace / "oversize.ts").open("wb") as file:
        file.truncate(10 * 1024 * 1024 + 1)
    assert repo.checkpoint(PRE_TURN)
    assert set(_platform_git(repo, "ls-tree", "-r", "--name-only", "HEAD").stdout.splitlines()) == {
        "source.ts", "screenshot.png", "small.mp4", "boundary.bin",
    }

    video = workspace / "render [final].mp4"
    with video.open("wb") as file:
        file.write(b"video")
        file.truncate(100 * 1024 * 1024)
    # A Git clean filter would see the file before hashing, even if a later
    # reset hid the blob from the tree. Fail immediately if Git tries to add it.
    (workspace / ".gitattributes").write_text("render*.mp4 filter=never-read\n")
    _platform_git(repo, "config", "filter.never-read.required", "true")
    _platform_git(repo, "config", "filter.never-read.clean", "exit 1")
    source.write_text("second")
    assert repo.checkpoint(POST_TURN)
    assert not repo.checkpoint(PRE_TURN)
    assert _platform_git(repo, "show", "HEAD:source.ts").stdout == "second"
    before = video.stat()
    result = _native_git(workspace, "restore", "--source=HEAD", "--", video.name, check=False)
    assert result.returncode != 0 and "pathspec" in result.stderr
    assert video.stat().st_size == before.st_size
    assert video.stat().st_mtime_ns == before.st_mtime_ns
    with video.open("rb") as file:
        assert file.read(5) == b"video"


def test_snapshot_carries_forward_legacy_blobs_without_staging_excluded_changes(resolved_git):
    repo = _repo("ses_legacy_filter", resolved_git)
    workspace = _workspace(repo.session_id)
    source = workspace / "source.ts"
    source.write_text("before")
    video = workspace / "media.bin"
    video.write_text("original")
    artifact = workspace / "nested" / ".cache" / "output"
    artifact.parent.mkdir(parents=True)
    artifact.write_text("old output")
    # Simulate an existing checkpoint predating the exclusions.
    repo._ensure_repository()
    repo._ensure_platform_config()
    (workspace / ".gitattributes").write_text("media.bin filter=never-read\n")
    repo._run_checked(["add", "-A"])
    repo._run_checked(["commit", "-m", "legacy"])
    old = _platform_git(repo, "rev-parse", "HEAD").stdout.strip()
    video.write_text("pending staged change")
    artifact.write_text("new output")
    repo._run_checked(["add", "-A"])
    with video.open("wb") as file:
        file.truncate(10 * 1024 * 1024 + 1)
    _platform_git(repo, "config", "filter.never-read.required", "true")
    _platform_git(repo, "config", "filter.never-read.clean", "exit 1")
    source.write_text("after")
    assert repo.checkpoint(POST_TURN)
    assert _platform_git(repo, "rev-parse", "HEAD^").stdout.strip() == old
    assert _platform_git(repo, "diff", "--name-only", old, "HEAD").stdout == "source.ts\n"
    assert _platform_git(repo, "show", "HEAD:media.bin").stdout == "original"
    assert _platform_git(repo, "show", "HEAD:nested/.cache/output").stdout == "old output"
    assert video.stat().st_size == 10 * 1024 * 1024 + 1
    assert artifact.read_text() == "new output"
    assert not repo.checkpoint(PRE_TURN)
    _platform_git(repo, "config", "--remove-section", "filter.never-read")
    _native_git(workspace, "restore", f"--source={old}", "--", "media.bin", "nested/.cache/output")
    assert video.read_text() == "original"
    assert artifact.read_text() == "old output"
    video.write_text("small again")
    source.unlink()
    assert repo.checkpoint(POST_TURN)
    assert _platform_git(repo, "show", "HEAD:media.bin").stdout == "small again"
    assert _platform_git(repo, "ls-tree", "HEAD", "source.ts").stdout == ""


@pytest.mark.skipif(os.name == "nt", reason="Windows does not support these POSIX filenames")
def test_snapshot_stages_literal_paths_and_does_not_follow_replaced_directories(resolved_git, tmp_path):
    repo = _repo("ses_literal_paths", resolved_git)
    workspace = _workspace(repo.session_id)
    odd = workspace / ":(glob)★\r\n*"
    odd.write_text("literal")
    (workspace / "folder").mkdir()
    (workspace / "folder" / "item").write_text("before")
    assert repo.checkpoint(PRE_TURN)
    assert _platform_git(repo, "show", f"HEAD:{odd.name}").stdout == "literal"
    other = tmp_path / "external"
    other.mkdir()
    (other / "item").write_text("external")
    shutil.rmtree(workspace / "folder")
    (workspace / "folder").symlink_to(other, target_is_directory=True)
    assert repo.checkpoint(POST_TURN)
    assert _platform_git(repo, "ls-tree", "HEAD", "folder").stdout.startswith("120000 blob ")
    assert (other / "item").read_text() == "external"


def test_snapshot_enforces_output_dirs_even_with_workspace_ignore_negations(resolved_git):
    repo = _repo("ses_output_filter", resolved_git)
    workspace = _workspace(repo.session_id)
    (workspace / ".gitignore").write_text("!*/\n!**/bundle.js\nprivate.txt\n")
    (workspace / "private.txt").write_text("ignored")
    for name in ("dist", "pkg/dist", "pkg/.vite", "pkg/node_modules", "pkg/.cache", "pkg/distribution"):
        directory = workspace / name
        directory.mkdir(parents=True)
        (directory / "bundle.js").write_text("test")
    (workspace / "pkg/package.json").write_text("{}")
    assert repo.checkpoint(PRE_TURN)
    assert _platform_git(repo, "ls-tree", "-r", "--name-only", "HEAD").stdout.splitlines() == [
        ".gitignore", "pkg/distribution/bundle.js", "pkg/package.json",
    ]


def test_old_managed_dist_rule_is_anchored_without_changing_user_ignores(resolved_git):
    repo = _repo("ses_dist_source", resolved_git)
    workspace = _workspace(repo.session_id)
    repo._ensure_repository()
    exclude = repo.gitdir / "info" / "exclude"
    exclude.parent.mkdir(exist_ok=True)
    exclude.write_bytes(b"# custom\r\nuser.tmp\r\nnode_modules/\ndist/\n.vite/\n# after\n")
    (workspace / "user.tmp").write_text("ignored")
    chart = workspace / "src/components/dist/Chart.tsx"
    chart.parent.mkdir(parents=True)
    chart.write_text("v1")
    for directory, marker in (("lib", "Cargo.toml"), ("tool", "pyproject.toml")):
        output = workspace / directory / "dist"
        output.mkdir(parents=True)
        (output / "build").write_text("output")
        (output.parent / marker).write_text("# package")
    assert repo.checkpoint(PRE_TURN)
    assert _platform_git(repo, "ls-tree", "-r", "--name-only", "HEAD").stdout.splitlines() == [
        "lib/Cargo.toml", "src/components/dist/Chart.tsx", "tool/pyproject.toml",
    ]
    migrated = exclude.read_bytes()
    assert migrated.startswith(b"# custom\r\nuser.tmp\r\nnode_modules/\n/dist/\n.vite/\n# after\n")
    chart.write_text("second")
    assert repo.checkpoint(POST_TURN)
    assert _platform_git(repo, "show", "HEAD:src/components/dist/Chart.tsx").stdout == "second"
    assert exclude.read_bytes() == migrated


@pytest.mark.parametrize("ignore_case", [True, False])
def test_snapshot_matches_git_directory_case_policy(resolved_git, ignore_case):
    repo = _repo("ses_output_case", resolved_git)
    workspace = _workspace(repo.session_id)
    repo._ensure_repository()
    _platform_git(repo, "config", "core.ignorecase", str(ignore_case).lower())
    (workspace / ".gitignore").write_text("!*/\n!**/out\n")
    for name in ("Node_Modules", "Dist", ".Vite", ".Cache"):
        (workspace / name).mkdir()
        (workspace / name / "out").write_text("test")
    assert repo.checkpoint(PRE_TURN)
    files = _platform_git(repo, "ls-tree", "-r", "--name-only", "HEAD").stdout.splitlines()
    assert len(files) == (1 if ignore_case else 5)


def test_clean_snapshot_skips_python_scan_and_index_work(resolved_git, monkeypatch):
    repo = _repo("ses_clean_fast_path", resolved_git)
    workspace = _workspace(repo.session_id)
    source = workspace / "source.ts"
    source.write_text("v1")
    assert repo.checkpoint(PRE_TURN)
    commands = []
    run = repo._run_checked
    lstat = Path.lstat

    def record(args, **kwargs):
        commands.append(args[0])
        return run(args, **kwargs)

    def guarded_lstat(path, *args, **kwargs):
        assert path != source
        return lstat(path, *args, **kwargs)

    monkeypatch.setattr(repo, "_run_checked", record)
    monkeypatch.setattr(Path, "lstat", guarded_lstat)
    assert not repo.checkpoint(POST_TURN)
    assert not {"update-index", "write-tree"}.intersection(commands)


def test_snapshot_tolerates_disappearing_file_and_nested_repository(resolved_git, monkeypatch, caplog):
    repo = _repo("ses_vanish", resolved_git)
    workspace = _workspace(repo.session_id)
    source = workspace / "source.ts"
    nested = workspace / "sub"
    nested.write_text("old")
    assert repo.checkpoint(PRE_TURN)
    nested.unlink()
    nested.mkdir()
    _native_git(nested, "init")
    gone = workspace / "transient"
    gone.write_text("temp")
    source.write_text("saved")
    run = repo._run_checked

    def vanish(args, **kwargs):
        if args[0] == "update-index" and "--add" in args:
            gone.unlink()
        return run(args, **kwargs)

    monkeypatch.setattr(repo, "_run_checked", vanish)
    assert repo.checkpoint(POST_TURN)
    assert not gone.exists()
    assert _platform_git(repo, "show", "HEAD:source.ts").stdout == "saved"
    assert _platform_git(repo, "show", "HEAD:sub").stdout == "old"
    assert "nested Git repository" in caplog.text


def test_shadow_legacy_large_file_and_deleted_output_have_distinct_deletion_rules(resolved_git):
    repo = _repo("ses_shadow_legacy", resolved_git)
    workspace = _workspace(repo.session_id)
    _native_git(workspace, "init")
    source = workspace / "source.ts"
    source.write_text("user index")
    _native_git(workspace, "add", "source.ts")
    user_index = (workspace / ".git/index").read_bytes()
    video = workspace / "video.mp4"
    with video.open("wb") as file:
        file.write(b"old")
        file.truncate(11 * 1024 * 1024)
    os.utime(video, (100, 100))
    output = workspace / "dist/out.js"
    output.parent.mkdir()
    output.write_text("old output")
    repo._ensure_repository()
    repo._ensure_platform_config()
    repo._run_checked(["add", "-A"])
    repo._run_checked(["commit", "-m", "legacy"])
    original = _platform_git(repo, "rev-parse", "HEAD:video.mp4").stdout
    with video.open("r+b") as file:
        file.write(b"new")
    (workspace / ".gitattributes").write_text("*.mp4 filter=never-read\n")
    _platform_git(repo, "config", "filter.never-read.required", "true")
    _platform_git(repo, "config", "filter.never-read.clean", "exit 1")
    output.unlink()
    source.write_text("changed")
    assert repo.checkpoint(PRE_TURN)
    assert _platform_git(repo, "rev-parse", "HEAD:video.mp4").stdout == original
    video.unlink()
    assert repo.checkpoint(POST_TURN)
    assert _platform_git(repo, "ls-tree", "HEAD", "video.mp4").stdout == ""
    assert _platform_git(repo, "show", "HEAD:dist/out.js").stdout == "old output"
    assert (workspace / ".git/index").read_bytes() == user_index
    _platform_git(repo, "config", "--remove-section", "filter.never-read")
    _platform_git(repo, "restore", "--source=HEAD~2", "--", "video.mp4")
    with video.open("rb") as file:
        assert file.read(3) == b"old"
    assert video.stat().st_size == 11 * 1024 * 1024


def test_native_restore_is_recorded_as_a_forward_post_turn_commit(resolved_git):
    session_id = "ses_restore"
    workspace = _workspace(session_id)
    target = workspace / "page.txt"
    target.write_text("v1\n", encoding="utf-8")
    repo = _repo(session_id, resolved_git)
    repo.checkpoint(PRE_TURN)
    target.write_text("v2\n", encoding="utf-8")
    repo.checkpoint(POST_TURN, message="write v2")
    v2_head = _platform_git(repo, "rev-parse", "HEAD").stdout.strip()

    _native_git(workspace, "restore", "--source=HEAD~1", "--", "page.txt")
    assert repo.checkpoint(POST_TURN, message="restore v1") is True

    assert target.read_text(encoding="utf-8") == "v1\n"
    assert _platform_git(repo, "rev-parse", "HEAD^").stdout.strip() == v2_head
    assert _platform_git(repo, "log", "-1", "--format=%s").stdout.strip() == "restore v1"


@pytest.mark.parametrize("self_managed", [False, True])
def test_skill_status_drives_native_restore_without_changing_user_history(resolved_git, self_managed):
    session_id = "ses_skill_restore"
    workspace = _workspace(session_id)
    target = workspace / "page.txt"
    target.write_text("first\n")
    if self_managed:
        _native_git(workspace, "init", "--initial-branch=trunk")
        _native_git(workspace, "add", "page.txt")
        # Only the fixture's initial commit writes user history. Don't let it
        # launch background maintenance that mutates .git across the snapshots.
        _native_git(
            workspace, "-c", "maintenance.auto=false", "-c", "user.name=fixture",
            "-c", "user.email=fixture@example.test", "commit", "-m", "baseline",
        )
    user_git = workspace / ".git"
    before = {str(path.relative_to(user_git)): path.read_bytes() for path in user_git.rglob("*") if path.is_file()} if self_managed else None
    repo = _repo(session_id, resolved_git)
    assert repo.checkpoint(PRE_TURN)
    target.write_text("second\n")
    assert repo.checkpoint(POST_TURN, message="second")
    head = _platform_git(repo, "rev-parse", "HEAD").stdout.strip()

    status = show_history_status(session_id)
    assert status["mode"] == ("self-managed" if self_managed else "managed")
    assert Path(status["git_dir"]).resolve() == repo.gitdir.resolve()
    if self_managed:
        _platform_git(repo, "log", "-1")
        _platform_git(repo, "restore", "--source=HEAD~1", "--", "page.txt")
    else:
        actual_git = _native_git(workspace, "rev-parse", "--absolute-git-dir").stdout.strip()
        assert Path(actual_git).resolve() == Path(status["git_dir"]).resolve()
        _native_git(workspace, "log", "-1")
        _native_git(workspace, "restore", "--source=HEAD~1", "--", "page.txt")
    assert target.read_text() == "first\n"
    assert _platform_git(repo, "rev-parse", "HEAD").stdout.strip() == head
    assert repo.checkpoint(POST_TURN, message="restore first")
    assert _platform_git(repo, "rev-parse", "HEAD^").stdout.strip() == head
    if self_managed:
        assert {str(path.relative_to(user_git)): path.read_bytes() for path in user_git.rglob("*") if path.is_file()} == before


def test_main_rewind_is_converted_to_a_forward_commit(resolved_git):
    session_id = "ses_rewind"
    workspace = _workspace(session_id)
    target = workspace / "page.txt"
    target.write_text("v1\n", encoding="utf-8")
    repo = _repo(session_id, resolved_git)
    repo.checkpoint(PRE_TURN)
    target.write_text("v2\n", encoding="utf-8")
    repo.checkpoint(POST_TURN, message="write v2")
    v2_head = _platform_git(repo, "rev-parse", "HEAD").stdout.strip()

    _native_git(workspace, "reset", "--hard", "HEAD~1")
    assert _native_git(workspace, "rev-parse", "HEAD").stdout.strip() != v2_head
    assert repo.checkpoint(POST_TURN, message="recover after reset") is True

    assert target.read_text(encoding="utf-8") == "v1\n"
    assert _platform_git(repo, "rev-parse", "HEAD^").stdout.strip() == v2_head
    assert _platform_git(repo, "rev-parse", "refs/avibe/checkpoint-main").stdout.strip() == _platform_git(
        repo, "rev-parse", "HEAD"
    ).stdout.strip()


def test_detached_head_and_stale_index_lock_self_heal(resolved_git):
    session_id = "ses_heal"
    workspace = _workspace(session_id)
    target = workspace / "page.txt"
    target.write_text("v1\n", encoding="utf-8")
    repo = _repo(session_id, resolved_git)
    repo.checkpoint(PRE_TURN)
    _native_git(workspace, "checkout", "--detach", "HEAD")
    lock = repo.gitdir / "index.lock"
    lock.write_text("stale", encoding="utf-8")
    old = time.time() - show_git.STALE_INDEX_LOCK_SECONDS - 5
    os.utime(lock, (old, old))
    target.write_text("v2\n", encoding="utf-8")

    assert repo.checkpoint(POST_TURN, message="heal history") is True
    assert not lock.exists()
    assert _platform_git(repo, "symbolic-ref", "HEAD").stdout.strip() == "refs/heads/main"
    assert _platform_git(repo, "show", "HEAD:page.txt").stdout == "v2\n"


def test_dangling_managed_pointer_reinitializes_and_adopts(resolved_git, tmp_path):
    session_id = "ses_dangling"
    workspace = _workspace(session_id)
    (workspace / "page.txt").write_text("recovered\n", encoding="utf-8")
    stale = tmp_path / "old-home" / "show-git" / f"{session_id}.git"
    pointer = workspace / ".git"
    pointer.write_text(f"gitdir: {stale}\n", encoding="utf-8")
    repo = _repo(session_id, resolved_git)

    assert repo.checkpoint(PRE_TURN) is True
    assert pointer.read_text(encoding="utf-8") == f"gitdir: {repo.gitdir.resolve()}\n"
    assert repo.gitdir.is_dir()
    assert _platform_git(repo, "show", "HEAD:page.txt").stdout == "recovered\n"
    assert _platform_git(repo, "log", "-1", "--format=%s").stdout.strip() == "adopt existing workspace"


def test_low_space_defers_pack_and_retries_without_losing_a_checkpoint(resolved_git, monkeypatch):
    workspace = _workspace()
    repo = _repo("ses_show_git", resolved_git)
    monkeypatch.setattr(show_git, "MAX_GITDIR_BYTES", 1)
    for index in range(6):
        (workspace / "page.txt").write_text(str(index))
        repo.checkpoint(POST_TURN)
    head = _platform_git(repo, "rev-parse", "HEAD").stdout
    with monkeypatch.context() as limited:
        limited.setattr(shutil, "disk_usage", lambda path: SimpleNamespace(free=1))
        repo.maintain()
    assert _platform_git(repo, "rev-parse", "HEAD").stdout == head
    assert _commit_count(repo) == 6
    assert not list((repo.gitdir / "objects/pack").glob("*.pack"))
    assert not repo.checkpoint(POST_TURN)
    repo.maintain()
    assert _commit_count(repo) == 5
    assert _platform_git(repo, "show", "HEAD:page.txt").stdout == "5"


def test_maintenance_quiet_period_wakes_on_new_turn_and_stop(resolved_git, monkeypatch):
    sid = "ses_not_idle"
    workspace = _workspace(sid)
    (workspace / "page.txt").write_text("content\n")
    calls = []
    monkeypatch.setattr(ShowGitRepository, "maintain", lambda repo: calls.append(repo.session_id))
    monkeypatch.setattr(show_git, "load_turn_checkpoint_context", lambda *a, **kw: TurnCheckpointContext())
    bus = InboxEventBus()
    service = ShowGitCheckpointService(resolved_git)
    service.start(bus)
    try:
        assert show_git.MAINTENANCE_QUIET_SECONDS == 600
        bus.publish("turn.end", {"session_id": sid})
        assert service._worker.drain(5)
        assert sid in service._scheduled
        bus.publish("turn.start", {"session_id": sid})
        assert service._maintenance.drain(2)  # Must wake before the ten-minute deadline.
        bus.publish("turn.end", {"session_id": sid})
        assert service._worker.drain(5)
        assert sid in service._scheduled
    finally:
        started = time.monotonic()
        service.stop()
    assert time.monotonic() - started < 3
    assert not calls


@pytest.mark.skipif(os.name != "posix", reason="bundled Git process groups")
@pytest.mark.parametrize("after_publish", [False, True])
@pytest.mark.asyncio
async def test_maintenance_yields_to_its_page_then_retries_when_quiet(resolved_git, monkeypatch, tmp_path, after_publish):
    sid = "ses_packing"
    target = _workspace(sid) / "page.txt"
    repo = _repo(sid, resolved_git)
    for index in range(6):
        target.write_text(str(index))
        repo.checkpoint(POST_TURN)
    old = _platform_git(repo, "rev-parse", "HEAD").stdout
    monkeypatch.setattr(show_git, "MAX_COMMITS" if after_publish else "MAX_GITDIR_BYTES", 5)
    monkeypatch.setattr(show_git, "MAINTENANCE_QUIET_SECONDS", 0.1)
    monkeypatch.setattr(show_git, "load_turn_checkpoint_context", lambda *a, **kw: TurnCheckpointContext())
    # Hold just the first pack in a real child of the Git process. A directory
    # diff must not misidentify another writer's temporary file as ours.
    pack = repo.gitdir / "objects/pack"
    owned = pack / "tmp_pack_123abc"
    foreign = pack / "tmp_pack_456def"
    child = tmp_path / "pack.py"
    child.write_text("import sys, time\nf = open(sys.argv[1], 'xb')\nf.write(b'partial')\nf.flush()\ntime.sleep(8)\n")
    popen = subprocess.Popen
    attempts = []

    def hold_first_pack(command, *args, **kwargs):
        if "repack" in command:
            attempts.append("repack")
            if len(attempts) == 1:
                command = [sys.executable, "-c", "import subprocess, sys; subprocess.run(sys.argv[1:], check=True)",
                           sys.executable, str(child), str(owned)]
        elif "gc" in command:
            attempts.append(command[-1])
            if len(attempts) == 1:
                command = [sys.executable, "-c", "import subprocess, sys; subprocess.run(sys.argv[1:], check=True)",
                           sys.executable, str(child), str(owned)]
        return popen(command, *args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", hold_first_pack)
    bus = InboxEventBus()
    service = ShowGitCheckpointService(resolved_git)
    service.start(bus)
    try:
        bus.publish("turn.end", {"session_id": sid})
        assert await asyncio.to_thread(service._worker.drain, 5)
        assert not attempts

        async def wait_for_pack():
            while not owned.exists():
                await asyncio.sleep(0.01)

        await asyncio.wait_for(wait_for_pack(), 5)
        foreign.write_bytes(b"unrelated")
        bus.publish("turn.start", {"session_id": sid})
        assert await asyncio.wait_for(service.wait_for_turn_start(sid), 3)
        assert not owned.exists() and foreign.read_bytes() == b"unrelated"
        foreign.unlink()
        head = _platform_git(repo, "rev-parse", "HEAD").stdout
        assert (head != old) == after_publish
        assert _platform_git(repo, "rev-parse", "refs/avibe/checkpoint-main").stdout == head
        assert _commit_count(repo) == (5 if after_publish else 6)
        bus.publish("turn.end", {"session_id": sid})
        assert await asyncio.to_thread(service._worker.drain, 5)
        assert await asyncio.to_thread(service._maintenance.drain, 5)
        expected = ["--prune=now"] * 2 if after_publish else ["repack", "repack", "--prune=now"]
        assert attempts == expected
        assert _commit_count(repo) == 5
        assert target.read_text() == "5"
        assert _platform_git(repo, "cat-file", "-e", old.strip(), check=False).returncode != 0
    finally:
        service.stop()


@pytest.mark.asyncio
async def test_maintenance_holds_only_its_own_page_and_preserves_turn_order(resolved_git, monkeypatch):
    slow, other = "ses_packing", "ses_unrelated"
    target = _workspace(slow) / "page.txt"
    target.write_text("before")
    _workspace(other)
    (_workspace(other) / "page.txt").write_text("other\n")
    entered, release = threading.Event(), threading.Event()
    calls = []
    links = []

    def held(repo):
        calls.append(repo.session_id)
        if repo.session_id == slow:
            entered.set()
            assert repo.interrupted.wait(5)
            assert release.wait(10)  # Simulate Git releasing its locks before PRE.

    monkeypatch.setattr(show_git, "MAINTENANCE_QUIET_SECONDS", 0)
    monkeypatch.setattr(ShowGitRepository, "maintain", held)
    monkeypatch.setattr(show_git, "load_turn_checkpoint_context", lambda *a, **kw: TurnCheckpointContext())
    service = ShowGitCheckpointService(resolved_git)
    monkeypatch.setattr(service, "_link_message", lambda platform, message, sid, scope_id=None: links.append(sid))
    bus = InboxEventBus()
    service.start(bus)
    try:
        bus.publish("turn.start", {"session_id": slow})
        await service.wait_for_turn_start(slow)
        assert not entered.is_set()
        bus.publish("turn.end", {"session_id": slow})
        assert await asyncio.to_thread(entered.wait, 5)
        target.write_text("during pack")
        bus.publish("turn.start", {"session_id": slow})
        waiting = asyncio.create_task(service.wait_for_turn_start(slow))
        context = SimpleNamespace(platform="slack", channel_id="C1", user_id="U1", message_id="m1", platform_specific={})
        service.begin_turn(SimpleNamespace(_session_id_from_context=lambda _: other), context)
        assert await asyncio.wait_for(service.wait_for_turn_start(other), 5)
        assert links == [other]
        assert _commit_count(_repo(other, resolved_git)) == 1
        assert not waiting.done()
        assert _commit_count(_repo(slow, resolved_git)) == 1
        service.end_turn(context)
        release.set()
        assert await asyncio.wait_for(waiting, 5)
        assert _platform_git(_repo(slow, resolved_git), "show", "HEAD:page.txt").stdout == "during pack"
        target.write_text("after")
        bus.publish("turn.end", {"session_id": slow})
    finally:
        release.set()
        service.stop()
    repo = _repo(slow, resolved_git)
    assert _commit_count(repo) == 3
    assert _platform_git(repo, "show", "HEAD:page.txt").stdout == "after"
    assert calls[0] == slow


def test_pack_shared_versions_before_dropping_any_history(resolved_git, monkeypatch):
    workspace = _workspace()
    repo = _repo("ses_show_git", resolved_git)
    payload = os.urandom(64 * 1024)
    for index in range(8):
        (workspace / "asset.bin").write_bytes(payload + bytes([index]))
        repo.checkpoint(POST_TURN)
    head = _platform_git(repo, "rev-parse", "HEAD").stdout
    # Loose versions total >512 KiB; delta packing fits all of them.
    monkeypatch.setattr(show_git, "MAX_GITDIR_BYTES", 256 * 1024)
    repo.maintain()
    assert _commit_count(repo) == 8
    assert _platform_git(repo, "rev-parse", "HEAD").stdout == head
    assert int(_platform_git(repo, "rev-list", "--disk-usage", "--objects", "HEAD").stdout) < 256 * 1024


def _count_loose_via_git(repo: ShowGitRepository) -> int:
    for line in _platform_git(repo, "count-objects", "-v").stdout.splitlines():
        if line.startswith("count: "):
            return int(line.split(": ", 1)[1].strip())
    raise AssertionError("missing count line in git count-objects -v")


def test_maintain_losslessly_packs_accumulated_loose_objects_under_limits(resolved_git, monkeypatch, tmp_path):
    """300 incremental HTML/JS/CSS commits under MAX_COMMITS/MAX_GITDIR_BYTES pack losslessly."""
    session_id = "ses_loose_pack_bench"
    _workspace(session_id)
    repo = _repo(session_id, resolved_git)
    repo._ensure_repository()
    repo._ensure_platform_config()
    repo._ensure_empty_hooks_dir()
    repo._ensure_platform_excludes()

    base_html = (
        '<!doctype html>\n<html><head><title>Dashboard</title>'
        '<link rel="stylesheet" href="styles.css"></head><body>\n'
        + "\n".join(
            f'<section id="card-{j}"><h2>Metric {j}</h2>'
            f"<p>Value and explanation for card {j} in the Show Page dashboard layout.</p></section>"
            for j in range(120)
        )
        + '\n<script src="app.js"></script></body></html>\n'
    )
    base_css = (
        "\n".join(
            f".card-{j} {{ display: flex; padding: {8 + (j % 8)}px; "
            "border-radius: 8px; background: #1a1b26; color: #c0caf5; }}"
            for j in range(150)
        )
        + "\n"
    )
    base_js = (
        "\n".join(
            f"function renderCard{j}(state) {{ return `Card {j}: ${{state.v}} (${{state.label}})`; }}"
            for j in range(150)
        )
        + "\n"
    )

    stream: list[str] = []
    for index in range(1, 301):
        html = base_html.replace("<title>Dashboard</title>", f"<title>Dashboard v{index}</title>")
        css = base_css + (f"/* iter {index} */\n.badge-{index} {{ opacity: 0.9; }}\n" if index % 3 == 0 else "")
        js = base_js + f"// revision {index}\nwindow.__SHOW_REV = {index};\n"
        msg = (
            f"iteration {index}\n\n"
            f"Avibe-Session: {session_id}\n"
            f"Avibe-Run: run-{index}\n"
            "Avibe-Checkpoint: post-turn"
        )
        stream.append("commit refs/heads/main\n")
        stream.append(f"mark :{index}\n")
        stream.append(f"committer avibe-checkpoint <checkpoint@avibe.local> {1700000000 + index * 60} +0000\n")
        stream.append(f"data {len(msg.encode('utf-8'))}\n{msg}\n")
        if index > 1:
            stream.append(f"from :{index - 1}\n")
        for filename, content in (("index.html", html), ("styles.css", css), ("app.js", js)):
            encoded = content.encode("utf-8")
            stream.append(f"M 100644 inline {filename}\ndata {len(encoded)}\n{content}\n")

    subprocess.run(
        [str(repo.git.path), f"--git-dir={repo.gitdir}", "fast-import", "--quiet"],
        input="".join(stream),
        text=True,
        check=True,
        capture_output=True,
    )
    # Move fast-import packs out and unpack them into loose objects, matching per-turn commits.
    for pack in list((repo.gitdir / "objects/pack").glob("*.pack")):
        moved = tmp_path / pack.name
        shutil.move(str(pack), str(moved))
        for ext in (".idx", ".rev"):
            sidecar = pack.with_suffix(ext)
            if sidecar.exists():
                sidecar.unlink()
        with moved.open("rb") as pack_file:
            subprocess.run(
                [str(repo.git.path), f"--git-dir={repo.gitdir}", "unpack-objects", "-q"],
                stdin=pack_file,
                check=True,
            )

    repo._record_main_anchor()
    _platform_git(repo, "tag", "saved-restore-point", "HEAD~250")

    commits_and_trees_before = _platform_git(repo, "rev-list", "--format=%H %T", "refs/heads/main").stdout
    saved_tag_before = _platform_git(repo, "rev-parse", "saved-restore-point").stdout.strip()
    anchor_before = _platform_git(repo, "rev-parse", "refs/avibe/checkpoint-main").stdout.strip()
    sample_revs = ("HEAD~299", "HEAD~150", "HEAD")
    sample_files_before = {
        (rev, name): _platform_git(repo, "show", f"{rev}:{name}").stdout
        for rev in sample_revs
        for name in ("index.html", "styles.css", "app.js")
    }

    stats_before = repo._gitdir_stats()
    assert stats_before is not None
    size_before, loose_before = stats_before
    assert loose_before == _count_loose_via_git(repo)
    assert loose_before >= show_git.MAX_LOOSE_OBJECTS_BEFORE_PACK
    assert size_before <= show_git.MAX_GITDIR_BYTES
    assert _commit_count(repo) == 300
    assert not list((repo.gitdir / "objects/pack").glob("*.pack"))

    trim_called = []
    monkeypatch.setattr(repo, "_trim_local_history", lambda: trim_called.append(True) or False)

    repo.maintain()

    assert not trim_called
    stats_after = repo._gitdir_stats()
    assert stats_after is not None
    size_after, loose_after = stats_after
    assert loose_after == 0
    assert _count_loose_via_git(repo) == 0
    assert list((repo.gitdir / "objects/pack").glob("*.pack"))
    assert list((repo.gitdir / "objects/pack").glob("*.idx"))
    assert size_after < size_before * 0.5

    assert _platform_git(repo, "rev-list", "--format=%H %T", "refs/heads/main").stdout == commits_and_trees_before
    assert _platform_git(repo, "rev-parse", "saved-restore-point").stdout.strip() == saved_tag_before
    assert _platform_git(repo, "rev-parse", "refs/avibe/checkpoint-main").stdout.strip() == anchor_before
    for (rev, name), expected_text in sample_files_before.items():
        assert _platform_git(repo, "show", f"{rev}:{name}").stdout == expected_text

    # Subsequent maintain() must be a no-op until loose objects reach threshold again.
    collect_calls = []
    monkeypatch.setattr(repo, "_collect_history", lambda **kw: collect_calls.append(kw))
    repo.maintain()
    assert not collect_calls


def test_consolidation_keeps_unreachable_objects_loose(resolved_git, monkeypatch):
    workspace = _workspace("ses_consolidate_orphan")
    repo = _repo("ses_consolidate_orphan", resolved_git)
    for index in range(4):
        (workspace / "page.txt").write_text(f"version {index}\n", encoding="utf-8")
        repo.checkpoint(POST_TURN)
    orphan_oid = subprocess.run(
        [str(repo.git.path), f"--git-dir={repo.gitdir}", "hash-object", "-w", "--stdin"],
        input="unreachable restore artifact\n",
        text=True,
        check=True,
        capture_output=True,
    ).stdout.strip()
    _platform_git(repo, "update-ref", "refs/avibe/test-orphan", orphan_oid)
    _platform_git(repo, "repack", "-a", "-d")
    _platform_git(repo, "update-ref", "-d", "refs/avibe/test-orphan")
    orphan_path = repo.gitdir / "objects" / orphan_oid[:2] / orphan_oid[2:]
    assert not orphan_path.exists()
    monkeypatch.setattr(show_git, "MAX_GITDIR_BYTES", 1)

    repo.maintain()

    assert _platform_git(repo, "cat-file", "-p", orphan_oid).stdout == "unreachable restore artifact\n"
    assert _platform_git(repo, "cat-file", "-e", orphan_oid).returncode == 0
    assert _commit_count(repo) == 4


def test_maintain_skips_lossless_pack_below_threshold_or_low_disk_space(resolved_git, monkeypatch):
    workspace = _workspace("ses_loose_guards")
    repo = _repo("ses_loose_guards", resolved_git)
    for index in range(4):
        (workspace / "page.txt").write_text(f"version {index}\n", encoding="utf-8")
        repo.checkpoint(POST_TURN)

    # Aged unreachable loose object must never be pruned by lossless packing.
    orphan_payload = "aged unreachable restore artifact\n"
    orphan_oid = subprocess.run(
        [str(repo.git.path), f"--git-dir={repo.gitdir}", "hash-object", "-w", "--stdin"],
        input=orphan_payload,
        text=True,
        check=True,
        capture_output=True,
    ).stdout.strip()
    orphan_path = repo.gitdir / "objects" / orphan_oid[:2] / orphan_oid[2:]
    old_ts = time.time() - 60 * 86400
    os.utime(orphan_path, (old_ts, old_ts))

    # Non-object temp files under objects/xx/ must not count toward loose objects.
    temp_fanout = repo.gitdir / "objects" / "ab"
    temp_fanout.mkdir(parents=True, exist_ok=True)
    (temp_fanout / "tmp_obj_123abc").write_bytes(b"partial")

    stats = repo._gitdir_stats()
    assert stats is not None
    _, loose_count = stats
    assert loose_count == _count_loose_via_git(repo)
    assert 0 < loose_count < show_git.MAX_LOOSE_OBJECTS_BEFORE_PACK

    collect_calls = []
    real_collect = repo._collect_history
    monkeypatch.setattr(
        repo,
        "_collect_history",
        lambda *, prune, consolidate=False: (collect_calls.append(prune), real_collect(prune=prune, consolidate=consolidate)),
    )
    trim_calls = []
    monkeypatch.setattr(repo, "_trim_local_history", lambda: trim_calls.append(True) or False)

    # Strictly below threshold: never packs.
    monkeypatch.setattr(show_git, "MAX_LOOSE_OBJECTS_BEFORE_PACK", loose_count + 1)
    repo.maintain()
    assert not collect_calls
    assert not list((repo.gitdir / "objects/pack").glob("*.pack"))

    # At exact threshold, but insufficient disk headroom: skips packing cleanly.
    monkeypatch.setattr(show_git, "MAX_LOOSE_OBJECTS_BEFORE_PACK", loose_count)
    with monkeypatch.context() as limited:
        limited.setattr(shutil, "disk_usage", lambda _path: SimpleNamespace(free=1))
        repo.maintain()
    assert not collect_calls
    assert not list((repo.gitdir / "objects/pack").glob("*.pack"))

    # With normal headroom at exact threshold: packs losslessly without trimming or pruning.
    head_before = _platform_git(repo, "rev-parse", "HEAD").stdout.strip()
    repo.maintain()
    assert collect_calls == [False]
    assert not trim_calls
    assert list((repo.gitdir / "objects/pack").glob("*.pack"))
    assert _platform_git(repo, "rev-parse", "HEAD").stdout.strip() == head_before
    assert _platform_git(repo, "cat-file", "-p", orphan_oid).stdout == orphan_payload
    assert _commit_count(repo) == 4


@pytest.mark.parametrize("mode", ["remote", "merge_over_commit_limit"])
def test_maintain_losslessly_packs_with_remote_and_non_linear_history(resolved_git, monkeypatch, mode):
    session_id = f"ses_loose_{mode}"
    workspace = _workspace(session_id)
    repo = _repo(session_id, resolved_git)
    (workspace / "page.txt").write_text("base\n", encoding="utf-8")
    repo.checkpoint(PRE_TURN)

    if mode == "remote":
        _platform_git(repo, "config", "remote.backup.url", "https://example.invalid/show.git")
        for index in range(3):
            (workspace / "page.txt").write_text(f"remote-{index}\n", encoding="utf-8")
            repo.checkpoint(POST_TURN)
    else:
        _platform_git(repo, "checkout", "-b", "side")
        (workspace / "side.txt").write_text("branch change\n", encoding="utf-8")
        _platform_git(repo, "add", "side.txt")
        _platform_git(
            repo,
            "-c", "user.name=t", "-c", "user.email=t@example.test",
            "commit", "-m", "side commit",
        )
        _platform_git(repo, "checkout", "main")
        (workspace / "page.txt").write_text("main change\n", encoding="utf-8")
        repo.checkpoint(POST_TURN)
        _platform_git(
            repo,
            "-c", "user.name=t", "-c", "user.email=t@example.test",
            "merge", "--no-ff", "side", "-m", "merge side",
        )
        repo._record_main_anchor()
        monkeypatch.setattr(show_git, "MAX_COMMITS", 2)

    stats = repo._gitdir_stats()
    assert stats is not None
    _, loose_before = stats
    assert loose_before > 0
    monkeypatch.setattr(show_git, "MAX_LOOSE_OBJECTS_BEFORE_PACK", loose_before)

    head_before = _platform_git(repo, "rev-parse", "HEAD").stdout.strip()
    count_before = _commit_count(repo)

    repo.maintain()

    assert _count_loose_via_git(repo) == 0
    assert list((repo.gitdir / "objects/pack").glob("*.pack"))
    assert _platform_git(repo, "rev-parse", "HEAD").stdout.strip() == head_before
    assert _commit_count(repo) == count_before


@pytest.mark.parametrize("source", ["branch.main.remote", "branch.main.pushRemote", "remote.pushDefault", "tracking", "remotes", "branches"])
def test_remote_without_named_section_still_protects_history(resolved_git, monkeypatch, source):
    workspace = _workspace()
    repo = _repo("ses_show_git", resolved_git)
    repo.checkpoint(PRE_TURN)
    if source == "tracking":
        _platform_git(repo, "update-ref", "refs/remotes/backup/main", "HEAD")
    elif source in ("remotes", "branches"):
        (repo.gitdir / source).mkdir(exist_ok=True)
        (repo.gitdir / source / "backup").write_text("URL: ../backup.git\n" if source == "remotes" else "../backup.git#main\n")
    else:
        _platform_git(repo, "config", source, "../backup.git")
    monkeypatch.setattr(show_git, "MIN_CHECKPOINTS", 1)
    monkeypatch.setattr(show_git, "MAX_COMMITS", 1)
    (workspace / "page.txt").write_text("second")
    assert repo.checkpoint(POST_TURN)
    repo.maintain()
    assert _commit_count(repo) == 2


@pytest.mark.parametrize(("limit", "keep"), [("count", 6), ("size", 6), ("floor", 5)])
def test_trim_keeps_newest_restore_points_and_metadata(resolved_git, monkeypatch, limit, keep):
    workspace = _workspace()
    repo = _repo("ses_show_git", resolved_git)
    target = workspace / "asset.bin"
    versions = [os.urandom(16384) for _ in range(8)]
    for index, content in enumerate(versions):
        target.write_bytes(content)
        repo.checkpoint(POST_TURN, message=f"change {index}", run_id=f"run-{index}")
    # Force a distinct author date so replaying with today's clock cannot pass.
    _platform_git(
        repo, "-c", "user.name=Editor", "-c", "user.email=editor@example.test", "commit",
        "--amend", "--no-edit", "--date=2020-01-02T03:04:05+0530",
    )
    before = _platform_git(repo, "rev-parse", "HEAD").stdout
    _platform_git(repo, "tag", "saved", "HEAD~7")
    _platform_git(repo, "update-ref", "refs/avibe/other", "HEAD~7")
    _platform_git(repo, "update-ref", "refs/avibe/checkpoint-main", "HEAD~1")
    metadata = ["log", "-z", "--format=%T%x00%an%x00%ae%x00%aI%x00%cn%x00%ce%x00%cI%x00%B"]
    expected = _platform_git(repo, *metadata, f"-{keep}").stdout
    if limit == "count":
        monkeypatch.setattr(show_git, "MAX_COMMITS", 6)
    else:
        # Six distinct 16 KiB blobs and their trees fit 104 KiB, seven cannot.
        monkeypatch.setattr(show_git, "MAX_GITDIR_BYTES", 104 * 1024 if limit == "size" else 1)

    assert not repo.checkpoint(PRE_TURN)
    assert _commit_count(repo) == 8  # No maintenance on the turn path.
    repo.maintain()
    assert _commit_count(repo) == keep
    assert _platform_git(repo, *metadata).stdout == expected
    assert target.read_bytes() == versions[-1]
    head = _platform_git(repo, "rev-parse", "HEAD").stdout
    assert head != before
    assert _platform_git(repo, "rev-parse", "refs/avibe/checkpoint-main").stdout == head
    assert _platform_git(repo, "rev-parse", "saved").stdout == _platform_git(repo, "rev-parse", "refs/avibe/other").stdout
    repo.maintain()
    assert _platform_git(repo, "rev-parse", "HEAD").stdout == head
    _platform_git(repo, "restore", f"--source=HEAD~{keep - 1}", "--", "asset.bin")
    assert target.read_bytes() == versions[-keep]


@pytest.mark.parametrize("failure", ["commit-tree", "gc"])
def test_trim_failure_keeps_anchor_and_current_files(resolved_git, monkeypatch, failure):
    workspace = _workspace()
    repo = _repo("ses_show_git", resolved_git)
    monkeypatch.setattr(show_git, "MAX_COMMITS", 5)
    for index in range(5):
        (workspace / "page.txt").write_text(str(index))
        repo.checkpoint(POST_TURN)
    (workspace / "page.txt").write_text("latest")
    run = repo._run_raw

    def fail_command(args, **kwargs):
        if failure in args:
            return subprocess.CompletedProcess(args, 128, "", "trim failed")
        return run(args, **kwargs)

    repo.checkpoint(POST_TURN)
    monkeypatch.setattr(repo, "_run_raw", fail_command)
    with pytest.raises(show_git.ShowGitError, match="trim failed"):
        repo.maintain()
    assert _commit_count(repo) == (6 if failure == "commit-tree" else 5)
    assert (workspace / "page.txt").read_text() == "latest"
    assert _platform_git(repo, "show", "refs/avibe/checkpoint-main:page.txt").stdout == "latest"
    assert _platform_git(repo, "rev-parse", "refs/avibe/checkpoint-main").stdout == _platform_git(repo, "rev-parse", "HEAD").stdout


def test_commit_limit_keeps_existing_checkpoints_without_remote(resolved_git, monkeypatch):
    monkeypatch.setattr(show_git, "MAX_COMMITS", 2)
    session_id = "ses_prune"
    workspace = _workspace(session_id)
    target = workspace / "page.txt"
    target.write_text("v1\n", encoding="utf-8")
    repo = _repo(session_id, resolved_git)
    repo.checkpoint(PRE_TURN)

    target.write_text("v2\n", encoding="utf-8")
    repo.checkpoint(POST_TURN, message="second")
    first = _platform_git(repo, "rev-parse", "HEAD^").stdout
    _platform_git(repo, "tag", "saved", "HEAD^")
    target.write_text("v3\n", encoding="utf-8")
    repo.checkpoint(POST_TURN, message="third", run_id="run-prune")
    repo.maintain()

    assert _commit_count(repo) == 3
    assert _platform_git(repo, "rev-parse", "HEAD~2").stdout == first
    assert _platform_git(repo, "rev-parse", "saved").stdout == first
    assert _platform_git(repo, "show", "HEAD:page.txt").stdout == "v3\n"
    assert _platform_git(repo, "log", "-1", "--format=%s").stdout.strip() == "third"
    assert "Avibe-Run: run-prune" in _head_message(repo)


@pytest.mark.parametrize(
    ("key", "value"),
    [("url", "https://example.invalid/show.git"), ("pushurl", "backup"), ("fetch", "refs/heads/main"), ("tagopt", "--no-tags")],
)
def test_remote_freezes_history_rewrite_but_allows_gc(resolved_git, monkeypatch, key, value):
    monkeypatch.setattr(show_git, "MIN_CHECKPOINTS", 1)
    monkeypatch.setattr(show_git, "MAX_COMMITS", 1)
    session_id = "ses_remote_freeze"
    workspace = _workspace(session_id)
    target = workspace / "page.txt"
    target.write_text("v1\n", encoding="utf-8")
    repo = _repo(session_id, resolved_git)
    repo.checkpoint(PRE_TURN)
    remote_key = f"remote.back.up.{key}"
    if key == "url":
        # git remote also sees repository-local includes.
        _platform_git(repo, "config", "include.path", "remotes.conf")
        (repo.gitdir / "remotes.conf").write_text(f'[remote "back.up"]\nurl = {value}\n')
    else:
        _platform_git(repo, "config", remote_key, value)
    monkeypatch.setenv("GIT_CONFIG", os.devnull)  # An ambient file must not hide the repository's remotes.

    target.write_text("v2\n", encoding="utf-8")
    assert repo.checkpoint(POST_TURN, message="preserve published ancestry") is True
    repo.maintain()
    assert _commit_count(repo) == 2
    assert _platform_git(repo, "config", "--get", remote_key).stdout.strip() == value


def test_remote_maintenance_preserves_offline_worktree(resolved_git, monkeypatch, tmp_path):
    # Even gc --no-prune can remove an unavailable linked worktree's HEAD and refs.
    monkeypatch.setattr(show_git, "MAX_COMMITS", 1)
    workspace = _workspace()
    repo = _repo("ses_show_git", resolved_git)
    repo.checkpoint(PRE_TURN)
    _platform_git(repo, "config", "remote.backup.url", "backup")
    _platform_git(repo, "config", "gc.worktreePruneExpire", "now")
    linked = tmp_path / "linked"
    _platform_git(repo, "worktree", "add", "--detach", str(linked))
    linked.rename(tmp_path / "offline")
    (workspace / "page.txt").write_text("second")
    assert repo.checkpoint(POST_TURN)
    repo.maintain()
    assert _platform_git(repo, "rev-parse", "worktrees/linked/HEAD").stdout == _platform_git(repo, "rev-parse", "HEAD^").stdout


def test_non_utf8_remote_preserves_ancestry_and_tags(resolved_git, monkeypatch):
    # Git accepts byte names. A locale-sensitive regexp can silently miss this remote.
    monkeypatch.setenv("LC_ALL", "en_US.UTF-8")
    monkeypatch.setattr(show_git, "MIN_CHECKPOINTS", 1)
    monkeypatch.setattr(show_git, "MAX_COMMITS", 1)
    workspace = _workspace()
    repo = _repo("ses_show_git", resolved_git)
    repo.checkpoint(PRE_TURN)
    _platform_git(repo, "tag", "before")
    with (repo.gitdir / "config").open("ab") as config:
        config.write(b'[remote "caf\xe9"]\nurl = backup\n')
    (workspace / "page.txt").write_text("new content")
    assert repo.checkpoint(POST_TURN)
    repo.maintain()
    assert _commit_count(repo) == 2
    assert _platform_git(repo, "rev-parse", "before").stdout == _platform_git(repo, "rev-parse", "HEAD^").stdout


@pytest.mark.parametrize("failure", ["config", "repack"])
def test_maintenance_failure_still_anchors_committed_main(resolved_git, monkeypatch, failure):
    monkeypatch.setattr(show_git, "MAX_COMMITS", 1)
    workspace = _workspace()
    repo = _repo("ses_show_git", resolved_git)
    repo.checkpoint(PRE_TURN)
    if failure == "repack":
        _platform_git(repo, "config", "remote.backup.url", "backup")
    (workspace / "page.txt").write_text("new content")
    run = repo._run_raw

    def fail_maintenance(args, **kwargs):
        if failure in args and (failure == "repack" or "--get-regexp" in args):
            return subprocess.CompletedProcess(args, 128, "", "maintenance failed")
        return run(args, **kwargs)

    monkeypatch.setattr(repo, "_run_raw", fail_maintenance)
    repo.checkpoint(POST_TURN)
    with pytest.raises(show_git.ShowGitError, match="maintenance failed"):
        repo.maintain()
    assert _commit_count(repo) == 2
    assert _platform_git(repo, "show", "main:page.txt").stdout == "new content"
    anchor = _platform_git(repo, "rev-parse", "refs/avibe/checkpoint-main").stdout
    assert anchor == _platform_git(repo, "rev-parse", "main").stdout


def test_gitdir_size_limit_catches_up_anchor_without_rewriting_history(resolved_git, monkeypatch):
    session_id = "ses_size_prune"
    workspace = _workspace(session_id)
    (workspace / "page.txt").write_text("stable\n", encoding="utf-8")
    repo = _repo(session_id, resolved_git)
    repo.checkpoint(PRE_TURN)
    (workspace / "page.txt").write_text("stable v2\n", encoding="utf-8")
    repo.checkpoint(POST_TURN, message="second")
    old_head = _platform_git(repo, "rev-parse", "HEAD").stdout.strip()
    _platform_git(repo, "update-ref", "refs/avibe/checkpoint-main", "HEAD^")
    monkeypatch.setattr(show_git, "MAX_GITDIR_BYTES", 1)

    assert repo.checkpoint(POST_TURN, message="unchanged") is False
    repo.maintain()

    assert _platform_git(repo, "rev-parse", "HEAD").stdout.strip() == old_head
    assert _platform_git(repo, "rev-parse", "refs/avibe/checkpoint-main").stdout.strip() == old_head
    assert _commit_count(repo) == 2


def test_platform_git_scrubs_environment_and_ignores_global_hooks(resolved_git, monkeypatch, tmp_path):
    session_id = "ses_isolated_git"
    workspace = _workspace(session_id)
    (workspace / "page.txt").write_text("isolated\n", encoding="utf-8")
    malicious_hooks = tmp_path / "hooks"
    malicious_hooks.mkdir()
    marker = tmp_path / "hook-ran"
    hook = malicious_hooks / "pre-commit"
    hook.write_text(f"#!/bin/sh\ntouch '{marker}'\n", encoding="utf-8")
    hook.chmod(0o755)
    malicious_config = tmp_path / "gitconfig"
    malicious_config.write_text(
        "[user]\n\tname = ambient-user\n\temail = ambient@example.test\n"
        f"[core]\n\thooksPath = {malicious_hooks}\n"
        "[commit]\n\tgpgsign = true\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "poison.git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(tmp_path / "poison-worktree"))
    monkeypatch.setenv("GIT_INDEX_FILE", str(tmp_path / "poison-index"))
    monkeypatch.setenv("GIT_OBJECT_DIRECTORY", str(tmp_path / "poison-objects"))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(malicious_config))
    captured = []
    real_run = subprocess.run

    def recording_run(command, **kwargs):
        env = dict(kwargs.get("env") or {})
        captured.append(
            (
                command,
                {
                    "GIT_CONFIG_GLOBAL": env.get("GIT_CONFIG_GLOBAL"),
                    "GIT_CONFIG_SYSTEM": env.get("GIT_CONFIG_SYSTEM"),
                    **{key: key in env for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY")},
                },
            )
        )
        return real_run(command, **kwargs)

    monkeypatch.setattr(show_git.subprocess, "run", recording_run)
    repo = _repo(session_id, resolved_git)

    assert repo.checkpoint(PRE_TURN) is True
    platform_calls = list(captured)
    monkeypatch.setattr(show_git.subprocess, "run", real_run)
    assert not marker.exists()
    _platform_git(repo, "config", "core.hooksPath", str(malicious_hooks))
    (workspace / "page.txt").write_text("isolated v2\n", encoding="utf-8")
    assert repo.checkpoint(POST_TURN, message="local hooks stay disabled") is True
    assert not marker.exists()
    identity = _platform_git(repo, "log", "-1", "--format=%an|%ae").stdout.strip()
    assert identity == "avibe-checkpoint|checkpoint@avibe.local"
    assert platform_calls
    for command, env in platform_calls:
        assert env["GIT_CONFIG_GLOBAL"] == os.devnull
        assert env["GIT_CONFIG_SYSTEM"] == os.devnull
        assert all(not env[key] for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY"))
        assert "user.name=avibe-checkpoint" in command
        assert "user.email=checkpoint@avibe.local" in command
        assert "commit.gpgsign=false" in command
        assert "gc.auto=0" in command
        assert any(str(part).startswith("core.hooksPath=") for part in command)


def test_turn_event_subscriber_uses_storage_context_without_payload_changes(resolved_git, monkeypatch):
    session_id = "ses_bus"
    workspace = _workspace(session_id)
    (workspace / "page.txt").write_text("content\n")
    calls = []

    class FakeRepository:
        def checkpoint(self, checkpoint, **kwargs):
            calls.append((checkpoint, kwargs))
            return True

    contexts = iter(
        (
            TurnCheckpointContext(message="", run_id="run-event"),
            TurnCheckpointContext(message="driving user message", run_id=None),
        )
    )
    lookups = []

    def load_context(loaded_session_id, **kwargs):
        lookups.append((loaded_session_id, kwargs))
        return next(contexts)

    monkeypatch.setattr(show_git, "load_turn_checkpoint_context", load_context)
    service = ShowGitCheckpointService(resolved_git)
    monkeypatch.setattr(service, "_repository", lambda _session_id: FakeRepository())
    bus = InboxEventBus()
    service.start(bus)

    event = {"session_id": session_id, "turn_id": "turn-current"}
    bus.publish("turn.start", event)
    bus.publish("turn.end", event)
    service.stop()
    bus.publish("turn.end", {"session_id": session_id})

    assert calls == [
        (PRE_TURN, {"run_id": "run-event"}),
        (POST_TURN, {"message": "driving user message", "run_id": "run-event"}),
    ]
    assert lookups == [
        (session_id, {"turn_id": "turn-current"}),
        (session_id, {"turn_id": "turn-current"}),
    ]


def test_turn_event_subscriber_keeps_start_message_when_next_pending_can_arrive(resolved_git, monkeypatch):
    session_id = "ses_bus_cached"
    workspace = _workspace(session_id)
    (workspace / "page.txt").write_text("content\n")
    calls = []

    class FakeRepository:
        def checkpoint(self, checkpoint, **kwargs):
            calls.append((checkpoint, kwargs))
            return True

    lookups = []

    def load_context(_session_id, **kwargs):
        lookups.append(kwargs)
        if kwargs:
            raise AssertionError("turn.end must not select a later pending message")
        return TurnCheckpointContext(message="current driving message", message_id="msg-current")

    monkeypatch.setattr(show_git, "load_turn_checkpoint_context", load_context)
    service = ShowGitCheckpointService(resolved_git)
    monkeypatch.setattr(service, "_repository", lambda _session_id: FakeRepository())
    bus = InboxEventBus()
    service.start(bus)

    bus.publish("turn.start", {"session_id": session_id})
    bus.publish("turn.end", {"session_id": session_id})
    service.stop()

    assert lookups == [{}]
    assert calls == [
        (PRE_TURN, {"run_id": None}),
        (POST_TURN, {"message": "current driving message", "run_id": None}),
    ]


def test_duplicate_turn_events_do_not_create_duplicate_checkpoint_commits(resolved_git, monkeypatch):
    session_id = "ses_bus_duplicate"
    workspace = _workspace(session_id)
    (workspace / "page.txt").write_text("before\n", encoding="utf-8")
    monkeypatch.setattr(
        show_git,
        "load_turn_checkpoint_context",
        lambda _session_id, **_kwargs: TurnCheckpointContext(message="edit page"),
    )
    service = ShowGitCheckpointService(resolved_git)
    bus = InboxEventBus()
    service.start(bus)

    bus.publish("turn.start", {"session_id": session_id})
    bus.publish("turn.start", {"session_id": session_id})
    # The Turn's dispatch waits for its PRE_TURN snapshot before the agent edits.
    asyncio.run(service.wait_for_turn_start(session_id))
    (workspace / "page.txt").write_text("after\n", encoding="utf-8")
    bus.publish("turn.end", {"session_id": session_id})
    bus.publish("turn.end", {"session_id": session_id})
    service.stop()

    repo = _repo(session_id, resolved_git)
    assert _platform_git(repo, "rev-list", "--count", "main").stdout.strip() == "2"
    assert _platform_git(repo, "log", "--format=%s").stdout.splitlines() == [
        "edit page",
        "adopt existing workspace",
    ]


def test_turn_checkpoints_run_off_the_publishing_thread_in_event_order(resolved_git, monkeypatch):
    """#2734: a checkpoint's ``git`` work used to run inside ``bus.publish`` on the
    controller loop, so a slow or hung ``git`` stalled every Session. The publish
    now returns at once; the Turn's dispatch waits for its PRE_TURN snapshot without
    holding the loop, and POST_TURN still follows PRE_TURN."""

    session_id = "ses_bus_off_loop"
    workspace = _workspace(session_id)
    (workspace / "page.txt").write_text("content\n")
    release = threading.Event()
    calls = []

    class HeldRepository:
        def checkpoint(self, checkpoint, **kwargs):
            if checkpoint == PRE_TURN:
                release.wait(10)
            calls.append(checkpoint)
            return True

    monkeypatch.setattr(
        show_git,
        "load_turn_checkpoint_context",
        lambda _session_id, **_kwargs: TurnCheckpointContext(message="edit"),
    )
    service = ShowGitCheckpointService(resolved_git)
    monkeypatch.setattr(service, "_repository", lambda _session_id: HeldRepository())
    bus = InboxEventBus()
    service.start(bus)

    async def run() -> None:
        started = time.monotonic()
        bus.publish("turn.start", {"session_id": session_id})
        bus.publish("turn.end", {"session_id": session_id})
        assert time.monotonic() - started < 1.0, "the publisher waited for git"
        waiting = asyncio.create_task(service.wait_for_turn_start(session_id))
        # The loop keeps turning while git is held.
        await asyncio.sleep(0.05)
        assert not waiting.done(), "the dispatch did not wait for the PRE_TURN snapshot"
        release.set()
        await asyncio.wait_for(waiting, 10)

    try:
        asyncio.run(run())
    finally:
        release.set()
        service.stop()

    assert calls == [PRE_TURN, POST_TURN]


def test_shared_turn_hooks_reuse_path_owned_bus_lifecycle(resolved_git, monkeypatch):
    session_id = "ses_path_owned"
    context = SimpleNamespace(platform="avibe", platform_specific={"agent_session_id": session_id})
    controller = SimpleNamespace(
        _session_id_from_context=lambda _context: session_id,
        _get_session_key=lambda _context: "avibe::ses_path_owned",
    )
    calls = []

    class FakeRepository:
        def checkpoint(self, checkpoint, **kwargs):
            calls.append((checkpoint, kwargs))
            return True

    monkeypatch.setattr(
        show_git,
        "load_turn_checkpoint_context",
        lambda _session_id, **_kwargs: TurnCheckpointContext(message="edit page", message_id="message-1"),
    )
    service = ShowGitCheckpointService(resolved_git)
    monkeypatch.setattr(service, "_repository", lambda _session_id: FakeRepository())
    bus = InboxEventBus()
    service.start(bus)
    lifecycle = []
    subscription_id = bus.subscribe_callback(
        lambda event_type, data: lifecycle.append((event_type, data))
        if event_type in {"turn.start", "turn.end"}
        else None
    )

    try:
        bus.publish("turn.start", {"session_id": session_id})
        service.begin_turn(controller, context)
        _workspace(session_id)
        (paths.get_show_page_dir(session_id) / "page.txt").write_text("content\n")
        service.end_turn(context)
        bus.publish("turn.end", {"session_id": session_id})
    finally:
        bus.unsubscribe(subscription_id)
        service.stop()

    assert lifecycle == [
        ("turn.start", {"session_id": session_id}),
        ("turn.end", {"session_id": session_id}),
    ]
    assert calls == [(POST_TURN, {"message": "edit page", "run_id": None})]


def test_agent_initiated_turn_reuses_fsm_bus_lifecycle(resolved_git, monkeypatch):
    session_id = "ses_agent_initiated"
    workspace = _workspace(session_id)
    (workspace / "page.txt").write_text("content\n")
    calls = []

    class FakeRepository:
        def checkpoint(self, checkpoint, **kwargs):
            calls.append((checkpoint, kwargs))
            return True

    monkeypatch.setattr(
        show_git,
        "load_turn_checkpoint_context",
        lambda _session_id, **_kwargs: TurnCheckpointContext(message="background result", message_id="message-1"),
    )
    service = ShowGitCheckpointService(resolved_git)
    monkeypatch.setattr(service, "_repository", lambda _session_id: FakeRepository())
    bus = InboxEventBus()
    monkeypatch.setattr(inbox_events, "bus", bus)
    service.start(bus)
    lifecycle = []
    subscription_id = bus.subscribe_callback(
        lambda event_type, data: lifecycle.append((event_type, data))
        if event_type in {"turn.start", "turn.end"}
        else None
    )
    context = SimpleNamespace(
        platform="avibe",
        channel_id=session_id,
        platform_specific={"agent_session_id": session_id, "turn_token": "turn-agent"},
    )
    controller = SimpleNamespace(
        _session_id_from_context=lambda _context: session_id,
        _get_session_key=lambda _context: f"avibe::{session_id}",
        set_agent_status=lambda _session_id, _status: None,
        show_git_checkpoint_service=service,
        agent_service=SimpleNamespace(runtime_turn_started=lambda _context: True),
    )
    manager = SessionTurnManager(controller)
    controller.get_turn_sink = manager.get_turn_sink

    async def _flush_queue(_session_id: str) -> bool:
        return False

    manager.flush_queue = _flush_queue

    async def _exercise() -> None:
        manager.on_running(context)
        assert lifecycle == []
        assert manager.register_agent_initiated_turn(context) is True
        manager.on_terminal_result(context, is_error=False)
        manager.on_terminal_delivery_complete(context)
        sink = manager.get_turn_sink(resolve_turn_sink_key(manager.controller, context))
        assert sink is not None
        sink["done_event"].set()
        await manager.in_flight[session_id].task

    try:
        asyncio.run(_exercise())
    finally:
        bus.unsubscribe(subscription_id)
        service.stop()

    assert lifecycle == [
        ("turn.start", {"session_id": session_id, "turn_id": "turn-agent"}),
        ("turn.end", {"session_id": session_id, "turn_id": "turn-agent"}),
    ]
    assert calls == [
        (PRE_TURN, {"run_id": None}),
        (POST_TURN, {"message": "background result", "run_id": None}),
    ]




def test_non_show_turn_end_skips_storage_context_lookup(resolved_git, monkeypatch):
    session_id = "ses_non_show_turn_end"
    calls = []

    def record_lookup(*args, **kwargs):
        calls.append((args, kwargs))
        return TurnCheckpointContext()

    monkeypatch.setattr(show_git, "load_turn_checkpoint_context", record_lookup)
    service = ShowGitCheckpointService(resolved_git)
    bus = InboxEventBus()
    service.start(bus)
    try:
        bus.publish("turn.end", {"session_id": session_id})
        assert service._worker.drain(5)
        assert not calls
    finally:
        service.stop()


def test_empty_workspace_waits_for_real_content_before_creating_show_git(resolved_git, monkeypatch):
    session_id = "ses_lazy_shell"
    workspace = _workspace(session_id)
    service = ShowGitCheckpointService(resolved_git)
    bus = InboxEventBus()
    monkeypatch.setattr(show_git, "load_turn_checkpoint_context", lambda *a, **kw: TurnCheckpointContext())
    service.start(bus)
    try:
        bus.publish("turn.start", {"session_id": session_id})
        bus.publish("turn.end", {"session_id": session_id})
        assert service._worker.drain(5)
        assert not paths.get_show_git_dir(session_id).exists()

        (workspace / "page.txt").write_text("first page\n", encoding="utf-8")
        bus.publish("turn.start", {"session_id": session_id})
        assert service._worker.drain(5)
        bus.publish("turn.end", {"session_id": session_id})
        assert service._worker.drain(5)
    finally:
        service.stop()
    assert paths.get_show_git_dir(session_id).is_dir()




def test_workspace_content_probe_runs_on_checkpoint_worker(resolved_git, monkeypatch):
    session_id = "ses_worker_content_probe"
    _workspace(session_id)
    probe_threads = []
    real_probe = show_git._show_workspace_is_checkpointable
    monkeypatch.setattr(
        show_git,
        "_show_workspace_is_checkpointable",
        lambda loaded_session_id: (
            probe_threads.append(threading.current_thread().name),
            real_probe(loaded_session_id),
        )[1],
    )
    service = ShowGitCheckpointService(resolved_git)
    bus = InboxEventBus()
    service.start(bus)
    try:
        bus.publish("turn.start", {"session_id": session_id})
        bus.publish("turn.end", {"session_id": session_id})
        assert service._worker.drain(5)
    finally:
        service.stop()

    assert probe_threads
    assert all(name == "show-git-checkpoints" for name in probe_threads)




def test_dormant_sweep_can_be_disabled_at_service_start(resolved_git, monkeypatch):
    monkeypatch.setenv(show_git.SHOW_GIT_DORMANT_SWEEP_ENV, "0")
    service = ShowGitCheckpointService(resolved_git)
    bus = InboxEventBus()
    service.start(bus)
    try:
        assert service._dormant_sweep_enabled is False
        assert service._sweep_thread is None
    finally:
        service.stop()


def test_small_large_loose_object_repo_packs_by_density(resolved_git, monkeypatch):
    session_id = "ses_density_pack"
    workspace = _workspace(session_id)
    repo = _repo(session_id, resolved_git)
    for index in range(4):
        (workspace / "page.txt").write_text(f"version {index}\n", encoding="utf-8")
        repo.checkpoint(POST_TURN)
    head = _platform_git(repo, "rev-parse", "HEAD").stdout.strip()
    monkeypatch.setattr(show_git, "MAX_LOOSE_OBJECTS_BEFORE_PACK", 10_000)
    monkeypatch.setattr(show_git, "MIN_LOOSE_BYTES_FOR_DENSITY", 1)
    monkeypatch.setattr(show_git, "MAX_LOOSE_BYTES_PER_OBJECT", 1)

    repo.maintain()

    assert _count_loose_via_git(repo) == 0
    assert list((repo.gitdir / "objects/pack").glob("*.pack"))
    assert _platform_git(repo, "rev-parse", "HEAD").stdout.strip() == head


def test_dormant_sweep_packs_one_repo_per_cursor_step_and_skips_open_turn(
    resolved_git, monkeypatch,
):
    sessions = ("ses_sweep_a", "ses_sweep_b")
    repos = []
    for session_id in sessions:
        workspace = _workspace(session_id)
        (workspace / "page.txt").write_text(session_id, encoding="utf-8")
        repo = _repo(session_id, resolved_git)
        repo.checkpoint(POST_TURN)
        old = time.time() - 2 * show_git.SHOW_GIT_DORMANT_SECONDS - 1
        os.utime(repo.gitdir / "refs" / "heads" / "main", (old, old))
        repos.append(repo)
    monkeypatch.setattr(show_git, "SHOW_GIT_DORMANT_SECONDS", 0)
    service = ShowGitCheckpointService(resolved_git)
    bus = InboxEventBus()
    service.start(bus)
    try:
        service._queue_dormant_pack()
        assert service._maintenance.drain(5)
        assert _count_loose_via_git(repos[0]) == 0
        assert json.loads(paths.get_show_git_maintenance_cursor_path().read_text()) == {
            "version": 1, "session_id": sessions[0],
        }

        service._open_bus_turns.add(sessions[1])
        service._queue_dormant_pack()
        assert service._maintenance.drain(5)
        assert _count_loose_via_git(repos[1]) > 0
    finally:
        service.stop()






def test_turn_end_releases_dormant_sweep_admission(resolved_git, monkeypatch):
    session_id = "ses_turn_end_releases_sweep"
    workspace = _workspace(session_id)
    (workspace / "page.txt").write_text("content\n", encoding="utf-8")
    repo = _repo(session_id, resolved_git)
    repo.checkpoint(POST_TURN)
    old = time.time() - 2 * show_git.SHOW_GIT_DORMANT_SECONDS - 1
    os.utime(repo.gitdir / "refs" / "heads" / "main", (old, old))
    monkeypatch.setattr(show_git, "SHOW_GIT_DORMANT_SECONDS", 0)
    monkeypatch.setattr(ShowGitCheckpointService, "_submit", lambda *_args, **_kwargs: None)
    queued = []
    service = ShowGitCheckpointService(resolved_git)
    monkeypatch.setattr(service._maintenance, "submit", lambda fn, *args, **kwargs: queued.append((fn, args, kwargs)))

    service._handle_event("turn.start", {"session_id": session_id})
    service._handle_event("turn.end", {"session_id": session_id})

    assert session_id not in service._open_bus_turns
    service._queue_dormant_pack()
    assert queued
    assert json.loads(paths.get_show_git_maintenance_cursor_path().read_text()) == {
        "version": 1, "session_id": session_id,
    }


def test_dormant_sweep_recognizes_main_in_packed_refs(resolved_git, monkeypatch):
    session_id = "ses_sweep_packed_ref"
    workspace = _workspace(session_id)
    (workspace / "page.txt").write_text("packed ref\n", encoding="utf-8")
    repo = _repo(session_id, resolved_git)
    repo.checkpoint(POST_TURN)
    _platform_git(repo, "pack-refs", "--all")
    assert not (repo.gitdir / "refs" / "heads" / "main").exists()
    old = time.time() - 2 * show_git.SHOW_GIT_DORMANT_SECONDS - 1
    os.utime(repo.gitdir / "packed-refs", (old, old))

    monkeypatch.setattr(show_git, "SHOW_GIT_DORMANT_SECONDS", 0)

    assert ShowGitCheckpointService._dormant_gitdir(repo.gitdir, time.time())

    session_id = "ses_sweep_pack_only"
    workspace = _workspace(session_id)
    target = workspace / "page.txt"
    repo = _repo(session_id, resolved_git)
    for index in range(6):
        target.write_text(f"version {index}\n", encoding="utf-8")
        repo.checkpoint(POST_TURN)
    before = _platform_git(repo, "rev-parse", "HEAD").stdout.strip()
    old = time.time() - 2 * show_git.SHOW_GIT_DORMANT_SECONDS - 1
    os.utime(repo.gitdir / "refs" / "heads" / "main", (old, old))
    monkeypatch.setattr(show_git, "SHOW_GIT_DORMANT_SECONDS", 0)
    monkeypatch.setattr(show_git, "MAX_COMMITS", 1)
    monkeypatch.setattr(show_git, "MAX_GITDIR_BYTES", 1)
    service = ShowGitCheckpointService(resolved_git)
    bus = InboxEventBus()
    service.start(bus)
    try:
        service._queue_dormant_pack()
        assert service._maintenance.drain(5)
    finally:
        service.stop()
    assert _count_loose_via_git(repo) == 0
    assert _platform_git(repo, "rev-parse", "HEAD").stdout.strip() == before
    assert _commit_count(repo) == 6


def test_dormant_sweep_cursor_failure_releases_reservation(resolved_git, monkeypatch):
    session_id = "ses_sweep_cursor_failure"
    workspace = _workspace(session_id)
    (workspace / "page.txt").write_text("content\n", encoding="utf-8")
    repo = _repo(session_id, resolved_git)
    repo.checkpoint(POST_TURN)
    old = time.time() - 2 * show_git.SHOW_GIT_DORMANT_SECONDS - 1
    os.utime(repo.gitdir / "refs" / "heads" / "main", (old, old))
    monkeypatch.setattr(show_git, "SHOW_GIT_DORMANT_SECONDS", 0)
    service = ShowGitCheckpointService(resolved_git)
    bus = InboxEventBus()
    service.start(bus)
    monkeypatch.setattr(service, "_write_sweep_cursor", lambda _session_id: (_ for _ in ()).throw(OSError("full")))
    try:
        service._queue_dormant_pack()
        assert session_id not in service._scheduled
        assert service._maintenance.drain(1)
    finally:
        service.stop()


def test_history_status_uses_startup_latched_checkpoint_service_state(resolved_git, monkeypatch):
    bus = InboxEventBus()
    unavailable_service = ShowGitCheckpointService(None)
    unavailable_service.start(bus)
    monkeypatch.setattr(show_git, "resolve_git", lambda: resolved_git)

    unavailable = show_history_status("ses_latched_unavailable")
    unavailable_status = json.loads(paths.get_show_git_runtime_status_path().read_text(encoding="utf-8"))
    unavailable_service.stop()

    active_service = ShowGitCheckpointService(resolved_git)
    active_service.start(bus)
    monkeypatch.setattr(show_git, "resolve_git", lambda: None)
    available = show_history_status("ses_latched_available")
    active_status = json.loads(paths.get_show_git_runtime_status_path().read_text(encoding="utf-8"))
    active_service.stop()

    assert unavailable["checkpointing_active"] is False
    assert unavailable_status["active"] is False
    assert available["checkpointing_active"] is True
    assert active_status["active"] is True
    assert active_status["service_pid"] == os.getpid()


def test_cross_process_checkpoint_status_requires_current_service_owner(monkeypatch):
    status_path = paths.get_show_git_runtime_status_path()
    status_path.parent.mkdir(parents=True)
    status_path.write_text(
        json.dumps(
            {
                "version": show_git._CHECKPOINT_STATUS_VERSION,
                "active": True,
                "service_pid": 1234,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(show_git, "_checkpoint_service_active", None)
    monkeypatch.setattr("vibe.runtime.resolve_service_owner_pid", lambda **_kwargs: 5678)

    assert show_git.show_git_checkpointing_active() is False

    monkeypatch.setattr("vibe.runtime.resolve_service_owner_pid", lambda **_kwargs: 1234)
    assert show_git.show_git_checkpointing_active() is True


def test_storage_lookup_uses_turn_boundary_instead_of_later_pending_message():
    from sqlalchemy import update

    from storage import messages_service
    from storage.db import get_cached_sqlite_engine
    from storage.importer import ensure_sqlite_state
    from storage.models import agent_sessions, messages, session_turns
    from storage.settings_service import upsert_scope

    ensure_sqlite_state(primary_platform="avibe")
    session_id = "ses_storage_boundary"
    with get_cached_sqlite_engine().begin() as conn:
        scope_id = upsert_scope(
            conn,
            platform="avibe",
            scope_type="project",
            native_id="proj_storage_boundary",
            now="2026-07-11T00:00:00+00:00",
        )
        conn.execute(
            agent_sessions.insert().values(
                id=session_id,
                scope_id=scope_id,
                agent_backend="codex",
                agent_variant="default",
                session_anchor=session_id,
                native_session_id="",
                status="active",
                metadata_json="{}",
                created_at="2026-07-11T00:00:00+00:00",
                updated_at="2026-07-11T00:00:00+00:00",
                last_active_at="2026-07-11T00:00:00+00:00",
            )
        )
        prior = messages_service.append(
            conn,
            scope_id=scope_id,
            session_id=session_id,
            platform="avibe",
            author="user",
            message_type="user",
            text="prior user message",
        )
        result = messages_service.append(
            conn,
            scope_id=scope_id,
            session_id=session_id,
            platform="avibe",
            author="agent",
            message_type="result",
            text="prior result",
        )
        conn.execute(update(messages).where(messages.c.id == prior["id"]).values(created_at="2098-01-01T00:00:00+00:00"))
        conn.execute(update(messages).where(messages.c.id == result["id"]).values(created_at="2098-01-01T00:00:01+00:00"))

    assert show_git.load_turn_checkpoint_context(session_id) == TurnCheckpointContext()

    with get_cached_sqlite_engine().begin() as conn:
        from storage import message_deliveries

        current = message_deliveries.insert_delivery(
            conn,
            delivery_id=message_deliveries.new_delivery_id(),
            session_id=session_id,
            priority="p3",
            state="reserved",
            snapshot=message_deliveries.message_snapshot(
                scope_id=scope_id,
                session_id=session_id,
                platform="avibe",
                author="user",
                source="user",
                text="current driving message",
            ),
            dispatch_text="current driving message",
            now="2099-01-01T00:00:01+00:00",
        )
        message_deliveries.claim_start_batch(
            conn,
            turn_id="turn_storage_boundary",
            session_id=session_id,
            backend="codex",
            deliveries=[current],
            dispatch_text="current driving message",
        )
        conn.execute(
            update(session_turns)
            .where(session_turns.c.id == "turn_storage_boundary")
            .values(
                created_at="2099-01-01T00:00:01+00:00",
                started_at="2099-01-01T00:00:01+00:00",
            )
        )
        later = message_deliveries.insert_delivery(
            conn,
            delivery_id=message_deliveries.new_delivery_id(),
            session_id=session_id,
            priority="p3",
            state="reserved",
            snapshot=message_deliveries.message_snapshot(
                scope_id=scope_id,
                session_id=session_id,
                platform="avibe",
                author="user",
                source="user",
                text="later pending message",
            ),
            dispatch_text="later pending message",
            now="2099-01-01T00:00:02+00:00",
        )
        assert later["message_id"] is None

    current_context = show_git.load_turn_checkpoint_context(session_id)
    assert current_context.message == "current driving message"
    assert current_context.message_id == current["id"]
    context = show_git.load_turn_checkpoint_context(session_id, after="2099-01-01T00:00:00+00:00")
    assert context.message == "current driving message"
    assert context.message_id == current["id"]
    exact_context = show_git.load_turn_checkpoint_context(
        session_id,
        turn_id="turn_storage_boundary",
        after="2100-01-01T00:00:00+00:00",
    )
    assert exact_context.message == "current driving message"
    assert exact_context.turn_id == "turn_storage_boundary"


def test_storage_lookup_includes_harness_driving_message():
    from storage import messages_service
    from storage.db import get_cached_sqlite_engine
    from storage.importer import ensure_sqlite_state
    from storage.models import agent_sessions, messages
    from storage.settings_service import upsert_scope

    ensure_sqlite_state(primary_platform="avibe")
    session_id = "ses_harness_checkpoint"
    with get_cached_sqlite_engine().begin() as conn:
        scope_id = upsert_scope(
            conn,
            platform="avibe",
            scope_type="project",
            native_id="proj_harness_checkpoint",
            now="2026-07-15T00:00:00+00:00",
        )
        conn.execute(
            agent_sessions.insert().values(
                id=session_id,
                scope_id=scope_id,
                agent_backend="codex",
                agent_variant="default",
                session_anchor=session_id,
                native_session_id="",
                status="active",
                metadata_json="{}",
                created_at="2026-07-15T00:00:00+00:00",
                updated_at="2026-07-15T00:00:00+00:00",
                last_active_at="2026-07-15T00:00:00+00:00",
            )
        )
        prompt = messages_service.append(
            conn,
            scope_id=scope_id,
            session_id=session_id,
            platform="avibe",
            author="harness",
            message_type=messages_service.HARNESS_TYPE,
            source="harness",
            text="refresh the dashboard",
            native_message_id="agent_run:run-harness",
        )
        conn.execute(
            messages.update()
            .where(messages.c.id == prompt["id"])
            .values(created_at="2099-01-01T00:00:01+00:00")
        )

    expected = TurnCheckpointContext(
        message="refresh the dashboard",
        run_id="run-harness",
        message_id=prompt["id"],
    )
    assert show_git.load_turn_checkpoint_context(session_id) == expected
    assert show_git.load_turn_checkpoint_context(
        session_id, after="2099-01-01T00:00:00+00:00"
    ) == expected

    with get_cached_sqlite_engine().begin() as conn:
        for index, author in enumerate(("user", "agent"), start=2):
            display_only = messages_service.append(
                conn,
                scope_id=scope_id,
                session_id=session_id,
                platform="avibe",
                author=author,
                message_type=messages_service.ANNOTATION_TYPE,
                text=f"display-only annotation from {author}",
            )
            conn.execute(
                messages.update()
                .where(messages.c.id == display_only["id"])
                .values(created_at=f"2099-01-01T00:00:0{index}+00:00")
            )

    assert show_git.load_turn_checkpoint_context(session_id) == TurnCheckpointContext()
    assert show_git.load_turn_checkpoint_context(
        session_id, after="2099-01-01T00:00:01.500000+00:00"
    ) == TurnCheckpointContext()


def test_storage_lookup_uses_transcript_acceptance_order():
    from storage import messages_service
    from storage.db import get_cached_sqlite_engine
    from storage.importer import ensure_sqlite_state
    from storage.models import agent_sessions, messages
    from storage.settings_service import upsert_scope

    ensure_sqlite_state(primary_platform="avibe")
    session_id = "ses_acceptance_checkpoint"
    with get_cached_sqlite_engine().begin() as conn:
        scope_id = upsert_scope(
            conn,
            platform="avibe",
            scope_type="project",
            native_id="proj_acceptance_checkpoint",
            now="2026-08-04T00:00:00.000000+00:00",
        )
        conn.execute(
            agent_sessions.insert().values(
                id=session_id,
                scope_id=scope_id,
                agent_backend="codex",
                agent_variant="default",
                session_anchor=session_id,
                native_session_id="",
                status="active",
                metadata_json="{}",
                created_at="2026-08-04T00:00:00.000000+00:00",
                updated_at="2026-08-04T00:00:00.000000+00:00",
                last_active_at="2026-08-04T00:00:00.000000+00:00",
            )
        )
        queued = messages_service.append(
            conn,
            scope_id=scope_id,
            session_id=session_id,
            platform="avibe",
            author="user",
            message_type="user",
            source="user",
            text="queued input accepted last",
        )
        direct = messages_service.append(
            conn,
            scope_id=scope_id,
            session_id=session_id,
            platform="avibe",
            author="user",
            message_type="user",
            source="user",
            text="direct input accepted first",
        )
        conn.execute(
            messages.update()
            .where(messages.c.id == queued["id"])
            .values(
                created_at="2026-08-04T00:00:01.000000+00:00",
                delivered_at="2026-08-04T00:00:04.000000+00:00",
            )
        )
        conn.execute(
            messages.update()
            .where(messages.c.id == direct["id"])
            .values(created_at="2026-08-04T00:00:02.000000+00:00")
        )

    expected = TurnCheckpointContext(
        message="queued input accepted last",
        message_id=queued["id"],
    )
    assert show_git.load_turn_checkpoint_context(session_id) == expected
    assert show_git.load_turn_checkpoint_context(
        session_id,
        after="2026-08-04T00:00:03.000000+00:00",
    ) == expected


def test_storage_lookup_includes_annotation_driving_message():
    from storage import messages_service
    from storage.db import get_cached_sqlite_engine
    from storage.importer import ensure_sqlite_state
    from storage.models import agent_sessions, messages
    from storage.settings_service import upsert_scope

    ensure_sqlite_state(primary_platform="avibe")
    session_id = "ses_annotation_checkpoint"
    with get_cached_sqlite_engine().begin() as conn:
        scope_id = upsert_scope(
            conn,
            platform="avibe",
            scope_type="project",
            native_id="proj_annotation_checkpoint",
            now="2026-07-27T00:00:00+00:00",
        )
        conn.execute(
            agent_sessions.insert().values(
                id=session_id,
                scope_id=scope_id,
                agent_backend="codex",
                agent_variant="default",
                session_anchor=session_id,
                native_session_id="",
                status="active",
                metadata_json="{}",
                created_at="2026-07-27T00:00:00+00:00",
                updated_at="2026-07-27T00:00:00+00:00",
                last_active_at="2026-07-27T00:00:00+00:00",
            )
        )
        prompt = messages_service.append(
            conn,
            scope_id=scope_id,
            session_id=session_id,
            platform="avibe",
            author="harness",
            message_type=messages_service.ANNOTATION_TYPE,
            source="harness",
            text="tighten the heading hierarchy",
            native_message_id="show:show_evt_checkpoint",
        )
        conn.execute(
            messages.update()
            .where(messages.c.id == prompt["id"])
            .values(created_at="2099-01-01T00:00:01+00:00")
        )

    expected = TurnCheckpointContext(
        message="tighten the heading hierarchy",
        message_id=prompt["id"],
    )
    assert show_git.load_turn_checkpoint_context(session_id) == expected
    assert show_git.load_turn_checkpoint_context(
        session_id, after="2099-01-01T00:00:00+00:00"
    ) == expected
