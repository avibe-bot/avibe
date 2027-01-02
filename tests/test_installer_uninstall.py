"""The installers own uninstall (#2239).

`install.sh --uninstall` and `install.ps1 -Uninstall` cannot rely on the
installed Python, which may come from any earlier release or be broken, so each
carries its own copy of the launcher rule in
``vibe.upgrade.managed_stable_launchers``. The shared cases pin both copies to
the Python rule; the rest exercise the POSIX owner end to end. The Windows owner
runs end to end in the windows-install-smoke CI job.
"""

from __future__ import annotations

import os
import select
import shlex
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import pytest

from tests.test_install_generation_retirement import candidate
from vibe import upgrade


REPO_ROOT = Path(__file__).resolve().parents[1]
INSTALL_SCRIPT = REPO_ROOT / "install.sh"
INSTALL_POWERSHELL = REPO_ROOT / "install.ps1"
WINDOWS = os.name == "nt"
LAUNCHER = "vibe.exe" if WINDOWS else "vibe"
MARKER = f".{LAUNCHER}.avibe-generation"
SYSTEM_PATH = (
    [os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32")] if WINDOWS else ["/usr/bin", "/bin"]
)


@dataclass
class Layout:
    tmp: Path
    home: Path
    avibe_home: Path
    root: Path
    current: Path
    older: Path
    path_dirs: list[Path]
    uv_tool_bin: Path
    installer_dir: Path
    elsewhere: Path

    @property
    def search_path(self) -> str:
        return os.pathsep.join([*map(str, self.path_dirs), *SYSTEM_PATH])

    def env(self, **extra: str) -> dict[str, str]:
        # HOME alone selects the default home, as for most users.
        return {
            "HOME": str(self.home),
            "PATH": self.search_path,
            "UV_TOOL_BIN_DIR": str(self.uv_tool_bin),
            "LC_ALL": "C",
            **extra,
        }


@pytest.fixture
def layout(tmp_path):
    home = tmp_path / "home"
    avibe_home = home / ".avibe"
    root = avibe_home / "runtime" / "install-generations"
    dirs = [tmp_path / name for name in ("path-a", "path-b", "path-c", "uv-bin", "installer-bin", "elsewhere")]
    for directory in dirs:
        directory.mkdir(parents=True)
    (avibe_home / "config").mkdir(parents=True)
    (avibe_home / "config" / "config.json").write_text("{}\n", encoding="utf-8")
    (avibe_home / "state").mkdir()
    (avibe_home / "state" / "vibe.sqlite").write_bytes(b"user data")
    return Layout(
        tmp=tmp_path,
        home=home,
        avibe_home=avibe_home,
        root=root,
        current=candidate(root, "current", export_name=LAUNCHER, copy_export=WINDOWS),
        older=candidate(root, "older", export_name=LAUNCHER, copy_export=WINDOWS),
        path_dirs=dirs[:3],
        uv_tool_bin=dirs[3],
        installer_dir=dirs[4],
        elsewhere=dirs[5],
    )


def _foreign(path: Path, text: str = "#!/bin/sh\necho foreign\n") -> Path:
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)
    return path


def _copy(path: Path, exported: Path, *, marker: bool) -> Path:
    shutil.copy2(exported.resolve(), path)
    if marker:
        (path.parent / MARKER).write_text(str(exported.parent.parent.resolve()), encoding="utf-8")
    return path


def _symlink(path: Path, target: Path | str) -> Path:
    try:
        path.symlink_to(target)
    except OSError as error:
        if not WINDOWS:
            raise
        pytest.skip(f"this Windows session cannot create symbolic links: {error}")
    return path


def _hardlink(path: Path, exported: Path) -> Path:
    os.link(exported.resolve(), path)
    return path


def _replaced_copy(path: Path, exported: Path) -> Path:
    """A launcher someone replaced after Avibe copied it and wrote its marker."""
    _copy(path, exported, marker=True)
    path.unlink()
    return _foreign(path)


def _searched(directory: Path, layout: Layout) -> Path:
    directory.mkdir(parents=True)
    layout.path_dirs.append(directory)
    return directory


def _other_home(layout: Layout) -> Path:
    root = layout.tmp / "other" / ".avibe" / "runtime" / "install-generations"
    return candidate(root, "g", export_name=LAUNCHER, copy_export=WINDOWS)


def _unrecognized_generation(layout: Layout) -> Path:
    target = layout.root / "partial" / "bin" / LAUNCHER
    target.parent.mkdir(parents=True)
    return _foreign(target, "#!/bin/sh\n# partial\n")


SHARED_CASES = {
    # Shapes the Python owner manages; the uninstall removes each of them.
    "symlink": (lambda l: _symlink(l.path_dirs[0] / LAUNCHER, l.current), True, True),
    "relative-symlink": (
        lambda l: _symlink(l.path_dirs[0] / LAUNCHER, os.path.relpath(l.current, l.path_dirs[0])),
        True,
        True,
    ),
    "chained-symlink": (
        lambda l: _symlink(l.path_dirs[0] / LAUNCHER, _symlink(l.elsewhere / LAUNCHER, l.older)),
        True,
        True,
    ),
    "hardlink": (lambda l: _hardlink(l.path_dirs[0] / LAUNCHER, l.current), True, True),
    "marked-copy": (lambda l: _copy(l.path_dirs[0] / LAUNCHER, l.current, marker=True), True, True),
    "found-through-uv-tool-bin": (lambda l: _symlink(l.uv_tool_bin / LAUNCHER, l.current), True, True),
    "found-through-installer-dir": (lambda l: _symlink(l.installer_dir / LAUNCHER, l.older), True, True),
    # The Python owner will not move these, but deleting the root breaks them.
    "unmarked-copy": (lambda l: _copy(l.path_dirs[0] / LAUNCHER, l.current, marker=False), False, True),
    "dangling-into-root": (
        lambda l: _symlink(l.path_dirs[0] / LAUNCHER, l.root / "deleted" / "bin" / LAUNCHER),
        False,
        True,
    ),
    "unrecognized-generation": (
        lambda l: _symlink(l.path_dirs[0] / LAUNCHER, _unrecognized_generation(l)),
        False,
        True,
    ),
    # Nobody's to remove.
    "foreign-file": (lambda l: _foreign(l.path_dirs[0] / LAUNCHER), False, False),
    "foreign-symlink": (
        lambda l: _symlink(l.path_dirs[0] / LAUNCHER, _foreign(l.elsewhere / "other-vibe")),
        False,
        False,
    ),
    "copy-whose-marker-is-stale": (lambda l: _replaced_copy(l.path_dirs[0] / LAUNCHER, l.current), False, False),
    "another-homes-generation": (lambda l: _symlink(l.path_dirs[0] / LAUNCHER, _other_home(l)), False, False),
    "inside-a-uv-tool-environment": (
        lambda l: _symlink(_searched(l.tmp / "uv" / "tools" / "x" / "bin", l) / LAUNCHER, l.current),
        False,
        False,
    ),
    "not-searched": (lambda l: _symlink(l.elsewhere / LAUNCHER, l.current), False, False),
}


def _python_rule(layout: Layout, monkeypatch) -> set[str]:
    monkeypatch.setenv("AVIBE_HOME", str(layout.avibe_home))
    monkeypatch.setenv("PATH", layout.search_path)
    monkeypatch.setenv("UV_TOOL_BIN_DIR", str(layout.uv_tool_bin))
    monkeypatch.delenv(upgrade.CURRENT_VIBE_EXECUTABLE_ENV, raising=False)
    monkeypatch.setattr(upgrade, "INSTALLER_LAUNCHER_DIRS", (str(layout.installer_dir),))
    return {os.path.normcase(str(launcher)) for launcher, _ in upgrade.managed_stable_launchers()}


def _installer_shell(layout: Layout, command: str, **env: str) -> subprocess.CompletedProcess[str]:
    """Run install.sh functions against the layout alone, never the host's directories."""
    source = INSTALL_SCRIPT.read_text(encoding="utf-8").rsplit('\nmain "$@"', 1)[0]
    script = f"{source}\nINSTALLER_LAUNCHER_DIRS=({shlex.quote(str(layout.installer_dir))})\n{command}\n"
    return subprocess.run(
        ["bash", "-c", script],
        cwd=layout.tmp,
        env=layout.env(**env),
        capture_output=True,
        text=True,
        timeout=60,
        # No controlling terminal, as under CI or an unattended pipe.
        start_new_session=True,
    )


