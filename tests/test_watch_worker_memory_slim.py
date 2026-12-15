"""Focused contracts for slimming the watch worker and bundled stdlib uv waiters.

Protects:
1. `core/command_runner.py` launches the frozen `watch_worker.py` supervisor with
   `-S -B` so idle watch supervisors skip `site` initialization and never write
   bytecode into the runtime directory.
2. Under `-S -B`, `core/watch_worker.py` lazily calls `site.main()` only when
   needed (POSIX post-exit process-group descendant checks via `psutil`, and the
   Windows non-frozen `windows_job` fallback) while failing gracefully if `site`
   or `psutil` cannot be imported.
3. `_maybe_unwrap_stdlib_uv_waiter` strictly and fail-closed unwraps
   `uv run --no-project .../background-watch-hook/scripts/{wait_pr,wait_action,wait_issue}.py`
   into direct `[sys.executable, "-S", "-B", resolved_script, *rest]` without
   spawning `uv`, while preserving original commands on any flag, shell
   metacharacter, PEP 723 metadata block, env override, custom wrapper, or
   unverified path, and without mutating `command_line_preview`.
"""

from __future__ import annotations

import builtins
from contextlib import suppress
import os
from pathlib import Path
import shlex
import shutil
import signal
import subprocess
import sys
import time
from types import SimpleNamespace

import psutil
import pytest

from core import command_runner, watch_worker
from core.command_runner import command_line_preview, run_supervised_command

REPO_ROOT = Path(__file__).resolve().parent.parent
BUNDLED_SCRIPTS_DIR = REPO_ROOT / "skills" / "background-watch-hook" / "scripts"


def _make_waiter_tree(
    base: Path,
    *,
    script_name: str = "wait_pr.py",
    content: str = "import sys\nprint(sys.flags.no_site, sys.flags.dont_write_bytecode)\n",
    include_common: bool = True,
) -> Path:
    scripts_dir = base / "background-watch-hook" / "scripts"
    scripts_dir.mkdir(parents=True, exist_ok=True)
    if include_common:
        (scripts_dir / "_github_wait_common.py").write_text("# common\n", encoding="utf-8")
    script = scripts_dir / script_name
    script.write_text(content, encoding="utf-8")
    return script


# ---------------------------------------------------------------------------
# 1. Watch worker -S -B launch & lazy site initialization
# ---------------------------------------------------------------------------


@pytest.mark.skipif(os.name == "nt", reason="POSIX process-group descendant check under -S -B")
def test_watch_worker_under_site_free_flags_detects_surviving_descendant() -> None:
    """When launched with `-S -B`, the supervisor still loads `psutil` lazily after child exit."""
    child_script = (
        "import subprocess, sys; "
        "child = subprocess.Popen("
        "[sys.executable, '-S', '-B', '-c', 'import time; time.sleep(30)'],"
        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL"
        "); "
        "print(child.pid, flush=True)"
    )
    process = subprocess.Popen(
        [os.path.abspath(sys.executable), "-S", "-B", command_runner.supervisor_path()],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    assert process.stdin is not None
    assert process.stdout is not None
    process.stdin.write(
        watch_worker.encode_watch_worker_spec(
            command=[sys.executable, "-S", "-B", "-c", child_script],
            shell_command=None,
        )
    )
    process.stdin.close()
    descendant_pid = int(process.stdout.readline().decode().strip())

    try:
        time.sleep(0.25)
        # Supervisor must stay alive because lazy site.main() + psutil detected the survivor.
        assert process.poll() is None
        assert psutil.pid_exists(descendant_pid)

        # Once the descendant exits, the supervisor must exit cleanly with code 0.
        os.kill(descendant_pid, signal.SIGKILL)
        assert process.wait(timeout=10) == 0
    finally:
        if process.poll() is None:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=10)
        if psutil.pid_exists(descendant_pid):
            with suppress(psutil.NoSuchProcess):
                psutil.Process(descendant_pid).kill()


