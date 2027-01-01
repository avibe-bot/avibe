"""Stable supervisor for one managed watch command."""

from __future__ import annotations

import json
import os
import signal
import stat
import subprocess
import sys
import threading
import time
from typing import Any, BinaryIO, Mapping

PROCESS_IDENTITY_ENV = "AVIBE_PROCESS_IDENTITY"
PROCESS_HOME_ENV = "AVIBE_PROCESS_HOME"
HIDE_CONSOLE_ENV = "AVIBE_SUPERVISOR_HIDE_CONSOLE"
WATCH_WORKER_PROTOCOL_VERSION = 1
WATCH_WORKER_ERROR_PREFIX = "AVIBE_WATCH_WORKER_ERROR:"
_MAX_SPEC_BYTES = 16 * 1024 * 1024
# ~3.17 years: portable positive integer accepted by GNU, BSD, and BusyBox sleep.
_POSIX_IDENTITY_ANCHOR_SLEEP_SECONDS = "100000000"
# Vetted fixed absolute paths only (never search inherited caller/project PATH
# with AVIBE_PROCESS_IDENTITY in the anchor environment).
_DARWIN_SLEEP_CANDIDATES = (
    "/opt/homebrew/bin/gsleep",
    "/opt/homebrew/opt/coreutils/libexec/gnubin/sleep",
    "/usr/local/bin/gsleep",
    "/usr/local/opt/coreutils/libexec/gnubin/sleep",
)
_POSIX_SLEEP_CANDIDATES = (
    "/bin/sleep",
    "/usr/bin/sleep",
)
# macOS SIP strips KERN_PROCARGS2 / environ() for system binaries under these
# prefixes, which breaks process_group_identity_status() when inspecting the
# anchor's AVIBE_PROCESS_IDENTITY marker.
_DARWIN_SIP_PREFIXES = (
    "/bin/",
    "/sbin/",
    "/usr/bin/",
    "/usr/sbin/",
    "/usr/lib/",
    "/usr/libexec/",
    "/System/",
)
_POSIX_PYTHON_ANCHOR_SCRIPT = (
    "import signal\n"
    "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
    "while True:\n"
    "    signal.pause()\n"
)
_BUNDLED_STDLIB_UV_WAITERS = frozenset({"wait_pr.py", "wait_action.py", "wait_issue.py"})
_BUNDLED_WAITER_PARENT_SUFFIX = ("background-watch-hook", "scripts")
_BUNDLED_WAITER_SIBLING_FILE = "_github_wait_common.py"
_BUNDLED_WAITER_HEADER_PROBE_BYTES = 4096
_PEP723_SCRIPT_MARKER = b"# /// script"
_SHELL_UNWRAP_FORBIDDEN_CHARS = frozenset("|&;<>()`$\n\r*?[]~#{}\x00")
_UV_ENV_OVERRIDES = ("UV_PYTHON", "UV_ENV_FILE", "UV_WORKING_DIR", "UV_CONFIG_FILE")
_SITE_INITIALIZED = False