def _powershell(layout: Layout, shell: str, command: str, *, strip: bool = True, **env: str) -> list[str]:
    """Run install.ps1 functions against the layout; the owner's own flow runs in CI."""
    source = INSTALL_POWERSHELL.read_text(encoding="utf-8").split("\n# Each option means one thing", 1)[0]
    script = layout.tmp / "installer-functions.ps1"
    installer_dir = str(layout.installer_dir).replace("'", "''")
    script.write_text(
        f"{source}\n$INSTALLER_LAUNCHER_DIRS = @('{installer_dir}')\n{command}\n",
        encoding="utf-8-sig",
    )
    result = subprocess.run(
        [shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(script)],
        # A shell started from Python keeps PowerShell 7's module path, which
        # Windows PowerShell cannot load; a user's own session has its default.
        env={
            **{name: value for name, value in os.environ.items() if name.upper() != "PSMODULEPATH"},
            **layout.env(USERPROFILE=str(layout.home), AVIBE_HOME=str(layout.avibe_home), APPDATA=str(layout.tmp)),
            **env,
        },
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return [line.strip() if strip else line for line in result.stdout.splitlines() if line.strip()]


def _powershell_rule(layout: Layout, shell: str) -> set[str]:
    launchers = _powershell(
        layout, shell, "Get-ManagedLaunchers (Join-Path (Get-RuntimeHome) 'runtime\\install-generations')"
    )
    return {os.path.normcase(launcher) for launcher in launchers}


def _rule_implementations() -> list:
    if not WINDOWS:
        return ["install.sh"]
    # Resolved now: each case replaces PATH with its layout's before the shell runs.
    return [pytest.param(shutil.which(shell), id=shell) for shell in ("pwsh", "powershell") if shutil.which(shell)]


@pytest.mark.parametrize("implementation", _rule_implementations())
@pytest.mark.parametrize("case", SHARED_CASES)
def test_installer_launcher_rule_matches_the_python_owner(layout, monkeypatch, implementation, case):
    build, python_manages, uninstall_removes = SHARED_CASES[case]
    launcher = os.path.normcase(str(build(layout)))
    # A launcher the Python owner manages is always one the uninstall removes.
    assert not python_manages or uninstall_removes

    python_managed = _python_rule(layout, monkeypatch)
    if implementation == "install.sh":
        result = _installer_shell(layout, "managed_launchers")
        assert result.returncode == 0, result.stdout + result.stderr
        removed = set(result.stdout.splitlines())
    else:
        removed = _powershell_rule(layout, implementation)

    assert python_managed == ({launcher} if python_manages else set())
    assert removed == ({launcher} if uninstall_removes else set())


def test_installer_launcher_dirs_match_the_python_owner():
    """The shared cases replace these lists, so pin the shipped ones directly."""
    listed = ", ".join(f'"{directory}"' for directory in upgrade.INSTALLER_LAUNCHER_DIRS)
    assert f"$INSTALLER_LAUNCHER_DIRS = @({listed})" in INSTALL_POWERSHELL.read_text(encoding="utf-8")
    if WINDOWS:
        return
    source = INSTALL_SCRIPT.read_text(encoding="utf-8").rsplit('\nmain "$@"', 1)[0]
    result = subprocess.run(
        ["bash", "-c", f'{source}\nprintf "%s\\n" "${{INSTALLER_LAUNCHER_DIRS[@]}}"'],
        env={"HOME": "/home/u", "PATH": os.pathsep.join(SYSTEM_PATH)},
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.splitlines() == [
        directory.replace("~", "/home/u", 1) for directory in upgrade.INSTALLER_LAUNCHER_DIRS
    ]


@pytest.mark.skipif(not WINDOWS, reason="Windows path roots")
@pytest.mark.parametrize("shell", _rule_implementations())
def test_powershell_purge_guard_refuses_roots_and_the_profile(layout, shell):
    profile = str(layout.home)
    unsafe = ["C:\\", "\\\\server\\share", "\\\\server\\share\\", profile, str(layout.home.parent)]
    safe = [str(layout.avibe_home), "\\\\server\\share\\avibe"]
    listed = ", ".join("'" + path.replace("'", "''") + "'" for path in unsafe + safe)

    verdicts = _powershell(layout, shell, f"foreach ($path in @({listed})) {{ Test-PathHoldsHome $path }}")

    assert verdicts == ["True"] * len(unsafe) + ["False"] * len(safe)


posix_only = pytest.mark.skipif(WINDOWS, reason="the Windows owner runs end to end in windows-install-smoke")


def _stop_logging_generation(layout: Layout, exported: Path) -> None:
    """Make a generation's launcher record each stop and what still existed then."""
    exported.resolve().write_text(
        "#!/bin/sh\n"
        f"# generation {exported.parent.parent.name}\n"
        'if [ "$1" = stop ]; then\n'
        '  state=""\n'
        '  for path in $VIBE_TEST_WATCH; do [ -e "$path" ] && state="$state+" || state="$state-"; done\n'
        '  printf "stop %s %s %s\\n" "$0" "$AVIBE_HOME" "$state" >> "$VIBE_TEST_LOG"\n'
        '  exit "${VIBE_TEST_STOP_STATUS:-0}"\n'
        "fi\n",
        encoding="utf-8",
    )


@pytest.fixture
def installed(layout):
    """Two managed launchers, one foreign launcher, and the user's data."""
    for exported in (layout.current, layout.older):
        _stop_logging_generation(layout, exported)
    first = _symlink(layout.path_dirs[0] / LAUNCHER, layout.current)
    (first.parent / MARKER).write_text(str(layout.current.parent.parent.resolve()), encoding="utf-8")
    # A root host's second launcher: the installer's fixed location, copied.
    second = _copy(layout.installer_dir / LAUNCHER, layout.current, marker=True)
    foreign = _foreign(layout.path_dirs[1] / LAUNCHER)
    # A marker naming a generation this home deletes, beside a launcher that
    # has since been replaced by something else.
    (foreign.parent / MARKER).write_text(str(layout.older.parent.parent.resolve()), encoding="utf-8")
    legacy_home = _symlink(layout.home / ".vibe_remote", layout.avibe_home)
    log = layout.tmp / "calls.log"
    watch = " ".join(str(path) for path in (layout.root, first, second))
    return layout, first, second, foreign, legacy_home, {"VIBE_TEST_LOG": str(log), "VIBE_TEST_WATCH": watch}


def _calls(layout: Layout) -> list[str]:
    log = layout.tmp / "calls.log"
    return log.read_text(encoding="utf-8").splitlines() if log.exists() else []


def _assert_untouched(layout: Layout, first: Path, second: Path, foreign: Path, legacy_home: Path) -> None:
    assert first.is_symlink() and second.is_file() and foreign.is_file()
    assert (first.parent / MARKER).is_file() and (foreign.parent / MARKER).is_file()
    assert {path.name for path in layout.root.iterdir()} == {"current", "older"}
    assert (layout.avibe_home / "state" / "vibe.sqlite").read_bytes() == b"user data"
    assert legacy_home.is_symlink()


@posix_only
def test_uninstall_removes_avibe_and_keeps_user_data(installed):
    layout, first, second, foreign, legacy_home, env = installed
    foreign_bytes = foreign.read_bytes()

    result = _installer_shell(layout, "main --uninstall", **env)

    assert result.returncode == 0, result.stdout + result.stderr
    # One stop, through a managed launcher, while every file was still there.
    assert _calls(layout) == [f"stop {first} {layout.avibe_home} +++"]
    for removed in (first, second, first.parent / MARKER, second.parent / MARKER, foreign.parent / MARKER):
        assert not removed.exists() and not removed.is_symlink()
    assert not layout.root.exists()
    assert foreign.read_bytes() == foreign_bytes
    assert (layout.avibe_home / "config" / "config.json").is_file()
    assert (layout.avibe_home / "state" / "vibe.sqlite").read_bytes() == b"user data"
    assert legacy_home.is_symlink()
    assert f"Another vibe command remains at {foreign}" in result.stdout
    assert "Avibe was removed." in result.stdout
    kept = result.stdout.split("Your data was kept in:\n", 1)[1]
    assert kept.startswith(f"  {layout.avibe_home}\n  {legacy_home} -> {layout.avibe_home}\n")
    assert "  bash -o pipefail -c 'curl -fsSL https://avibe.bot/install.sh | bash -s -- --uninstall --purge'\n" in kept


@posix_only
def test_a_purge_without_a_terminal_needs_yes_and_deletes_nothing(installed):
    layout, first, second, foreign, legacy_home, env = installed

    result = _installer_shell(layout, "main --uninstall --purge", **env)

    assert result.returncode == 1
    listed = result.stdout.split("This permanently deletes:", 1)[1]
    for path in (first, second, layout.root, layout.avibe_home, legacy_home):
        assert f"  {path}" in listed
    assert "bash -s -- --uninstall --purge --yes'" in result.stdout
    assert "Nothing was removed." in result.stdout
    assert _calls(layout) == []
    _assert_untouched(layout, first, second, foreign, legacy_home)


@posix_only
def test_a_confirmed_purge_lists_then_deletes_the_data(installed):
    layout, first, second, foreign, legacy_home, env = installed

    result = _installer_shell(layout, "main --uninstall --purge --yes", **env)

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.index("This permanently deletes:") < result.stdout.index("Removed")
    assert not layout.avibe_home.exists() and not legacy_home.is_symlink()
    assert not first.is_symlink() and not second.exists()
    assert foreign.is_file()
    assert "Avibe and its data were removed." in result.stdout
    assert "Your data was kept" not in result.stdout


def _read_terminal(terminal: int, *, until: bytes | None = None, timeout: float = 30) -> bytes:
    output = b""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and (until is None or until not in output):
        if not select.select([terminal], [], [], 0.1)[0]:
            continue
        try:
            chunk = os.read(terminal, 4096)
        except OSError:  # the child closed the terminal
            break
        if not chunk:
            break
        output += chunk
    return output


@posix_only
@pytest.mark.parametrize("answer, confirmed", [("n", False), ("", False), ("y", True)])
def test_a_purge_piped_into_bash_confirms_on_the_terminal(installed, answer, confirmed):
    """`curl ... | bash` feeds the script through stdin, so the answer comes from /dev/tty."""
    import pty

    layout, first, second, foreign, legacy_home, env = installed
    source = INSTALL_SCRIPT.read_text(encoding="utf-8").rsplit('\nmain "$@"', 1)[0]
    piped = layout.tmp / "piped-install.sh"
    piped.write_text(
        f'{source}\nINSTALLER_LAUNCHER_DIRS=({shlex.quote(str(layout.installer_dir))})\nmain "$@"\n', encoding="utf-8"
    )
    bash = shutil.which("bash", path=layout.search_path)
    child, terminal = pty.fork()
    if child == 0:  # pragma: no cover - replaced by exec
        os.execve(bash, [bash, "-c", f"bash -s -- --uninstall --purge < {shlex.quote(str(piped))}"], layout.env(**env))
    output = _read_terminal(terminal, until=b"[y/N]")
    os.write(terminal, f"{answer}\n".encode())
    output += _read_terminal(terminal)
    _, status = os.waitpid(child, 0)
    text = output.decode(errors="replace")

    assert b"[y/N]" in output, text
    if confirmed:
        assert os.waitstatus_to_exitcode(status) == 0, text
        assert not layout.avibe_home.exists() and not layout.root.exists()
    else:
        assert os.waitstatus_to_exitcode(status) == 1, text
        assert "Purge cancelled. Nothing was removed." in text
        _assert_untouched(layout, first, second, foreign, legacy_home)


@posix_only
@pytest.mark.parametrize(
    "shape, options, stop_status, blocks",
    [
        ("connector-in-install-generations", "--uninstall", "0", True),
        ("child-exiting-after-a-clean-stop", "--uninstall", "0", False),
        ("mentions-an-unrelated-path", "--uninstall", "0", False),
        ("connector-in-the-kept-home", "--uninstall", "0", False),
        ("connector-in-the-purged-home", "--uninstall --purge --yes", "0", True),
        ("connector-in-the-home-after-a-failed-stop", "--uninstall", "1", True),
        ("nothing-left-after-a-failed-stop", "--uninstall", "1", False),
    ],
)
def test_uninstall_waits_for_any_process_using_what_it_deletes(installed, shape, options, stop_status, blocks):
    """No process may run from, or name, what goes; without a confirmed stop, the home counts too."""
    layout, first, second, foreign, legacy_home, env = installed
    unrelated = layout.tmp / "unrelated" / "runtime" / "install-generations"
    command, seconds = {
        "connector-in-install-generations": (f"{layout.root}/current/bin/cloudflared tunnel run", 60),
        "child-exiting-after-a-clean-stop": (f"{layout.root}/current/bin/python -m vibe.log_sink", 2),
        "mentions-an-unrelated-path": (f"harmless --config={unrelated}/current", 60),
        "connector-in-the-kept-home": (f"{layout.avibe_home}/bin/cloudflared tunnel run", 60),
        "connector-in-the-purged-home": (f"{layout.avibe_home}/bin/cloudflared tunnel run", 60),
        "connector-in-the-home-after-a-failed-stop": (f"{layout.avibe_home}/bin/cloudflared tunnel run", 60),
        "nothing-left-after-a-failed-stop": ("harmless", 60),
    }[shape]
    process = subprocess.Popen(["bash", "-c", f"exec -a {shlex.quote(command)} sleep {seconds}"])
    # A permanent blocker (sleep 60) never exits during uninstall; shorten the 5x
    # wall-clock sleep while keeping all six live blocking_processes scans real
    # (0.05s still lets the spawned bash child complete `exec -a` on loaded CI).
    # The exiting-child case (seconds == 2) keeps real sleep 1.
    prefix = "sleep() { command sleep 0.05; }\n" if blocks else ""
    try:
        result = _installer_shell(layout, f"{prefix}main {options}", VIBE_TEST_STOP_STATUS=stop_status, **env)
    finally:
        process.kill()
        process.wait()

    # A failed stop asks every managed launcher; a clean one stops at the first.
    assert len(_calls(layout)) == (1 if stop_status == "0" else 2)
    if blocks:
        assert result.returncode == 1
        assert f"  pid {process.pid} {command} {seconds}" in result.stdout
        assert "Stop them, then run the uninstall again." in result.stdout
        _assert_untouched(layout, first, second, foreign, legacy_home)
        return
    assert result.returncode == 0, result.stdout + result.stderr
    assert not layout.root.exists() and not first.is_symlink()
    if stop_status == "0":
        assert "Stopped the Avibe service" in result.stdout
    else:
        assert "The installed vibe could not stop the service." in result.stdout
        assert "such as a managed OpenCode server, could not be confirmed stopped" in result.stdout


DESKTOP_TRAMPOLINE = (
    "#!/bin/sh\n# AVIBE_DESKTOP_TRAMPOLINE_V1\n# Managed by Avibe Desktop. Do not edit by hand.\nexit 1\n"
)
QUIT_DESKTOP = "  Quit Avibe Desktop, then run this again."
STOP_THEM = "  Stop them, then run the uninstall again."
DESKTOP_TAKE_OVER_CASES = {
    # case: (where the trampoline is, purge, processes running, of those the ones that block, last line)
    "keeps-the-desktop-running": ("first", False, ("desktop",), (), None),
    # The trampoline says who owns the service, not that it runs.
    "desktop-not-running": ("first", False, (), (), None),
    "purge-refuses-while-the-desktop-runs": ("first", True, ("desktop", "bundle"), ("desktop", "bundle"), QUIT_DESKTOP),
    "no-trampoline-counts-the-home": (None, False, ("desktop",), ("desktop",), STOP_THEM),
    "a-launcher-process-still-blocks": ("first", False, ("desktop", "launcher"), ("launcher",), STOP_THEM),
    # The Desktop takes over the default home only; another home's install keeps today's rule.
    "another-home-counts-the-home": ("first", False, ("desktop",), ("desktop",), STOP_THEM),
    # A purge removes the link to a linked home, which the Desktop's service still names.
    "purge-refuses-for-a-linked-home": ("first", True, ("desktop",), ("desktop",), QUIT_DESKTOP),
    # Quitting the Desktop would not clear a process that is not its own.
    "purge-with-another-blocker-says-stop-them": (
        "first",
        True,
        ("desktop", "launcher"),
        ("desktop", "launcher"),
        STOP_THEM,
    ),
    # Without a take-over the Desktop is not why the uninstall refuses.
    "no-take-over-purge-says-stop-them": (None, True, ("desktop",), ("desktop",), STOP_THEM),
    # The vibe this user runs is still the CLI's; a trampoline later on PATH is not a take-over.
    "a-later-path-trampoline-is-not-a-take-over": ("later", False, ("desktop",), ("desktop",), STOP_THEM),
    # A process naming itself after the Desktop's Runtime is judged by what it executes.
    "a-desktop-named-argv0-is-not-the-desktop": ("first", True, ("impostor",), ("impostor",), STOP_THEM),
}


def _desktop_bundle(root: Path, identifier: str = "bot.avibe.desktop") -> Path:
    contents = root / "Avibe.app" / "Contents"
    (contents / "MacOS").mkdir(parents=True)
    (contents / "Info.plist").write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n<plist version="1.0">\n<dict>\n'
        f"\t<key>CFBundleIdentifier</key>\n\t<string>{identifier}</string>\n</dict>\n</plist>\n",
        encoding="utf-8",
    )
    return _foreign(contents / "MacOS" / "avibe-node")


def _desktop_runtime_file(home: Path) -> Path:
    runtime = home / "Library" / "Application Support" / "bot.avibe.desktop" / "runtime" / "trees.noindex" / "r1"
    (runtime / "bin").mkdir(parents=True)
    return _foreign(runtime / "bin" / "python3")


def _executables(mapping: dict[int, Path]) -> str:
    """Report these pids as executing these files; every other pid as the system records it."""
    cases = "".join(f"        {pid}) printf '%s\\n' {shlex.quote(str(path))} ;;\n" for pid, path in mapping.items())
    return (
        "eval \"$(declare -f process_executable | sed '1s/process_executable/system_process_executable/')\"\n"
        "process_executable() {\n"
        '    case "$1" in\n'
        f"{cases}"
        '        *) system_process_executable "$1" ;;\n'
        "    esac\n"
        "}\n"
    )


@posix_only
@pytest.mark.parametrize("case", DESKTOP_TAKE_OVER_CASES)
def test_uninstall_after_a_desktop_take_over(layout, case):
    """After Avibe Desktop takes over the default home, its live service is not the old install's to stop.

    The take-over replaces the vibe on PATH with Desktop's trampoline and runs
    the home's service from Desktop's own Runtime, whose processes name the
    home. The old install's uninstall leaves both alone; a purge, which would
    delete the home under that service, still refuses.
    """
    where, purge, running, blocking, last_line = DESKTOP_TAKE_OVER_CASES[case]
    linked = case == "purge-refuses-for-a-linked-home"
    if linked:
        target = layout.tmp / "linked-avibe-home"
        layout.avibe_home.rename(target)
        _symlink(layout.avibe_home, target)
    _stop_logging_generation(layout, layout.current)
    trampoline = layout.path_dirs[1 if where == "later" else 0] / LAUNCHER
    if where is None:
        # The same text without the marker line is just another program.
        _foreign(trampoline, DESKTOP_TRAMPOLINE.replace("# AVIBE_DESKTOP_TRAMPOLINE_V1\n", ""))
    else:
        _foreign(trampoline, DESKTOP_TRAMPOLINE)
    trampoline_bytes = trampoline.read_bytes()
    cli = None
    if where == "later":
        # The CLI's own launcher, first on PATH.
        cli = _symlink(layout.path_dirs[0] / LAUNCHER, layout.current)
    # A launcher the take-over did not replace, still serving this home.
    leftover = _copy(layout.installer_dir / LAUNCHER, layout.current, marker=True)
    runtime_python = _desktop_runtime_file(layout.home)
    bundle_node = _desktop_bundle(layout.tmp / "Applications")
    commands = {
        "desktop": f"{runtime_python} -m vibe.log_sink {layout.avibe_home}/logs/service.log",
        "bundle": f"{bundle_node} {layout.avibe_home}/ui/server.js",
        "impostor": f"{runtime_python} -m vibe.log_sink {layout.avibe_home}/logs/service.log",
        "launcher": f"{leftover} service run",
    }
    env = {
        "VIBE_TEST_LOG": str(layout.tmp / "calls.log"),
        "VIBE_TEST_WATCH": str(layout.root),
        # Were a launcher asked, it could not confirm a stop.
        "VIBE_TEST_STOP_STATUS": "1",
    }
    managed = where == "first" and case != "another-home-counts-the-home"
    if case == "another-home-counts-the-home":
        # The same directory, named as an explicit AVIBE_HOME of another user's account.
        env.update(HOME=str(layout.tmp / "another-user"), AVIBE_HOME=str(layout.avibe_home))
    processes = {
        name: subprocess.Popen(["bash", "-c", f"exec -a {shlex.quote(commands[name])} sleep 60"]) for name in running
    }
    # What each process executes; the impostor keeps what the system records (sleep).
    files = {"desktop": runtime_python, "bundle": bundle_node}
    executables = {process.pid: files[name] for name, process in processes.items() if name in files}
    options = "--uninstall --purge --yes" if purge else "--uninstall"
    prefix = "sleep() { command sleep 0.05; }\n" if blocking else ""
    try:
        result = _installer_shell(layout, f"{prefix}{_executables(executables)}main {options}", **env)
        alive = {name: process.poll() is None for name, process in processes.items()}
    finally:
        for process in processes.values():
            process.kill()
            process.wait()
    output = result.stdout + result.stderr

    # The trampoline and the Desktop's service are never the uninstall's.
    assert trampoline.read_bytes() == trampoline_bytes
    assert all(alive.values()), output
    assert (layout.avibe_home / "state" / "vibe.sqlite").read_bytes() == b"user data"
    if managed:
        # Stopping through a leftover launcher would stop the Desktop's service.
        assert _calls(layout) == []
    else:
        # Today's rule: every launcher is asked; without a confirmed stop, anything using the home blocks.
        asked = [launcher for launcher in (cli, leftover) if launcher is not None]
        assert _calls(layout) == [f"stop {launcher} {layout.avibe_home} +" for launcher in asked]
    # Each listed process shows its first 200 characters; Linux adds its executable.
    lines = result.stdout.splitlines()
    listed = {
        name
        for name, process in processes.items()
        if any(line.startswith(f"  pid {f'{process.pid} {commands[name]} 60'[:200]}") for line in lines)
    }
    assert listed == set(blocking), output

    if not blocking:
        assert result.returncode == 0, output
        assert not leftover.exists() and not layout.root.exists()
        said = {
            "Avibe Desktop runs this home's service, so the uninstall left it running.": bool(running),
            "Avibe Desktop manages this home's service, so the uninstall did not stop anything.": not running,
        }
        assert {line: line in result.stdout for line in said} == said, output
        assert "could not be confirmed stopped" not in result.stdout
        assert f"Avibe Desktop's vibe launcher remains at {trampoline}" in result.stdout
        assert "Avibe was removed." in result.stdout
        return
    assert result.returncode == 1, output
    assert "These processes still use what the uninstall would delete, so nothing was removed:" in result.stdout
    assert result.stdout.rstrip().splitlines()[-1] == last_line
    assert ("Stop them" in result.stdout) == (last_line == STOP_THEM)
    # Nothing was removed.
    assert layout.avibe_home.is_symlink() == linked
    assert leftover.is_file() and (leftover.parent / MARKER).is_file()
    assert cli is None or cli.is_symlink()
    assert {path.name for path in layout.root.iterdir()} == {"current", "older"}
    assert (layout.avibe_home / "config" / "config.json").is_file()


@posix_only
def test_process_executable_is_what_the_system_records_not_argv0(layout):
    fake = _desktop_runtime_file(layout.home)
    process = subprocess.Popen(["bash", "-c", f"exec -a {shlex.quote(str(fake))} sleep 60"])
    try:
        time.sleep(0.5)
        result = _installer_shell(layout, f"process_executable {process.pid}")
    finally:
        process.kill()
        process.wait()

    assert result.returncode == 0, result.stdout + result.stderr
    assert os.path.realpath(result.stdout.strip()) == os.path.realpath(shutil.which("sleep"))


@posix_only
@pytest.mark.parametrize(
    "shape, desktop",
    [
        ("runtime-in-its-data-directory", True),
        ("inside-its-app-bundle", True),
        ("inside-another-app-bundle", False),
        ("missing-file", False),
        ("system-binary", False),
        ("nothing", False),
    ],
)
def test_desktop_executables_are_its_runtime_and_its_bundle(layout, shape, desktop):
    executable = {
        "runtime-in-its-data-directory": lambda: _desktop_runtime_file(layout.home),
        "inside-its-app-bundle": lambda: _desktop_bundle(layout.tmp / "Applications"),
        "inside-another-app-bundle": lambda: _desktop_bundle(layout.tmp / "Other", identifier="com.example.other"),
        "missing-file": lambda: layout.home / "Library" / "Application Support" / "bot.avibe.desktop" / "gone",
        "system-binary": lambda: Path(shutil.which("sleep")),
        "nothing": lambda: "",
    }[shape]()

    result = _installer_shell(layout, f"is_desktop_executable {shlex.quote(str(executable))}")

    assert result.returncode == (0 if desktop else 1), result.stdout + result.stderr


@posix_only
def test_uninstall_removes_legacy_uv_tools_unless_uv_would_delete_a_foreign_launcher(layout):
    tool_dir = layout.tmp / "uv-tools"
    legacy_bin = layout.path_dirs[2]
    log = layout.tmp / "calls.log"
    current = tool_dir / "avibe-os"
    (current / "bin").mkdir(parents=True)
    _stop_logging_generation(layout, _foreign(current / "bin" / "vibe"))
    own = _symlink(legacy_bin / "vibe", current / "bin" / "vibe")
    (current / "uv-receipt.toml").write_text(f'[tool]\nentrypoints = [{{ name = "vibe", install-path = "{own}" }}]\n')
    legacy = tool_dir / "vibe-remote"
    legacy.mkdir()
    foreign = _foreign(layout.path_dirs[1] / "vibe")
    (legacy / "uv-receipt.toml").write_text(
        f'[tool]\nentrypoints = [{{ name = "vibe", install-path = "{foreign}" }}]\n'
    )
    # uv removes the tool environment and every launcher its receipt records.
    _foreign(
        layout.path_dirs[0] / "uv",
        "#!/bin/sh\n"
        'case "$1 $2" in\n'
        f'  "tool dir") echo {shlex.quote(str(tool_dir))} ;;\n'
        f'  "tool uninstall") echo "uv uninstall $3" >> {shlex.quote(str(log))}\n'
        f'    rm -rf {shlex.quote(str(tool_dir))}/"$3" {shlex.quote(str(own))} ;;\n'
        "  *) exit 2 ;;\n"
        "esac\n",
    )

    result = _installer_shell(layout, "main --uninstall", VIBE_TEST_LOG=str(log), VIBE_TEST_WATCH="")

    assert result.returncode == 1
    # With no managed launcher left, the legacy install's own launcher stops Avibe.
    assert _calls(layout) == [f"stop {current / 'bin' / 'vibe'} {layout.avibe_home} ", "uv uninstall avibe-os"]
    assert not current.exists() and not own.is_symlink()
    assert legacy.is_dir() and foreign.is_file()
    assert "Left the uv tool install vibe-remote in place" in result.stdout
    assert "Avibe was not completely removed." in result.stdout


@posix_only
def test_uninstall_without_an_installation_says_so(layout):
    shutil.rmtree(layout.root)

    result = _installer_shell(layout, "main --uninstall")

    assert result.returncode == 0, result.stdout + result.stderr
    assert "No Avibe installation was found, so nothing was removed." in result.stdout
    assert "Avibe was removed." not in result.stdout
    assert f"Your data was kept in:\n  {layout.avibe_home}\n" in result.stdout


@posix_only
@pytest.mark.parametrize("home", ["default", "explicit"])
def test_uninstall_removes_the_default_homes_login_agent_and_no_other(installed, home):
    layout, first, second, foreign, legacy_home, env = installed
    # What `vibe autostart on` writes, beside someone else's agent.
    agents = layout.home / "Library" / "LaunchAgents"
    agents.mkdir(parents=True)
    agent = _foreign(agents / "bot.avibe.autostart.plist", "<plist/>\n")
    other = _foreign(agents / "com.example.other.plist", "<plist/>\n")
    # Found before the host's own, which would act on the developer's real desktop session.
    _foreign(layout.path_dirs[2] / "launchctl", '#!/bin/sh\nprintf "launchctl %s\\n" "$*" >> "$VIBE_TEST_LOG"\n')
    if home == "explicit":
        instance = layout.tmp / "instance"
        (instance / "runtime").mkdir(parents=True)
        env = {**env, "AVIBE_HOME": str(instance)}

    result = _installer_shell(layout, "main --uninstall", **env)

    assert result.returncode == 0, result.stdout + result.stderr
    assert other.is_file()
    unloads = [call for call in _calls(layout) if call.startswith("launchctl ")]
    if home == "explicit":
        # The agent starts the default home, so another home's uninstall leaves it.
        assert agent.is_file() and unloads == []
        return
    assert not agent.exists()
    assert unloads == [f"launchctl bootout gui/{os.getuid()}/bot.avibe.autostart"]
    assert f"Removed the launch-at-login agent {agent}" in result.stdout


@posix_only
@pytest.mark.parametrize(
    "options, message",
    [
        ("--purge", "use it with --uninstall"),
        ("--uninstall --yes", "use it with --uninstall --purge"),
        ("--uninstall --launch", "cannot be combined"),
    ],
)
def test_uninstall_options_never_imply_one_another(installed, options, message):
    layout, first, second, foreign, legacy_home, env = installed

    result = _installer_shell(layout, f"main {options}", **env)

    assert result.returncode == 1
    assert message in result.stdout
    assert _calls(layout) == []
    _assert_untouched(layout, first, second, foreign, legacy_home)


@posix_only
@pytest.mark.parametrize(
    "home, reason",
    [("tmp", "it holds your home directory"), ("project", "it does not look like an Avibe home")],
)
def test_a_purge_refuses_a_home_that_is_not_safe_to_delete(installed, home, reason):
    layout, first, second, foreign, legacy_home, env = installed
    target = layout.tmp if home == "tmp" else layout.tmp / "project"
    (target / "runtime" if home == "tmp" else target / "config").mkdir(parents=True)

    result = _installer_shell(layout, "main --uninstall --purge --yes", **{**env, "AVIBE_HOME": str(target)})

    assert result.returncode == 1
    assert f"Refusing to purge {target}" in result.stdout and reason in result.stdout
    assert target.is_dir() and _calls(layout) == []
    _assert_untouched(layout, first, second, foreign, legacy_home)


def _linked_home(layout: Layout, shape: str, *, windows: bool) -> tuple[Path, list[Path], list[Path]]:
    """Build a home reached through links; return the profile, the links, and what they name."""
    profile = layout.home
    shutil.rmtree(layout.avibe_home)
    (profile / "keep.txt").write_text("the user's own file", encoding="utf-8")
    if shape == "chain":
        # ~/.avibe reaches the data through a link to a link.
        data = layout.tmp / "data" / "avibe"
        (data / "runtime").mkdir(parents=True)
        (data / "state").mkdir()
        hop = _symlink(layout.tmp / "hop", data)
        if windows:
            import _winapi

            _winapi.CreateJunction(str(hop), str(layout.avibe_home))
        else:
            _symlink(layout.avibe_home, hop)
        legacy = _symlink(profile / ".vibe_remote", layout.avibe_home)
        return profile, [layout.avibe_home, legacy], [data]
    # The profile itself is reached through a link, and ~/.vibe_remote names it.
    linked_profile = layout.tmp / "profile-link"
    if windows:
        import _winapi

        _winapi.CreateJunction(str(profile), str(linked_profile))
    else:
        _symlink(linked_profile, profile)
    legacy = _symlink(profile / ".vibe_remote", linked_profile)
    return linked_profile, [legacy], [profile]


@posix_only
@pytest.mark.parametrize("shape", ["chain", "link-to-the-profile"])
def test_a_purge_removes_links_and_never_what_they_name(layout, shape):
    profile, links, targets = _linked_home(layout, shape, windows=False)

    result = _installer_shell(layout, "main --uninstall --purge --yes", HOME=str(profile))

    assert result.returncode == 0, result.stdout + result.stderr
    assert not any(link.is_symlink() for link in links)
    assert all(target.is_dir() for target in targets)
    assert (layout.home / "keep.txt").read_text(encoding="utf-8") == "the user's own file"
    assert "It removes these links, not what they point to:" in result.stdout
    assert "pointed to. Delete it by hand if it is yours." in result.stdout


@pytest.mark.skipif(not WINDOWS, reason="junctions")
@pytest.mark.parametrize("shell", _rule_implementations())
@pytest.mark.parametrize("shape", ["chain", "link-to-the-profile"])
def test_powershell_purge_removes_links_and_never_what_they_name(layout, shell, shape):
    profile, links, targets = _linked_home(layout, shape, windows=True)

    _powershell(
        layout,
        shell,
        "$Purge = $true; $Yes = $true; Uninstall-Avibe | Out-Null",
        USERPROFILE=str(profile),
        AVIBE_HOME="",
    )

    assert not any(os.path.lexists(link) for link in links)
    assert all(target.is_dir() for target in targets)
    assert (layout.home / "keep.txt").read_text(encoding="utf-8") == "the user's own file"


def _wait_for_cim_processes(*pids: int, timeout_seconds: int = 10) -> str:
    """PowerShell prelude: wait until Win32_Process shows each pid with ExecutablePath and CommandLine."""
    if not pids:
        return ""
    return "".join(
        f"$deadline = [DateTime]::UtcNow.AddSeconds({timeout_seconds}); "
        "$seen = @(); "
        "while ($true) { "
        f'$seen = @(Get-CimInstance Win32_Process -Filter "ProcessId = {pid}" -ErrorAction Stop '
        "| Where-Object { $_.ExecutablePath -and $_.CommandLine }); "
        "if ($seen.Count -gt 0 -or [DateTime]::UtcNow -ge $deadline) { break }; "
        "Start-Sleep -Milliseconds 50 }; "
        f'if ($seen.Count -eq 0) {{ throw "process {pid} not visible with ExecutablePath and CommandLine in Win32_Process within {timeout_seconds}s" }}; '
        for pid in pids
    )


@pytest.mark.skipif(not WINDOWS, reason="Windows process table")
@pytest.mark.parametrize("shell", _rule_implementations())
def test_powershell_waits_for_a_process_using_what_it_deletes(layout, shell):
    unrelated = layout.tmp / "unrelated" / "runtime" / "install-generations"
    sleeper = "import time; time.sleep(120)"
    using = subprocess.Popen([sys.executable, "-c", sleeper, str(layout.root / "current" / "bin" / "cloudflared.exe")])
    mentioning = subprocess.Popen([sys.executable, "-c", sleeper, f"--config={unrelated}"])
    try:
        root = str(layout.root).replace("'", "''")
        wait_for_children = _wait_for_cim_processes(using.pid, mentioning.pid)
        blocking = _powershell(layout, shell, f"{wait_for_children}Get-BlockingProcesses -Paths @('{root}')")
    finally:
        for process in (using, mentioning):
            process.kill()
            process.wait()

    pids = {int(line.split(" ", 1)[0]) for line in blocking}
    assert using.pid in pids and mentioning.pid not in pids


def _spelled_home(layout: Layout, spelling: str) -> tuple[str, Path]:
    """Return an AVIBE_HOME spelling and the physical home it reaches."""

    def home_at(path: Path) -> Path:
        (path / "runtime" / "install-generations" / "g").mkdir(parents=True)
        (path / "state").mkdir()
        return path

    if spelling == "linked-ancestor":
        # The home is a real directory under a linked parent, as with /home -> /var/home.
        real = home_at(layout.tmp / "var-home" / "instance")
        _symlink(layout.tmp / "home-link", real.parent)
        return str(layout.tmp / "home-link" / "instance"), real
    if spelling == "dot-dot-through-a-link":
        # Spelled x/../instance, where x is a link: bash reads it as one directory,
        # and the kernel resolves another.
        home_at(layout.tmp / "sub" / "instance")
        reached = home_at(layout.tmp / "elsewhere" / "instance")
        (layout.tmp / "elsewhere" / "deep").mkdir()
        _symlink(layout.tmp / "sub" / "x", layout.tmp / "elsewhere" / "deep")
        return str(layout.tmp / "sub" / "x" / ".." / "instance"), reached
    real = home_at(layout.tmp / "instance")
    link = _symlink(layout.tmp / "instance-link", real)
    suffix = {"trailing-dot": "/.", "double-slash": "//", "trailing-slash": "/"}[spelling]
    return f"{link}{suffix}", real


@posix_only
@pytest.mark.parametrize(
    "spelling, succeeds",
    [
        ("trailing-dot", False),
        ("double-slash", False),
        ("trailing-slash", False),
        ("dot-dot-through-a-link", False),
        ("linked-ancestor", True),
    ],
)
@pytest.mark.parametrize("options", ["--uninstall", "--uninstall --purge --yes"])
def test_uninstall_deletes_directories_only_by_their_verified_physical_path(layout, spelling, succeeds, options):
    avibe_home, reached = _spelled_home(layout, spelling)
    purge = "--purge" in options

    result = _installer_shell(layout, f"main {options}", AVIBE_HOME=avibe_home)

    if succeeds:
        assert result.returncode == 0, result.stdout + result.stderr
        assert not (reached / "runtime" / "install-generations").exists()
        assert reached.exists() is not purge
        return
    assert result.returncode == 1
    # The directory the spelling reaches keeps everything.
    assert (reached / "runtime" / "install-generations" / "g").is_dir()
    assert (reached / "state").is_dir()


@posix_only
def test_a_purge_unlinks_an_explicit_home_named_with_trailing_slashes(layout):
    target = layout.tmp / "instance"
    (target / "runtime").mkdir(parents=True)
    (target / "state").mkdir()
    link = _symlink(layout.tmp / "instance-link", target)

    result = _installer_shell(layout, "main --uninstall --purge --yes", AVIBE_HOME=f"{link}///")

    assert result.returncode == 0, result.stdout + result.stderr
    assert not link.is_symlink()
    assert (target / "runtime").is_dir() and (target / "state").is_dir()
    assert f"Kept {target}, which {link} pointed to." in result.stdout


@posix_only
def test_a_purge_leaves_a_file_that_merely_has_a_home_name(layout):
    shutil.rmtree(layout.avibe_home)
    layout.avibe_home.write_text("someone else's file", encoding="utf-8")

    result = _installer_shell(layout, "main --uninstall --purge --yes")

    assert result.returncode == 0, result.stdout + result.stderr
    assert layout.avibe_home.read_text(encoding="utf-8") == "someone else's file"


@posix_only
@pytest.mark.parametrize("gaps", ["1", "1|3|5|6", "6"])
def test_uninstall_requires_consecutive_clear_lists(installed, gaps):
    layout, first, second, foreign, legacy_home, env = installed
    # process_table runs in a subshell. Count across calls, including a final confirmation.
    command = f"""
    process_table() {{
        echo look >> looks
        echo '1 0 other'
        case $(wc -l < looks | tr -d ' ') in
            {gaps}) ;;
            *) echo "4242 1 python $AVIBE_RUNTIME_HOME/logs" ;;
        esac
    }}
    sleep() {{ :; }}
    main --uninstall --purge --yes
    """
    result = _installer_shell(layout, command, **env)
    if gaps == "1|3|5|6":
        assert result.returncode == 0, result.stdout + result.stderr
        assert len((layout.tmp / "looks").read_text().splitlines()) == 6
        assert not layout.avibe_home.exists()
    else:
        assert result.returncode == 1 and "pid 4242 " in result.stdout
        _assert_untouched(layout, first, second, foreign, legacy_home)


@posix_only
def test_uninstall_removes_nothing_when_no_process_list_is_available(installed):
    layout, first, second, foreign, legacy_home, env = installed

    # As on a system with neither ps nor /proc.
    result = _installer_shell(layout, "process_table() { :; }\nmain --uninstall", **env)

    assert result.returncode == 1
    assert "No process list is available here" in result.stdout
    assert "Nothing was removed." in result.stdout
    _assert_untouched(layout, first, second, foreign, legacy_home)


def _link_directory(link: Path, target: Path) -> None:
    if WINDOWS:
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        _symlink(link, target)


def _generations_behind_a_link(layout: Layout, shape: str) -> tuple[Path, dict[str, str]]:
    """Move part of the home elsewhere and reach it through a link; return the real root."""
    if shape == "linked-runtime":
        external = layout.tmp / "external-runtime"
        shutil.move(str(layout.avibe_home / "runtime"), str(external))
        _link_directory(layout.avibe_home / "runtime", external)
        return external / "install-generations", {}
    if shape == "non-directory-root":
        shutil.rmtree(layout.root)
        layout.root.write_text("not a generation root", encoding="utf-8")
        return layout.root, {}
    external = layout.tmp / "external-home"
    shutil.move(str(layout.avibe_home), str(external))
    if shape == "linked-home":
        _link_directory(layout.avibe_home, external)
    else:
        # No ~/.avibe, so the installer selects this legacy alias as the home.
        _link_directory(layout.home / ".vibe_remote", external)
    return external / "runtime" / "install-generations", {}


GENERATION_GUARD_SHAPES = ["linked-runtime", "linked-home", "stale-legacy-alias", "non-directory-root"]


def _assert_generations_kept(root: Path, shape: str) -> None:
    if shape == "non-directory-root":
        assert root.read_text(encoding="utf-8") == "not a generation root"
    else:
        assert {path.name for path in root.iterdir()} == {"current", "older"}


@posix_only
@pytest.mark.parametrize("shape", GENERATION_GUARD_SHAPES)
def test_uninstall_deletes_the_generation_root_only_through_real_directories(layout, shape):
    external_root, _ = _generations_behind_a_link(layout, shape)
    # The fixture's generation exports link by the old path, so name the file itself.
    launcher = _symlink(
        layout.path_dirs[0] / LAUNCHER, external_root / "current" / "uv" / "tools" / "avibe-os" / "bin" / "vibe"
    )

    result = _installer_shell(layout, "main --uninstall")

    assert result.returncode == 1
    _assert_generations_kept(external_root, shape)
    # Launchers are links or files themselves, so they still go.
    assert not launcher.is_symlink()
    if shape == "non-directory-root":
        assert "is not a directory, and the uninstaller deletes only real directories." in result.stdout
    else:
        assert "and the uninstaller never deletes through a link." in result.stdout
    assert f"If it is yours, remove it with: rm -rf -- {shlex.quote(str(external_root.resolve()))}" in result.stdout
    assert "Avibe was not completely removed." in result.stdout


@posix_only
@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root can remove from a read-only directory")
def test_uninstall_keeps_the_generation_root_while_a_launcher_could_not_be_removed(installed):
    layout, first, second, foreign, legacy_home, env = installed
    first.parent.chmod(0o555)  # as a system directory the user cannot write
    try:
        result = _installer_shell(layout, "main --uninstall", **env)
    finally:
        first.parent.chmod(0o755)

    assert result.returncode == 1
    assert first.is_symlink() and not second.exists()
    assert {path.name for path in layout.root.iterdir()} == {"current", "older"}
    assert f"Left {layout.root} in place: {first} could not be removed" in result.stdout
    # It is reported once, as the managed launcher it is, not as another install.
    assert f"remains at {first}" not in result.stdout


@pytest.mark.skipif(not os.path.exists("/proc/self/exe"), reason="Linux names each process's executable")
def test_uninstall_waits_for_a_process_started_by_a_relative_path(installed):
    layout, first, second, foreign, legacy_home, env = installed
    binary = layout.root / "current" / "bin" / "cloudflared"
    # A copy of bash stands in for cloudflared and stays up in the script "60",
    # waiting on its stdin. A copy of sleep would not: on Ubuntu 26.04 it is the
    # uutils multi-call binary, which picks its tool by name and exits at once.
    shutil.copy2(shutil.which("bash"), binary)
    (binary.parent / "60").write_text("read -r _\n")
    process = subprocess.Popen(["./cloudflared", "60"], cwd=binary.parent, stdin=subprocess.PIPE)
    try:
        result = _installer_shell(layout, "sleep() { command sleep 0.05; }\nmain --uninstall", **env)
    finally:
        process.kill()
        process.wait()
        process.stdin.close()

    assert result.returncode == 1
    # The command line shows only ./cloudflared; the executable names the generation.
    assert f"  pid {process.pid} ./cloudflared 60 ({binary})" in result.stdout
    _assert_untouched(layout, first, second, foreign, legacy_home)


@pytest.mark.skipif(not WINDOWS, reason="junctions")
@pytest.mark.parametrize("shell", _rule_implementations())
@pytest.mark.parametrize("shape", GENERATION_GUARD_SHAPES)
def test_powershell_deletes_the_generation_root_only_through_real_directories(layout, shell, shape):
    external_root, _ = _generations_behind_a_link(layout, shape)
    env = {} if shape in ("linked-runtime", "non-directory-root") else {"AVIBE_HOME": ""}

    output = "\n".join(_powershell(layout, shell, "Uninstall-Avibe | Out-Null", **env))

    _assert_generations_kept(external_root, shape)
    if shape == "non-directory-root":
        assert "is not a directory, and the uninstaller deletes only real directories." in output
    else:
        assert "and the uninstaller never deletes through a link." in output
    assert "If it is yours, remove it with:" in output


@pytest.mark.skipif(not WINDOWS, reason="an open file cannot be deleted on Windows")
@pytest.mark.parametrize("shell", _rule_implementations())
def test_powershell_keeps_the_generation_root_while_a_launcher_could_not_be_removed(layout, shell):
    launcher = _copy(layout.path_dirs[0] / LAUNCHER, layout.current, marker=True)
    with launcher.open("rb"):  # held open, so Windows refuses to delete it
        output = "\n".join(_powershell(layout, shell, "Uninstall-Avibe | Out-Null"))

    assert launcher.is_file()
    assert {path.name for path in layout.root.iterdir()} == {"current", "older"}
    assert f"{launcher} could not be removed" in output


QUIT_DESKTOP = "  Quit Avibe from its icon in the system tray, then run this again."
STOP_THEM = "  Stop them, then run the uninstall again."


RUNS = "Avibe Desktop runs this home's service, so the uninstall left it running."
MANAGES = "Avibe Desktop manages this home's service, so the uninstall did not stop anything."


@pytest.mark.skipif(not WINDOWS, reason="Windows process table")
@pytest.mark.parametrize("shell", _rule_implementations())
@pytest.mark.parametrize(
    "taken_over, purge, linked, blocker, status, line",
    [
        (True, False, False, "desktop", 0, RUNS),
        (True, True, False, "desktop", 1, QUIT_DESKTOP),
        (False, False, False, "other", 1, STOP_THEM),
        (True, False, False, "launcher", 1, STOP_THEM),
        (True, True, True, "desktop", 1, QUIT_DESKTOP),
        (True, False, False, None, 0, MANAGES),
        (False, True, False, "desktop", 1, STOP_THEM),
        (True, True, False, "argv0", 1, STOP_THEM),
        ("behind-a-cli", False, False, "desktop", 1, STOP_THEM),
    ],
    ids=[
        "keeps-the-desktop-running",
        "purge-refuses-while-the-desktop-runs",
        "no-trampoline-counts-the-home",
        "a-launcher-process-still-blocks",
        "purge-refuses-for-a-linked-home",
        "desktop-not-running",
        "no-take-over-purge-says-stop-them",
        "a-desktop-named-argv0-is-not-the-desktop",
        "a-later-path-trampoline-is-not-a-take-over",
    ],
)
def test_powershell_uninstall_after_a_desktop_take_over(layout, shell, taken_over, purge, linked, blocker, status, line):
    """After a take-over the desktop app runs the home's service from its own Runtime, and its
    log sinks name the home. rc9's Stage 2 gate (run 50806473033) saw the uninstall refuse while
    the desktop app ran. A take-over is the vibe this home runs being the desktop app's vibe.cmd.
    Only what the uninstall deletes may block it then; a purge always checks the home and each
    link to it, a process of the install-generations root still blocks, and without a take-over
    an unconfirmed stop still counts the home. The quit line is for a purge under a take-over
    whose every blocker executes the desktop app's files; the info line says the service keeps
    running only when something of the desktop app runs.
    """
    local_app_data = layout.home / "AppData" / "Local"
    runtime = local_app_data / "bot.avibe.desktop" / "runtime"
    runtime.mkdir(parents=True)
    known = _powershell(layout, shell, "[Environment]::GetFolderPath([Environment+SpecialFolder]::LocalApplicationData)")
    assert known == [str(local_app_data)], "the desktop app's data must follow the test profile"
    trampoline = layout.uv_tool_bin / "vibe.cmd"
    path = layout.search_path
    if taken_over:
        trampoline.write_text(
            "@echo off\r\nrem AVIBE_DESKTOP_TRAMPOLINE_V1\r\nrem Managed by Avibe Desktop.\r\n", encoding="utf-8"
        )
        path = os.pathsep.join([str(layout.uv_tool_bin), layout.search_path])
    if taken_over == "behind-a-cli":
        # Another vibe comes first on PATH: the trampoline is not what this home runs.
        _foreign(layout.path_dirs[0] / "vibe.exe")
        path = os.pathsep.join([layout.search_path, str(layout.uv_tool_bin)])
    real_home = layout.tmp / "real-avibe-home"
    if linked:
        shutil.move(str(layout.avibe_home), str(real_home))
        _link_directory(layout.avibe_home, real_home)
    log = layout.avibe_home / "logs" / "vibe_remote.log"
    sleep = "import time; time.sleep(120)"
    popen: dict = {}
    command = {
        # Like the desktop service's log sink: runs from the desktop app's Runtime, names the home.
        "desktop": [
            shutil.copy2(Path(os.environ["SystemRoot"]) / "System32" / "cmd.exe", runtime / "cmd.exe"),
            "/d", "/c", f"ping -n 120 127.0.0.1 >nul & rem {log}",
        ],
        "other": [sys.executable, "-c", sleep, str(log)],
        "launcher": [sys.executable, "-c", sleep, str(layout.root / "current" / "bin" / "cloudflared.exe")],
        # Its command line starts with the desktop app's Runtime, but it executes Python.
        "argv0": [str(runtime / "python.exe"), "-c", sleep, str(log)],
    }.get(blocker)
    if blocker == "argv0":
        popen["executable"] = sys.executable
    process = subprocess.Popen(command, **popen) if command else None
    wait_for_blocker = _wait_for_cim_processes(process.pid) if process is not None else ""
    options = "$Purge = $true; $Yes = $true; " if purge else ""
    try:
        output = _powershell(
            layout,
            shell,
            f'{wait_for_blocker}{options}"status=$(Uninstall-Avibe | Select-Object -Last 1)"',
            strip=False,
            PATH=path,
        )
        still_running = process is None or process.poll() is None
    finally:
        if process is not None:
            subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"], capture_output=True, check=False)
            process.wait()

    text = "\n".join(output)
    assert still_running
    assert output[-1] == f"status={status}", text
    assert (layout.avibe_home / "state" / "vibe.sqlite").read_bytes() == b"user data"
    assert trampoline.is_file() == bool(taken_over)
    if linked:
        assert os.path.lexists(layout.avibe_home) and real_home.is_dir()
    if status:
        assert f"pid {process.pid} " in text
        assert output[-2] == line, text
        assert {path.name for path in layout.root.iterdir()} == {"current", "older"}
    else:
        assert f"[INFO] {line}" in output, text
        assert not layout.root.exists()


@pytest.mark.skipif(not WINDOWS, reason="Windows process table")
@pytest.mark.parametrize("shell", _rule_implementations())
@pytest.mark.parametrize(
    "case",
    ["gap", "late-gap", "reused-ancestor", "reused-parent", "unreadable", "unknown-owner", "mixed", "recovers", "clear"],
)
def test_powershell_uninstall_requires_consecutive_clear_lists(layout, shell, case):
    command = r"""
    $Purge = $Yes = $true
    $script:looks = 0
    function Start-Sleep {}
    function Invoke-CimMethod {
        param($InputObject, $MethodName)
        if ($env:CASE -eq 'unknown-owner' -and $InputObject.ProcessId -eq 4242) { throw 'access denied' }
        $sid = if ($InputObject.ProcessId -eq 4242) { [Security.Principal.WindowsIdentity]::GetCurrent().User.Value }
               else { 'S-1-5-18' }
        [pscustomobject]@{ ReturnValue = 0; Sid = $sid }
    }
    function Get-CimInstance {
        $script:looks++
        $parent = if ($env:CASE -eq 'reused-ancestor') { 4242 } else { 9999 }
        [pscustomobject]@{ ProcessId = $PID; ParentProcessId = $parent; CreationDate = [datetime]'2026-01-02' }
        [pscustomobject]@{ ProcessId = 4; ParentProcessId = 0; Name = 'System'; ExecutablePath = ''; CommandLine = '' }
        [pscustomobject]@{ ProcessId = 8; ParentProcessId = 0; Name = 'node.exe'; ExecutablePath = ''; CommandLine = '' }
        if (($env:CASE -eq 'gap' -and $script:looks -eq 1) -or
            ($env:CASE -eq 'late-gap' -and $script:looks -eq 6) -or $env:CASE -eq 'clear') { return }
        $worker = [pscustomobject]@{
            ProcessId = 4242; ParentProcessId = 0; CreationDate = [datetime]'2026-01-03'; Name = 'python.exe'
            ExecutablePath = $null; CommandLine = $null
        }
        if ($env:CASE -eq 'reused-parent') { $worker.ParentProcessId = $PID; $worker.CreationDate = [datetime]'2026-01-01' }
        if ($env:CASE -eq 'recovers') {
            if ($script:looks -gt 1) { $worker.CommandLine = 'python other.py' }
        } elseif ($env:CASE -eq 'mixed') {
            [pscustomobject]@{ ProcessId = 4243; ParentProcessId = 0; ExecutablePath = ''; CommandLine = $env:AVIBE_HOME }
        } elseif ($env:CASE -notin 'unreadable', 'unknown-owner') {
            $worker.CommandLine = "python $env:AVIBE_HOME\logs"
        }
        $worker
    }
    Set-StrictMode -Version 2.0
    "status=$(Uninstall-Avibe | Select-Object -Last 1) looks=$script:looks"
    """
    output = _powershell(layout, shell, command, CASE=case)
    text = "\n".join(output)
    if case in ("clear", "recovers"):
        assert output[-1] == f"status=0 looks={2 if case == 'clear' else 3}", text
        assert not layout.avibe_home.exists()
        return
    assert output[-1].startswith("status=1 ") and "pid 4242" in text, text
    if case in ("unreadable", "unknown-owner", "mixed"):
        assert "cannot confirm" in text and "pid 4242 python.exe" in text and "looks=6" in text
        assert "No process list" not in text
    if case == "mixed":
        assert "pid 4243 " in text
    assert output[-2] == STOP_THEM.strip(), text
    assert (layout.avibe_home / "state" / "vibe.sqlite").read_bytes() == b"user data"
    assert {path.name for path in layout.root.iterdir()} == {"current", "older"}


@pytest.mark.skipif(not WINDOWS, reason="Windows process table")
@pytest.mark.parametrize("shell", _rule_implementations())
def test_powershell_removes_nothing_without_a_process_list(layout, shell):
    output = "\n".join(
        _powershell(
            layout, shell, "function Get-CimInstance { throw 'WMI is unavailable' }; Uninstall-Avibe | Out-Null"
        )
    )

    assert "No process list is available here" in output
    assert {path.name for path in layout.root.iterdir()} == {"current", "older"}


@posix_only
def test_uninstall_names_the_pip_that_can_remove_an_avibe_it_did_not_install(layout):
    shutil.rmtree(layout.root)
    pip_launcher = _foreign(
        layout.path_dirs[0] / "vibe",
        "#!/opt/python/bin/python3\nimport sys\nfrom vibe.cli import main\nif __name__ == '__main__':\n    sys.exit(main())\n",
    )

    result = _installer_shell(layout, "main --uninstall")

    assert result.returncode == 0, result.stdout + result.stderr
    assert pip_launcher.is_file()
    assert f"remains at {pip_launcher}, such as a pip install" in result.stdout
    assert "/opt/python/bin/python3 -m pip uninstall avibe-os vibe-remote" in result.stdout


def _fake_uv(layout: Layout, tool_dir: Path) -> None:
    """uv removes a tool's environment; `uv tool dir` names where they live."""
    log = shlex.quote(str(layout.tmp / "calls.log"))
    _foreign(
        layout.path_dirs[0] / "uv",
        "#!/bin/sh\n"
        'case "$1 $2" in\n'
        f'  "tool dir") echo {shlex.quote(str(tool_dir))} ;;\n'
        f'  "tool uninstall") echo "uv uninstall $3" >> {log}; rm -rf {shlex.quote(str(tool_dir))}/"$3" ;;\n'
        "  *) exit 2 ;;\n"
        "esac\n",
    )


@posix_only
def test_an_explicit_avibe_home_purges_only_that_home(installed):
    layout, first, second, foreign, legacy_home, env = installed
    instance = layout.tmp / "instance"
    (instance / "runtime").mkdir(parents=True)
    # A global uv tool install belongs to no chosen home.
    tool = layout.tmp / "uv-tools" / "avibe-os"
    tool.mkdir(parents=True)
    _fake_uv(layout, tool.parent)

    result = _installer_shell(layout, "main --uninstall --purge --yes", **{**env, "AVIBE_HOME": str(instance)})

    assert result.returncode == 0, result.stdout + result.stderr
    assert not instance.exists()
    # The default home's launchers, data, and uv tool belong to another installation.
    _assert_untouched(layout, first, second, foreign, legacy_home)
    assert tool.is_dir() and _calls(layout) == []
    assert "Leaving the uv tool install avibe-os in place" in result.stdout


@posix_only
@pytest.mark.parametrize("shape", ["wrong-legacy-link", "wrong-legacy-link-without-avibe-home", "explicit-legacy-home"])
def test_a_purge_deletes_only_the_selected_homes_data(installed, shape):
    layout, first, second, foreign, legacy_home, env = installed
    legacy_home.unlink()
    unrelated = layout.tmp / "unrelated"
    unrelated.mkdir()
    (unrelated / "notes.txt").write_text("not Avibe's", encoding="utf-8")
    if shape.startswith("wrong-legacy-link"):
        # Doctor reports this as a wrong link; without ~/.avibe it is also the home.
        legacy_home.symlink_to(unrelated)
        if shape.endswith("without-avibe-home"):
            shutil.rmtree(layout.avibe_home)
    else:
        (legacy_home / "runtime").mkdir(parents=True)
        env = {**env, "AVIBE_HOME": str(legacy_home)}

    result = _installer_shell(layout, "main --uninstall --purge --yes", **env)

    assert result.returncode == 0, result.stdout + result.stderr
    assert (unrelated / "notes.txt").read_text(encoding="utf-8") == "not Avibe's"
    if shape.startswith("wrong-legacy-link"):
        assert not layout.avibe_home.exists()
        assert not legacy_home.is_symlink()
        assert f"  {legacy_home} -> {unrelated}" in result.stdout
        assert f"Kept {unrelated}, which {legacy_home} pointed to." in result.stdout
    else:
        assert not legacy_home.exists()
        # ~/.avibe is the home Avibe uses without AVIBE_HOME, another installation.
        assert (layout.avibe_home / "state" / "vibe.sqlite").read_bytes() == b"user data"
        assert first.is_symlink() and layout.root.is_dir()


@pytest.mark.parametrize(
    "document, native_windows",
    [
        ("README.md", False),
        ("README_ZH.md", False),
        ("docs/INSTALL_FOR_AI.md", True),
        ("docs/INSTALL_FOR_AI_ZH.md", True),
    ],
)
def test_uninstall_recipes_point_to_the_installer(document, native_windows):
    text = (REPO_ROOT / document).read_text(encoding="utf-8")

    # Like the install command, a failed download fails the command.
    assert "bash -o pipefail -c 'curl -fsSL https://avibe.bot/install.sh | bash -s -- --uninstall'\n" in text
    assert "bash -o pipefail -c 'curl -fsSL https://avibe.bot/install.sh | bash -s -- --uninstall --purge'\n" in text
    powershell = "& ([scriptblock]::Create((irm https://avibe.bot/install.ps1))) -Uninstall"
    assert (f"{powershell}\n" in text and f"{powershell} -Purge\n" in text) is native_windows
    assert "uv tool uninstall" not in text and "rm -rf" not in text


@posix_only
def test_process_table_discards_partial_python_output_before_shell_fallback(tmp_path):
    """A failing python3 fast-path must not leak partial stdout lines into the shell fallback."""
    called_file = tmp_path / "python3-called.txt"
    harness = tmp_path / "probe.sh"
    harness.write_text(
        f"""#!/usr/bin/env bash
set -u
called_file={str(called_file)!r}
source <(sed -n '/^process_table()/,/^}}/p' {str(REPO_ROOT / 'install.sh')!r})
source <(sed -n '/^blocking_processes()/,/^}}/p' {str(REPO_ROOT / 'install.sh')!r})
# Simulate a python3 fast-path that emits an incomplete line then exits non-zero.
python3() {{
    printf '%s\\n' "$*" > "$called_file"
    printf 'CORRUPT_PARTIAL_LINE '
    return 1
}}
# On Linux (/proc/self/cmdline readable), verify the isolated python3 fast-path was
# invoked, its partial stdout was discarded, and process_table fell back cleanly.
if [ -r /proc/self/cmdline ]; then
    out="$(process_table)"
    [ -s "$called_file" ] || exit 97
    case "$(cat "$called_file")" in
        *-I*) ;;
        *) exit 96 ;;
    esac
    case "$out" in
        CORRUPT_PARTIAL_LINE*|*"CORRUPT_PARTIAL_LINE "*) exit 99 ;;
    esac
    [ -n "$out" ] || exit 98
fi
""",
        encoding="utf-8",
    )
    proc = subprocess.run(["bash", str(harness)], capture_output=True, text=True, timeout=15, check=False)
    assert proc.returncode == 0, proc.stdout + proc.stderr
