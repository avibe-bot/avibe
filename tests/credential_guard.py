"""Keep the pytest process away from ambient avault and macOS credentials."""

from __future__ import annotations

import os
import shlex
import shutil
import sys
import tempfile
from pathlib import Path

import pytest

_AVAULT_NAMES = {"avault", "avault.exe"}
_which = shutil.which
# Tests can simulate another platform by patching os.name or sys.platform.
# The audit hook still observes launches on the actual host.
_HostPath = type(Path())
_IS_MACOS = sys.platform == "darwin"
_FILE_STORE_BINARIES = (
    "AVIBE_TEST_AVAULT_SYSTEM_SECRET_BINARY",
    "AVIBE_TEST_AVAULT_GENERATE_BINARY",
    "AVIBE_TEST_AVAULT_FEEDBACK_BINARY",
)


class Guard:
    def __init__(self, session_home: Path, ambient_home: Path) -> None:
        self.session_home = session_home
        self.test_roots = [session_home]
        self.ambient_homes = {ambient_home.resolve()}
        if os.name != "nt":
            import pwd

            try:
                self.ambient_homes.add(Path(pwd.getpwuid(os.getuid()).pw_dir).resolve())
            except KeyError:
                pass  # A container UID need not have a passwd entry.
        self.allow_system_credentials = os.environ.get("AVIBE_TEST_ALLOW_SYSTEM_CREDENTIALS") == "1"
        self.file_store_binaries = {
            Path(value).resolve()
            for name in _FILE_STORE_BINARIES
            if (value := os.environ.get(name)) and Path(value).is_absolute()
        }
        self.refusals: list[str] = []

    def isolate_environment(self) -> None:
        # Relative/empty entries can resolve differently in a child with a new cwd.
        directories = (
            Path(entry) for entry in os.get_exec_path() if Path(entry).is_absolute()
        )
        local_bins = {(home / ".local" / "bin").resolve() for home in self.ambient_homes}
        os.environ["PATH"] = os.pathsep.join(
            str(directory)
            for directory in directories
            if directory.resolve() not in local_bins
            and not any((directory / name).exists() for name in _AVAULT_NAMES)
        )
        for name in ("TMPDIR", "TMP", "TEMP"):
            os.environ[name] = str(self.session_home)
        # Imports before conftest may already have cached the inherited temp path.
        tempfile.tempdir = str(self.session_home)

    def _is_test_path(self, path: Path) -> bool:
        return any(path.is_relative_to(root) for root in self.test_roots)

    def _is_test_candidate(self, path: Path) -> bool:
        try:
            return self._is_test_path(path.expanduser().resolve())
        except (OSError, ValueError, RuntimeError):
            return False  # Match avault discovery's malformed-entry policy.

    def install(self, describe) -> None:
        from core import avault_verification as avault

        search_dirs = avault._passive_search_dirs
        candidates = avault.iter_passive_avault_candidates

        def test_search_dirs(path_env=None, *, managed_first=False):
            # Avault also scans /opt/homebrew/bin and /usr/local/bin even when
            # neither is on PATH. Keep discovery exercised for fixture dirs.
            return [
                directory for directory in search_dirs(path_env, managed_first=managed_first)
                if self._is_test_candidate(directory)
            ]

        def test_candidates(configured_path=None, *, path_env=None, target=None):
            return [
                path for path in candidates(configured_path, path_env=path_env, target=target)
                if self._is_test_candidate(_HostPath(path))
            ]

        avault._passive_search_dirs = test_search_dirs
        avault.iter_passive_avault_candidates = test_candidates

        def refuse(event, target):
            message = describe(event, [str(target)])
            self.refusals.append(message)
            pytest.fail(f"refused access to ambient credentials: {message}")

        def audit(event, args):
            if event == "os.putenv" and os.fsdecode(args[0]).upper() == "HOME":
                if self._is_ambient_home(args[1]):
                    refuse(event, "ambient HOME")
            elif event in {"ctypes.dlsym", "ctypes.dlsym/handle"} and not self.allow_system_credentials:
                if str(args[1]).startswith(("SecItem", "SecKeychain")):
                    refuse(event, args[1])
            elif event in {"subprocess.Popen", "os.exec", "os.posix_spawn"}:
                executable, argv = args[:2]
                cwd, env = args[2:] if event == "subprocess.Popen" else (None, args[2])
                home = os.environ.get("HOME") if env is None else env.get("HOME") or env.get(b"HOME")
                if self._is_ambient_home(home):
                    refuse(event, "ambient HOME")
                blocked = self._blocked_executable(executable, argv, cwd, env)
                if blocked is not None:
                    refuse(event, blocked)

        sys.addaudithook(audit)

    def _is_ambient_home(self, home: str | bytes | None) -> bool:
        return home is not None and _HostPath(os.fsdecode(home)).resolve() in self.ambient_homes

    def _blocked_executable(self, executable, argv, cwd, env) -> Path | None:
        # Windows' subprocess audit event can supply a command line in place of argv.
        if isinstance(argv, str) and executable is None:
            # Avoid parsing shell syntax for unrelated Windows processes.
            head = argv.lstrip()
            executable = head[1:].partition('"')[0] if head.startswith('"') else head.partition(" ")[0]
        command = os.fsdecode(executable or (argv[0] if argv else ""))
        command_path = _HostPath(command)
        name = command_path.name
        directory = _HostPath(os.fsdecode(cwd or os.curdir))
        resolved = (directory / command_path).resolve() if command != name else None
        names = {name.lower(), resolved.name.lower()} if resolved else {name.lower()}
        if _IS_MACOS and "security" in names:
            return None if self.allow_system_credentials else command_path
        if not names & _AVAULT_NAMES:
            return None
        if isinstance(argv, str):
            argv = [word.strip('"') for word in shlex.split(argv, posix=False)]
        if resolved is None:
            path_env = os.pathsep.join(str(directory / entry) for entry in os.get_exec_path(env))
            path = _which(command, path=path_env)
            if path is None:
                return None  # The OS will also fail to find the command.
            resolved = _HostPath(path).resolve()
        words = [os.fsdecode(word) for word in argv[1:]]
        launch_env = os.environ if env is None else env
        store = launch_env.get("AVAULT_HOME", launch_env.get("HOME"))
        file_store = (
            words[:2] == ["--store", "file"]
            and bool(store)
            and self._is_test_path((directory / os.fsdecode(store)).resolve())
        )
        if not self._is_test_path(resolved):
            # Real file-store integration fixtures must name their binary
            # explicitly. Even this exception cannot select OS custody.
            return None if file_store and resolved in self.file_store_binaries else resolved
        if self.allow_system_credentials or file_store or words in (["verify"], ["--version"]):
            return None
        try:
            with resolved.open("rb") as stream:
                if stream.read(2) == b"#!":
                    return None  # Script fixtures can exercise any argv.
        except FileNotFoundError:
            return None
        return resolved