class WatchWorkerProtocolError(ValueError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class _CommandSpawnError(Exception):
    """The operating system refused to start the requested command."""

    def __init__(self, error: OSError):
        super().__init__(str(error))
        self.os_errno = error.errno if isinstance(error.errno, int) else None


def encode_watch_worker_spec(
    *,
    command: list[str],
    shell_command: str | None,
) -> bytes:
    payload = {
        "version": WATCH_WORKER_PROTOCOL_VERSION,
        "command": command,
        "shell_command": shell_command,
    }
    return json.dumps(payload, ensure_ascii=True, separators=(",", ":")).encode("ascii")


def encode_watch_worker_error(
    code: str,
    detail: str | None = None,
    *,
    spawn_errno: int | None = None,
) -> str:
    payload: dict[str, Any] = {"code": code}
    if detail:
        payload["detail"] = detail
    if spawn_errno is not None:
        payload["spawnErrno"] = spawn_errno
    return WATCH_WORKER_ERROR_PREFIX + json.dumps(
        payload,
        ensure_ascii=True,
        separators=(",", ":"),
    )


def _watch_worker_error_payload(stderr: str) -> dict[str, Any] | None:
    if not stderr.startswith(WATCH_WORKER_ERROR_PREFIX):
        return None
    try:
        payload = json.loads(stderr[len(WATCH_WORKER_ERROR_PREFIX) :].strip())
    except (json.JSONDecodeError, UnicodeDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def decode_watch_worker_error(stderr: str) -> tuple[str, str | None] | None:
    payload = _watch_worker_error_payload(stderr)
    if payload is None:
        return None
    if not isinstance(payload.get("code"), str):
        return ("supervisorFailed", None)
    detail = payload.get("detail")
    return payload["code"], detail if isinstance(detail, str) else None


def decode_watch_worker_spawn_errno(stderr: str) -> int | None:
    """The OS error number that stopped the worker from starting its command.

    Structured, so a caller can tell a missing executable from one it may not
    run without reading the platform's wording of either.
    """

    code = (_watch_worker_error_payload(stderr) or {}).get("spawnErrno")
    return code if type(code) is int else None


#: The leaf i18n key per handshake failure the worker can report. The PROTOCOL is one
#: thing whichever lane spawned the supervisor, but the SENTENCE is not: the same
#: failure has to read as "watch worker" to somebody managing a watch and as "command"
#: to somebody managing a scheduled command task, so the namespace is the caller's and
#: only the leaf is fixed here.
_PROTOCOL_ERROR_I18N_LEAVES = {
    "specTooLarge": "protocolErrors.specTooLarge",
    "invalidEncoding": "protocolErrors.invalidEncoding",
    "invalidJson": "protocolErrors.invalidJson",
    "unsupportedVersion": "protocolErrors.unsupportedVersion",
    "invalidCommand": "protocolErrors.invalidCommand",
}


def localize_worker_error(
    stderr: str, translate: Any, *, namespace: str = "harness.watch"
) -> str:
    """Turn a worker's machine-readable error line into a sentence, or pass it through.

    LIVES HERE, beside the encoder, because both spawning lanes need it and only this
    module knows the wire format. ``core/watches.py`` had the only copy, so a scheduled
    command task whose executable did not exist stored the raw
    ``AVIBE_WATCH_WORKER_ERROR:{...}`` JSON as its ``last_error`` -- and then repeated
    it verbatim in the failure notice and in the Agent escalation prompt.

    ``translate`` is injected rather than imported: this module is also the child
    process's entry point, and it must stay importable without pulling the service's
    i18n stack in behind it. ``namespace`` selects which lane's copy to read, so the
    scheduled lane does not tell a user managing a cron job about a "watch worker".

    Anything that is not a worker error line is returned UNCHANGED -- ordinary command
    stderr is the common case, and it is nobody's to rewrite.
    """

    error = decode_watch_worker_error(stderr)
    if error is None:
        return stderr
    code, detail = error
    leaf = _PROTOCOL_ERROR_I18N_LEAVES.get(code)
    if leaf:
        detail = translate(f"{namespace}.{leaf}")
    elif not detail:
        detail = translate(f"{namespace}.unknownSupervisorFailure")
    return translate(f"{namespace}.supervisorFailed", detail=detail)


def _read_watch_worker_spec() -> tuple[list[str], str | None]:
    payload = sys.stdin.buffer.read(_MAX_SPEC_BYTES + 1)
    if len(payload) > _MAX_SPEC_BYTES:
        raise WatchWorkerProtocolError("specTooLarge")
    try:
        decoded = payload.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise WatchWorkerProtocolError("invalidEncoding") from exc
    try:
        parsed = json.loads(decoded)
    except json.JSONDecodeError as exc:
        raise WatchWorkerProtocolError("invalidJson") from exc
    if not isinstance(parsed, dict) or parsed.get("version") != WATCH_WORKER_PROTOCOL_VERSION:
        raise WatchWorkerProtocolError("unsupportedVersion")

    command = parsed.get("command")
    shell_command = parsed.get("shell_command")
    if (
        not isinstance(command, list)
        or any(not isinstance(part, str) for part in command)
        or not isinstance(shell_command, (str, type(None)))
        or bool(command) == bool(shell_command)
        or (command and not command[0])
        or (isinstance(shell_command, str) and not shell_command.strip())
    ):
        raise WatchWorkerProtocolError("invalidCommand")
    return command, shell_command


def _ensure_site_initialized() -> bool:
    """Lazily run ``site.main()`` once when the supervisor started with ``-S``."""
    global _SITE_INITIALIZED
    if _SITE_INITIALIZED or not sys.flags.no_site:
        _SITE_INITIALIZED = True
        return False
    _SITE_INITIALIZED = True
    try:
        import site

        site.main()
    except (ImportError, OSError):
        return False
    return True


def _install_windows_kill_on_close_job() -> Any:
    if os.name != "nt":
        return None
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "windows_job.py")
    if os.path.exists(path):
        import importlib.util

        # Beside this file, where the runner copies it with this one (``core.frozen_script``): the installed
        # package may already hold a newer version.
        spec = importlib.util.spec_from_file_location("avibe_windows_job", path)
        windows_job = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(windows_job)
    else:
        # Started from the installed package, as a runner released before the copies starts it while an
        # upgrade waits for its restart: the package's own version then matches this file.
        try:
            from core.agent_core.tools import windows_job
        except ImportError:
            if not _ensure_site_initialized():
                raise
            from core.agent_core.tools import windows_job
    return windows_job.create_kill_on_close_job()


def _forward_stream(source: BinaryIO, target: BinaryIO) -> None:
    while True:
        chunk = source.read(64 * 1024)
        if not chunk:
            return
        target.write(chunk)
        target.flush()


def _handle_posix_termination(_signal_number: int, _frame: Any) -> None:
    # The signal is delivered to the entire process group. The command should
    # decide whether to exit; the supervisor must remain for forced escalation.
    return None


def _install_posix_supervisor_signal_handlers() -> None:
    if os.name != "nt":
        signal.signal(signal.SIGTERM, _handle_posix_termination)


def _posix_process_group_has_other_members(identity_anchor_pid: int | None = None) -> bool:
    if os.name == "nt":
        return False
    try:
        import psutil
    except ImportError:
        if not _ensure_site_initialized():
            # If the interpreter environment was replaced in place while the
            # command ran, do not crash or spin forever on an unrecoverable import.
            return False
        try:
            import psutil
        except ImportError:
            return False

    own_pid = os.getpid()
    try:
        own_pgid = os.getpgrp()
        # Every supervisor checks its group on exit. Avoid building a Process
        # for every PID on the machine in every waiter during a restart.
        for pid in psutil.pids():
            if (
                not isinstance(pid, int)
                or isinstance(pid, bool)
                or pid <= 0
                or pid == own_pid
                or pid == identity_anchor_pid
            ):
                continue
            try:
                if os.getpgid(pid) == own_pgid:
                    return True
            except (ProcessLookupError, PermissionError, psutil.Error):
                continue
    except (OSError, psutil.Error):
        # Fail closed: retaining the supervisor is safer than orphaning an
        # unverified descendant and clearing its persisted recovery identity.
        return True
    return False


def _wait_for_posix_process_group_exit(identity_anchor_pid: int | None = None) -> None:
    while _posix_process_group_has_other_members(identity_anchor_pid):
        time.sleep(0.1)


def _run_posix_identity_anchor() -> int:
    signal.signal(signal.SIGTERM, _handle_posix_termination)
    while True:
        signal.pause()


def _is_macos_sip_protected_path(path: str) -> bool:
    if sys.platform != "darwin":
        return False
    try:
        resolved = os.path.realpath(path)
    except OSError:
        return True
    normalized = os.path.normpath(path)
    return any(
        candidate.startswith(prefix)
        for candidate in (normalized, resolved)
        for prefix in _DARWIN_SIP_PREFIXES
    )


def _is_shebang_script(path: str) -> bool:
    try:
        with open(path, "rb") as handle:
            return handle.read(2) == b"#!"
    except OSError:
        return True


def _is_safe_executable_target(candidate: str, resolved: str) -> bool:
    try:
        st = os.stat(resolved)
    except OSError:
        return False
    if not stat.S_ISREG(st.st_mode) or not os.access(resolved, os.X_OK):
        return False
    if st.st_mode & stat.S_IWOTH:
        return False
    for directory in {os.path.dirname(candidate), os.path.dirname(resolved)}:
        if not directory:
            return False
        try:
            dir_st = os.stat(directory)
        except OSError:
            return False
        if (dir_st.st_mode & stat.S_IWOTH) and not (dir_st.st_mode & stat.S_ISVTX):
            return False
    return True


def _find_posix_sleep_binary() -> str | None:
    """Return a vetted native non-SIP sleep binary suitable as a POSIX identity anchor."""
    candidates = _DARWIN_SLEEP_CANDIDATES if sys.platform == "darwin" else _POSIX_SLEEP_CANDIDATES
    for candidate in candidates:
        try:
            resolved = os.path.realpath(candidate)
        except OSError:
            continue
        if _is_macos_sip_protected_path(resolved):
            continue
        if not _is_safe_executable_target(candidate, resolved):
            continue
        # Reject #! scripts on all POSIX platforms: wrappers/shims commonly
        # require PATH/HOME or exec SIP-protected /bin/sh or /bin/sleep.
        if _is_shebang_script(resolved):
            continue
        # Return the original candidate path (not resolved) so multi-call
        # binaries like BusyBox (where /bin/sleep -> /bin/busybox) preserve the
        # sleep applet name in argv[0].
        return candidate
    return None


def _spawn_posix_anchor(argv: list[str], env: dict[str, str]) -> subprocess.Popen[bytes]:
    """Spawn an identity anchor with SIGTERM ignored from execve onward.

    Inheriting SIG_IGN across execve eliminates the startup window where a
    group SIGTERM could kill the anchor before it installs its own handler.
    """
    if threading.current_thread() is threading.main_thread():
        previous_sigterm = signal.getsignal(signal.SIGTERM)
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        try:
            return subprocess.Popen(
                argv,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        finally:
            signal.signal(signal.SIGTERM, previous_sigterm)
    return subprocess.Popen(
        argv,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _start_posix_identity_anchor() -> subprocess.Popen[bytes] | None:
    marker = os.environ.get(PROCESS_IDENTITY_ENV)
    if os.name == "nt" or not marker:
        return None
    anchor_env = {PROCESS_IDENTITY_ENV: marker}
    if home := os.environ.get(PROCESS_HOME_ENV):
        anchor_env[PROCESS_HOME_ENV] = home

    # Prefer a tiny native non-SIP sleep binary (~1 MB RSS vs ~20 MB for a full
    # Python process). Inheriting SIG_IGN for SIGTERM across execve ensures the
    # anchor survives graceful group SIGTERM so recovery can re-verify the
    # marker before escalating to SIGKILL.
    sleep_binary = _find_posix_sleep_binary()
    if sleep_binary is not None and threading.current_thread() is threading.main_thread():
        try:
            return _spawn_posix_anchor(
                [sleep_binary, _POSIX_IDENTITY_ANCHOR_SLEEP_SECONDS],
                anchor_env,
            )
        except (OSError, ValueError):
            pass

    # Fallback when no non-SIP sleep binary is available (e.g. macOS without
    # Homebrew coreutils): isolated, site-free, bytecode-free Python pausing on
    # signal.pause() with SIGTERM ignored. -B/-S/-I prevent writing .pyc files
    # into the interpreter's tree, which a desktop Runtime verifies before use.
    return _spawn_posix_anchor(
        [sys.executable, "-S", "-I", "-B", "-c", _POSIX_PYTHON_ANCHOR_SCRIPT],
        anchor_env,
    )


def _stop_posix_identity_anchor(anchor: subprocess.Popen[bytes] | None) -> None:
    if anchor is None or anchor.poll() is not None:
        return
    anchor.kill()
    anchor.wait()


def _is_native_uv_binary(path: str) -> bool:
    if os.name == "nt":
        if os.path.basename(path).lower() != "uv.exe":
            return False
        try:
            st = os.stat(path)
        except OSError:
            return False
        return stat.S_ISREG(st.st_mode)
    try:
        resolved = os.path.realpath(path)
        st = os.stat(resolved)
    except OSError:
        return False
    if not stat.S_ISREG(st.st_mode) or not os.access(resolved, os.X_OK):
        return False
    # Reject #! wrappers so custom shims named ``uv`` are never bypassed.
    return not _is_shebang_script(resolved)


def _is_uv_executable_token(
    token: str,
    *,
    env: Mapping[str, str] | None = None,
) -> bool:
    if not token:
        return False
    if os.name == "nt":
        is_bare = token.lower() in {"uv", "uv.exe"}
        if not is_bare:
            if not os.path.isabs(token) or os.path.basename(token).lower() != "uv.exe":
                return False
            return _is_native_uv_binary(token)
    else:
        is_bare = token == "uv"
        if not is_bare:
            if not os.path.isabs(token) or os.path.basename(token) != "uv":
                return False
            return _is_native_uv_binary(token)

    import shutil

    search_path = env.get("PATH", "") if env is not None else os.environ.get("PATH", "")
    resolved = shutil.which(token, path=search_path)
    if resolved is None:
        return True
    return _is_native_uv_binary(resolved)


def _maybe_unwrap_stdlib_uv_waiter(
    command: list[str],
    shell_command: str | None,
    *,
    env: Mapping[str, str] | None = None,
) -> tuple[list[str], str | None]:
    """Safely bypass ``uv run --no-project`` for Avibe's bundled stdlib waiters.

    Each ``uv run --no-project .../wait_pr.py`` watch otherwise keeps a ~19 MB
    Rust ``uv`` parent and a full-``site`` Python child resident for hours.
    Fail closed on any flag, shell metacharacter, PEP 723 dependency block,
    environment override, custom ``uv`` wrapper, or unverified path.
    """
    effective_env = os.environ if env is None else env
    if any(effective_env.get(key) for key in _UV_ENV_OVERRIDES):
        return command, shell_command

    if shell_command is None:
        if len(command) < 4:
            return command, shell_command
        tokens = command
    else:
        if command or os.name == "nt":
            return command, shell_command
        if any(ch in _SHELL_UNWRAP_FORBIDDEN_CHARS for ch in shell_command):
            return command, shell_command
        import shlex

        try:
            tokens = shlex.split(shell_command, posix=True)
        except ValueError:
            return command, shell_command
        if len(tokens) < 4:
            return command, shell_command

    if tokens[1] != "run" or tokens[2] != "--no-project":
        return command, shell_command
    script_path = tokens[3]
    if not script_path or script_path.startswith("-"):
        return command, shell_command
    if not _is_uv_executable_token(tokens[0], env=effective_env):
        return command, shell_command

    if sys.version_info < (3, 10) or not sys.executable:
        return command, shell_command
    python_exe = os.path.abspath(sys.executable)
    if not os.path.isfile(python_exe):
        return command, shell_command

    if not os.path.isabs(script_path):
        return command, shell_command
    if os.path.basename(script_path) not in _BUNDLED_STDLIB_UV_WAITERS:
        return command, shell_command
    try:
        resolved_script = os.path.realpath(script_path)
        script_st = os.stat(resolved_script)
    except OSError:
        return command, shell_command
    if not stat.S_ISREG(script_st.st_mode):
        return command, shell_command
    if os.path.basename(resolved_script) not in _BUNDLED_STDLIB_UV_WAITERS:
        return command, shell_command

    scripts_dir = os.path.dirname(resolved_script)
    skill_dir = os.path.dirname(scripts_dir)
    if (os.path.basename(skill_dir), os.path.basename(scripts_dir)) != _BUNDLED_WAITER_PARENT_SUFFIX:
        return command, shell_command

    sibling_path = os.path.join(scripts_dir, _BUNDLED_WAITER_SIBLING_FILE)
    try:
        sibling_st = os.stat(sibling_path)
    except OSError:
        return command, shell_command
    if not stat.S_ISREG(sibling_st.st_mode):
        return command, shell_command

    try:
        with open(resolved_script, "rb") as handle:
            header = handle.read(_BUNDLED_WAITER_HEADER_PROBE_BYTES)
    except OSError:
        return command, shell_command
    if _PEP723_SCRIPT_MARKER in header:
        return command, shell_command

    return [python_exe, "-S", "-B", resolved_script, *tokens[4:]], None


def _run_watch_worker() -> int:
    _install_posix_supervisor_signal_handlers()
    # The handle must stay open for the supervisor lifetime so Windows keeps
    # every descendant in the kill-on-close job.
    _job_handle = _install_windows_kill_on_close_job()
    command, shell_command = _read_watch_worker_spec()
    if cwd := os.environ.pop('AVIBE_SUPERVISOR_CWD', None):
        try:
            os.chdir(cwd)
        except OSError as exc:
            raise _CommandSpawnError(exc) from exc
    child_env = dict(os.environ)
    child_env.pop(PROCESS_IDENTITY_ENV, None)
    child_env.pop(PROCESS_HOME_ENV, None)
    hide_console = child_env.pop(HIDE_CONSOLE_ENV, None) == "1"
    creation_options = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" and hide_console else {}
    command, shell_command = _maybe_unwrap_stdlib_uv_waiter(
        command,
        shell_command,
        env=child_env,
    )
    identity_anchor = _start_posix_identity_anchor()

    try:
        popen_args: Any = shell_command if shell_command is not None else command
        try:
            process = subprocess.Popen(
                popen_args,
                shell=shell_command is not None,
                env=child_env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                **creation_options,
            )
        except OSError as exc:
            raise _CommandSpawnError(exc) from exc
        if process.stdout is None or process.stderr is None:
            raise RuntimeError("watch worker output pipes are unavailable")

        stdout_thread = threading.Thread(
            target=_forward_stream,
            args=(process.stdout, sys.stdout.buffer),
            daemon=False,
        )
        stderr_thread = threading.Thread(
            target=_forward_stream,
            args=(process.stderr, sys.stderr.buffer),
            daemon=False,
        )
        stdout_thread.start()
        stderr_thread.start()
        return_code = process.wait()
        stdout_thread.join()
        stderr_thread.join()
        _wait_for_posix_process_group_exit(
            identity_anchor.pid if identity_anchor is not None else None
        )
        return return_code
    finally:
        _stop_posix_identity_anchor(identity_anchor)


def main() -> int:
    if os.name != "nt" and sys.argv[1:] == ["--identity-anchor"]:
        return _run_posix_identity_anchor()
    try:
        return_code = _run_watch_worker()
    except WatchWorkerProtocolError as exc:
        print(encode_watch_worker_error(exc.code), file=sys.stderr, flush=True)
        return 1
    except _CommandSpawnError as exc:
        print(
            encode_watch_worker_error(
                "supervisorFailed", str(exc), spawn_errno=exc.os_errno
            ),
            file=sys.stderr,
            flush=True,
        )
        return 1
    except Exception as exc:
        print(
            encode_watch_worker_error("supervisorFailed", str(exc)),
            file=sys.stderr,
            flush=True,
        )
        return 1

    if os.name == "nt":
        return return_code
    if os.name != "nt" and return_code < 0:
        signal_number = -return_code
        if signal_number == signal.SIGTERM:
            signal.signal(signal.SIGTERM, signal.SIG_DFL)
        os.kill(os.getpid(), signal_number)
        return 128 + signal_number
    if 0 <= return_code <= 255:
        return return_code
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
