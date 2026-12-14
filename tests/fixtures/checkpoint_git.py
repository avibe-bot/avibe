"""Run checkpoint tests with the bundled Git command surface, even on system Git."""

import subprocess

import pytest

from core.git_binary import resolve_git

# .github/workflows/build-git.yml: avibe_remote_command's disabled[]
_DISABLED = frozenset(
    "archive backfill clone daemon fetch fetch-pack http-backend imap-send ls-remote pull push receive-pack "
    "remote remote-ext remote-fd request-pull send-email send-pack submodule upload-archive upload-pack".split()
)


@pytest.fixture
def checkpoint_git(monkeypatch):
    git = resolve_git()
    if git is None:
        pytest.skip("Git is required for checkpoint tests")
    run = subprocess.run
    rejected = []

    def local_only(command, *args, **kwargs):
        if isinstance(command, (list, tuple)) and command[0] == str(git.path):
            argv = iter(command[1:])
            for arg in argv:
                if arg in ("-c", "-C"):
                    next(argv)
                elif not arg.startswith("-"):
                    maintenance = arg == "maintenance" and (
                        "--auto" not in command or any("prefetch" in part for part in command)
                    )
                    if arg in _DISABLED or maintenance:
                        rejected.append(arg)
                        return subprocess.CompletedProcess(command, 128, "", f"remote-capable command '{arg}' is disabled")
                    break
        return run(command, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", local_only)
    yield git
    assert not rejected, "even best-effort checkpoint commands must work on local-only Git"