@pytest.mark.skipif(os.name == "nt", reason="POSIX lazy site fallback error handling")
def test_posix_process_group_check_handles_lazy_site_failure_gracefully(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_import = builtins.__import__
    site_attempts = 0

    def fail_psutil_and_site(name, *args, **kwargs):
        nonlocal site_attempts
        if name == "psutil":
            raise ImportError("missing psutil")
        if name == "site":
            site_attempts += 1
            raise OSError("replaced venv")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(watch_worker, "_SITE_INITIALIZED", False)
    monkeypatch.setattr(watch_worker.sys, "flags", SimpleNamespace(no_site=1))
    monkeypatch.delitem(sys.modules, "psutil", raising=False)
    monkeypatch.setattr(builtins, "__import__", fail_psutil_and_site)

    assert watch_worker._posix_process_group_has_other_members() is False
    assert watch_worker._posix_process_group_has_other_members() is False
    # site initialization is attempted at most once.
    assert site_attempts == 1


def test_windows_fallback_initializes_site_on_import_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_worker = tmp_path / "watch_worker.py"
    fake_worker.write_text("", encoding="utf-8")
    monkeypatch.setattr(watch_worker, "__file__", str(fake_worker))
    monkeypatch.setattr(watch_worker.os, "name", "nt")

    attempts = {"count": 0}
    fake_windows_job = SimpleNamespace(create_kill_on_close_job=lambda: "job-handle")
    real_import = builtins.__import__

    def fake_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "core.agent_core.tools" and "windows_job" in fromlist:
            attempts["count"] += 1
            if attempts["count"] == 1:
                raise ImportError("site-packages not yet on sys.path")
            return SimpleNamespace(windows_job=fake_windows_job)
        return real_import(name, globals, locals, fromlist, level)

    site_calls = []
    monkeypatch.setattr(
        watch_worker,
        "_ensure_site_initialized",
        lambda: site_calls.append(True) or True,
    )
    monkeypatch.setattr(builtins, "__import__", fake_import)

    assert watch_worker._install_windows_kill_on_close_job() == "job-handle"
    assert site_calls == [True]
    assert attempts["count"] == 2


async def test_supervisor_writes_no_bytecode_in_runtime_dir(tmp_path: Path) -> None:
    supervisor = Path(command_runner.supervisor_path())
    pycache = supervisor.parent / "__pycache__"
    if pycache.exists():
        shutil.rmtree(pycache)

    result = await run_supervised_command(
        command=[sys.executable, "-S", "-B", "-c", "print('slim')"],
        cwd=str(tmp_path),
        timeout_seconds=10,
        label="test no pycache",
    )

    assert result.exit_code == 0
    assert result.stdout.strip() == "slim"
    assert not pycache.exists()


# ---------------------------------------------------------------------------
# 2. _maybe_unwrap_stdlib_uv_waiter allowlist & fail-closed boundaries
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("script_name", ["wait_pr.py", "wait_action.py", "wait_issue.py"])
def test_unwrap_argv_bundled_stdlib_waiters(tmp_path: Path, script_name: str) -> None:
    script = _make_waiter_tree(tmp_path, script_name=script_name)
    original = ["uv", "run", "--no-project", str(script), "--repo", "avibe-bot/avibe", "--pr", "1"]

    new_cmd, new_shell = watch_worker._maybe_unwrap_stdlib_uv_waiter(original, None)

    assert new_shell is None
    assert new_cmd == [
        os.path.abspath(sys.executable),
        "-S",
        "-B",
        os.path.realpath(str(script)),
        "--repo",
        "avibe-bot/avibe",
        "--pr",
        "1",
    ]


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell_command unwrapping")
def test_unwrap_simple_posix_shell_command_and_symlinked_skill_dir(tmp_path: Path) -> None:
    real_base = tmp_path / "real root"
    real_script = _make_waiter_tree(real_base, script_name="wait_pr.py")
    link_dir = tmp_path / "agents" / "skills"
    link_dir.mkdir(parents=True)
    skill_link = link_dir / "background-watch-hook"
    skill_link.symlink_to(real_base / "background-watch-hook")
    linked_script = skill_link / "scripts" / "wait_pr.py"

    shell_cmd = f"uv run --no-project {shlex.quote(str(linked_script))} --repo a/b --pr 42"
    new_cmd, new_shell = watch_worker._maybe_unwrap_stdlib_uv_waiter([], shell_cmd)

    assert new_shell is None
    assert new_cmd == [
        os.path.abspath(sys.executable),
        "-S",
        "-B",
        os.path.realpath(str(real_script)),
        "--repo",
        "a/b",
        "--pr",
        "42",
    ]


@pytest.mark.skipif(os.name == "nt", reason="POSIX native uv executable check")
def test_unwrap_accepts_absolute_native_uv_and_rejects_shebang_or_relative_uv(tmp_path: Path) -> None:
    script = _make_waiter_tree(tmp_path, script_name="wait_pr.py")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()

    # Custom #! wrapper named uv must NOT be bypassed.
    shim_uv = bin_dir / "uv"
    shim_uv.write_bytes(b"#!/bin/sh\nexec /usr/bin/env uv \"$@\"\n")
    shim_uv.chmod(0o755)
    shim_cmd = [str(shim_uv), "run", "--no-project", str(script), "--help"]
    assert watch_worker._maybe_unwrap_stdlib_uv_waiter(shim_cmd, None) == (shim_cmd, None)

    # Relative ./uv must NOT be bypassed.
    rel_cmd = ["./uv", "run", "--no-project", str(script), "--help"]
    assert watch_worker._maybe_unwrap_stdlib_uv_waiter(rel_cmd, None) == (rel_cmd, None)

    # Native binary at an absolute path named uv IS unwrapped.
    native_dir = tmp_path / "native-bin"
    native_dir.mkdir()
    native_uv = native_dir / "uv"
    native_uv.write_bytes(b"\xcf\xfa\xed\xfe" + b"\x00" * 32)
    native_uv.chmod(0o755)
    native_cmd = [str(native_uv), "run", "--no-project", str(script), "--help"]
    new_cmd, new_shell = watch_worker._maybe_unwrap_stdlib_uv_waiter(native_cmd, None)
    assert new_shell is None
    assert new_cmd == [
        os.path.abspath(sys.executable),
        "-S",
        "-B",
        os.path.realpath(str(script)),
        "--help",
    ]


@pytest.mark.parametrize(
    "build_cmd",
    [
        lambda s: ["uv", "run", "--no-project", "--with", "httpx", str(s)],
        lambda s: ["uv", "run", "--no-project", "--python", "3.12", str(s)],
        lambda s: ["uv", "run", "--no-project", "--directory", "/tmp", str(s)],
        lambda s: ["uv", "run", "--no-project", "--env-file", ".env", str(s)],
        lambda s: ["uv", "run", "--no-project", "--project", "/tmp", str(s)],
        lambda s: ["uv", "run", "--with", "httpx", "--no-project", str(s)],
        lambda s: ["uv", "--quiet", "run", "--no-project", str(s)],
        lambda s: ["uv", "run", "--no-project", "--", str(s)],
        lambda s: ["uv", "run", str(s)],
        lambda s: ["uvx", "run", "--no-project", str(s)],
        lambda s: ["python3", "run", "--no-project", str(s)],
    ],
)
def test_unwrap_refuses_extra_uv_flags_or_wrong_invocation(tmp_path: Path, build_cmd) -> None:
    script = _make_waiter_tree(tmp_path, script_name="wait_pr.py")
    original = build_cmd(script)
    assert watch_worker._maybe_unwrap_stdlib_uv_waiter(original, None) == (original, None)


def test_unwrap_refuses_pep723_script_metadata(tmp_path: Path) -> None:
    pep723_content = (
        "#!/usr/bin/env python3\n"
        "# /// script\n"
        "# dependencies = [\"requests\"]\n"
        "# ///\n"
        "print('needs uv')\n"
    )
    script = _make_waiter_tree(tmp_path, script_name="wait_pr.py", content=pep723_content)
    original = ["uv", "run", "--no-project", str(script), "--help"]
    assert watch_worker._maybe_unwrap_stdlib_uv_waiter(original, None) == (original, None)


def test_unwrap_refuses_unverified_paths_names_symlinks_and_missing_sibling(tmp_path: Path) -> None:
    # Not in allowlist
    non_allowlisted = _make_waiter_tree(tmp_path / "a", script_name="custom_wait.py")
    cmd = ["uv", "run", "--no-project", str(non_allowlisted)]
    assert watch_worker._maybe_unwrap_stdlib_uv_waiter(cmd, None) == (cmd, None)

    # Helper module itself is not in allowlist
    helper_cmd = ["uv", "run", "--no-project", str(non_allowlisted.parent / "_github_wait_common.py")]
    assert watch_worker._maybe_unwrap_stdlib_uv_waiter(helper_cmd, None) == (helper_cmd, None)

    # Missing sibling _github_wait_common.py
    no_sibling = _make_waiter_tree(tmp_path / "b", script_name="wait_pr.py", include_common=False)
    cmd = ["uv", "run", "--no-project", str(no_sibling)]
    assert watch_worker._maybe_unwrap_stdlib_uv_waiter(cmd, None) == (cmd, None)

    # Wrong parent directory suffix
    wrong_parent = tmp_path / "other-skill" / "scripts"
    wrong_parent.mkdir(parents=True)
    (wrong_parent / "_github_wait_common.py").write_text("# common\n", encoding="utf-8")
    wrong_script = wrong_parent / "wait_pr.py"
    wrong_script.write_text("print('hi')\n", encoding="utf-8")
    cmd = ["uv", "run", "--no-project", str(wrong_script)]
    assert watch_worker._maybe_unwrap_stdlib_uv_waiter(cmd, None) == (cmd, None)

    # Relative path
    rel_cmd = ["uv", "run", "--no-project", "skills/background-watch-hook/scripts/wait_pr.py"]
    assert watch_worker._maybe_unwrap_stdlib_uv_waiter(rel_cmd, None) == (rel_cmd, None)

    # Symlink pointing outside background-watch-hook/scripts
    outside = tmp_path / "outside.py"
    outside.write_text("print('outside')\n", encoding="utf-8")
    link_dir = tmp_path / "c" / "background-watch-hook" / "scripts"
    link_dir.mkdir(parents=True)
    (link_dir / "_github_wait_common.py").write_text("# common\n", encoding="utf-8")
    bad_link = link_dir / "wait_pr.py"
    bad_link.symlink_to(outside)
    cmd = ["uv", "run", "--no-project", str(bad_link)]
    assert watch_worker._maybe_unwrap_stdlib_uv_waiter(cmd, None) == (cmd, None)


@pytest.mark.parametrize(
    "shell_template",
    [
        "uv run --no-project {s} && echo done",
        "uv run --no-project {s} | cat",
        "uv run --no-project {s} ; echo done",
        "uv run --no-project {s} > out.txt",
        "uv run --no-project {s} < in.txt",
        "uv run --no-project {s} --branch $BRANCH",
        "uv run --no-project {s} --branch $(echo main)",
        "uv run --no-project {s} --branch `echo main`",
        "uv run --no-project {s}\necho next",
        "uv run --no-project {s} --glob '*.py'",
        "uv run --no-project {s} --state ~/state.json",
        "uv run --no-project {s} # comment",
        "uv run --no-project {s} --arg {{a,b}}",
        "FOO=1 uv run --no-project {s}",
        "uv run --no-project '{s}",  # unbalanced quote
    ],
)
def test_unwrap_refuses_shell_metacharacters_and_malformed_quoting(
    tmp_path: Path,
    shell_template: str,
) -> None:
    script = _make_waiter_tree(tmp_path, script_name="wait_pr.py")
    shell_cmd = shell_template.format(s=script)
    assert watch_worker._maybe_unwrap_stdlib_uv_waiter([], shell_cmd) == ([], shell_cmd)


def test_unwrap_refuses_uv_env_overrides_and_windows_shell_commands(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    script = _make_waiter_tree(tmp_path, script_name="wait_pr.py")
    original = ["uv", "run", "--no-project", str(script), "--help"]

    for env_key, env_value in (
        ("UV_PYTHON", "3.13"),
        ("UV_ENV_FILE", ".env"),
        ("UV_WORKING_DIR", str(tmp_path)),
        ("UV_CONFIG_FILE", str(tmp_path / "uv.toml")),
    ):
        assert watch_worker._maybe_unwrap_stdlib_uv_waiter(
            original, None, env={env_key: env_value}
        ) == (original, None)

    monkeypatch.setattr(watch_worker.os, "name", "nt")
    shell_cmd = f"uv run --no-project {script} --help"
    assert watch_worker._maybe_unwrap_stdlib_uv_waiter([], shell_cmd) == ([], shell_cmd)


@pytest.mark.skipif(os.name == "nt", reason="POSIX PATH wrapper resolution")
async def test_unwrap_resolves_bare_uv_through_path_and_preserves_custom_shim(
    tmp_path: Path,
) -> None:
    script = _make_waiter_tree(
        tmp_path,
        script_name="wait_pr.py",
        content=(
            "import os, sys\n"
            "print(f'token={os.environ.get(\"GH_TOKEN\", \"missing\")} no_site={sys.flags.no_site}')\n"
        ),
    )

    # 1. Custom #! wrapper named `uv` on PATH must NOT be bypassed (unit + end-to-end).
    shim_dir = tmp_path / "shim-bin"
    shim_dir.mkdir()
    shim_uv = shim_dir / "uv"
    shim_uv.write_text(
        "#!/bin/sh\n"
        'export GH_TOKEN="from-custom-uv-wrapper"\n'
        'shift 2\n'  # drop `run --no-project`
        f'exec {shlex.quote(os.path.abspath(sys.executable))} "$@"\n',
        encoding="utf-8",
    )
    shim_uv.chmod(0o755)

    original = ["uv", "run", "--no-project", str(script)]
    assert watch_worker._maybe_unwrap_stdlib_uv_waiter(
        original, None, env={"PATH": str(shim_dir)}
    ) == (original, None)

    result = await run_supervised_command(
        command=original,
        cwd=str(tmp_path),
        timeout_seconds=15,
        label="test custom uv shim preserved",
        extra_env={"PATH": f"{shim_dir}{os.pathsep}{os.environ.get('PATH', '')}"},
    )
    assert result.exit_code == 0, result.stderr
    assert result.stdout.strip() == "token=from-custom-uv-wrapper no_site=0"

    # 2. Native non-shebang `uv` on PATH IS unwrapped (even if it is a non-runnable dummy binary).
    native_dir = tmp_path / "native-bin"
    native_dir.mkdir()
    native_uv = native_dir / "uv"
    native_uv.write_bytes(b"\xcf\xfa\xed\xfe" + b"\x00" * 32)
    native_uv.chmod(0o755)

    new_cmd, new_shell = watch_worker._maybe_unwrap_stdlib_uv_waiter(
        original, None, env={"PATH": str(native_dir)}
    )
    assert new_shell is None
    assert new_cmd == [
        os.path.abspath(sys.executable),
        "-S",
        "-B",
        os.path.realpath(str(script)),
    ]


def test_unwrap_windows_path_rejects_batch_wrappers_and_accepts_exe(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    script = _make_waiter_tree(tmp_path, script_name="wait_pr.py")
    original = ["uv", "run", "--no-project", str(script), "--help"]
    monkeypatch.setattr(watch_worker.os, "name", "nt")

    for wrapper_name in ("uv.cmd", "uv.bat"):
        wrapper = tmp_path / wrapper_name
        wrapper.write_text("@echo off\r\n", encoding="utf-8")
        monkeypatch.setattr(shutil, "which", lambda _cmd, path=None, target=str(wrapper): target)
        assert watch_worker._maybe_unwrap_stdlib_uv_waiter(
            original, None, env={"PATH": str(tmp_path)}
        ) == (original, None)

    native_exe = tmp_path / "uv.exe"
    native_exe.write_bytes(b"MZ" + b"\x00" * 32)
    monkeypatch.setattr(shutil, "which", lambda _cmd, path=None, target=str(native_exe): target)
    new_cmd, new_shell = watch_worker._maybe_unwrap_stdlib_uv_waiter(
        original, None, env={"PATH": str(tmp_path)}
    )
    assert new_shell is None
    assert new_cmd == [
        os.path.abspath(sys.executable),
        "-S",
        "-B",
        os.path.realpath(str(script)),
        "--help",
    ]

    # When shutil.which returns None (uv absent on PATH), unwrapping still proceeds.
    monkeypatch.setattr(shutil, "which", lambda _cmd, path=None: None)
    new_cmd, new_shell = watch_worker._maybe_unwrap_stdlib_uv_waiter(
        original, None, env={"PATH": ""}
    )
    assert new_shell is None
    assert new_cmd == [
        os.path.abspath(sys.executable),
        "-S",
        "-B",
        os.path.realpath(str(script)),
        "--help",
    ]


# ---------------------------------------------------------------------------
# 3. End-to-end execution of bundled waiters under sys.executable -S -B
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("script_name", ["wait_pr.py", "wait_action.py", "wait_issue.py"])
async def test_bundled_waiters_run_end_to_end_via_unwrapped_python_without_uv(
    tmp_path: Path,
    script_name: str,
) -> None:
    script = BUNDLED_SCRIPTS_DIR / script_name
    assert script.is_file()
    original_cmd = ["uv", "run", "--no-project", str(script), "--help"]

    # Empty PATH guarantees `uv` cannot be found; success proves direct Python execution.
    result = await run_supervised_command(
        command=original_cmd,
        cwd=str(tmp_path),
        timeout_seconds=15,
        label=f"test bundled {script_name}",
        extra_env={"PATH": ""},
    )

    assert result.exit_code == 0, result.stderr
    assert "usage:" in result.stdout.lower()
    # Preview still shows the original user command unchanged.
    assert command_line_preview(None, original_cmd).startswith("uv run --no-project ")


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell_command end-to-end unwrap")
async def test_unwrapped_child_runs_with_site_free_and_bytecode_free_flags(tmp_path: Path) -> None:
    script = _make_waiter_tree(
        tmp_path,
        script_name="wait_pr.py",
        content=(
            "import sys\n"
            "print(f'no_site={sys.flags.no_site} no_pyc={sys.flags.dont_write_bytecode} argv={sys.argv[1:]}')\n"
        ),
    )
    shell_cmd = f"uv run --no-project {shlex.quote(str(script))} --repo a/b --pr 9"

    # Empty PATH guarantees `uv` is never invoked.
    result = await run_supervised_command(
        shell_command=shell_cmd,
        cwd=str(tmp_path),
        timeout_seconds=15,
        label="test unwrapped flags",
        extra_env={"PATH": ""},
    )

    assert result.exit_code == 0, result.stderr
    assert result.stdout.strip() == "no_site=1 no_pyc=1 argv=['--repo', 'a/b', '--pr', '9']"
    assert not (script.parent / "__pycache__").exists()
