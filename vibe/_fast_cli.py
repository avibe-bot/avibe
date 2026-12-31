"""Thin stdlib-only CLI entrypoint that dispatches hot read-only commands to the warm local daemon.

Importing this module MUST stay stdlib-only (no ``vibe.cli``, ``sqlalchemy``, ``alembic``,
``httpx``, ``fastapi``, or ``pydantic``) so cold invocations complete in tens of milliseconds
when the local Avibe service is running. Any unsupported command, non-POSIX platform,
missing/unsafe socket, home mismatch, or daemon unavailability transparently falls back to
``vibe.cli:main``.
"""

from __future__ import annotations

import json
import os
import socket
import stat
import sys

FAST_CLI_VERSION = 1
_NO_FAST_PATH_ENV = "AVIBE_CLI_NO_FAST_PATH"
_TRUTHY_VALUES = frozenset({"1", "true", "yes", "on"})
_OWNER_ONLY_SOCKET_MODES = frozenset({0o600, 0o700})
_CONNECT_TIMEOUT_SECONDS = 1.0
_READ_TIMEOUT_SECONDS = 10.0
_MAX_RESPONSE_BYTES = 16 * 1024 * 1024
_DISPATCH_PATH = "/internal/cli/dispatch"

# Must stay byte-for-byte identical to ``core.caller_context.CALLER_CONTEXT_ENV_NAMES``.
_CALLER_CONTEXT_ENV_NAMES = frozenset(
    {
        "AVIBE_SESSION_ID",
        "AVIBE_RUN_ID",
        "AVIBE_CALLER_SOURCE",
        "AVIBE_CALLER_BACKEND",
        "AVIBE_NATIVE_SESSION_ID",
        "AVIBE_CALLER_PLATFORM",
        "AVIBE_CALLER_USER_ID",
        "AVIBE_CALLER_CHANNEL_ID",
        "AVIBE_CALLER_SESSION_KEY",
        "AVIBE_CALLER_MESSAGE_ID",
        "AVIBE_CALLER_WORKSPACE_ID",
        "AVIBE_CALLER_REMOTE",
        "AVIBE_CALLER_RESOURCE_CONTEXT",
    }
)

_TWO_TOKEN_COMMANDS = frozenset(
    {
        ("watch", "list"),
        ("task", "list"),
        ("runs", "list"),
        ("session", "list"),
    }
)


def _fast_path_disabled() -> bool:
    return os.environ.get(_NO_FAST_PATH_ENV, "").strip().lower() in _TRUTHY_VALUES


def _is_fast_path_argv(argv: list[str]) -> bool:
    if not argv:
        return False
    if argv in (["--help"], ["-h"]):
        return True
    first = argv[0]
    if first == "who":
        # ``vibe who`` text output formats local clock times with ``.astimezone()``;
        # fall back when a custom caller ``TZ`` is set so formatting stays exact.
        if os.environ.get("TZ", "").strip():
            return False
        expect_value = False
        for token in argv[1:]:
            if expect_value:
                expect_value = False
                continue
            if token in {"--bot", "--session-id", "--q"}:
                expect_value = True
                continue
            if token.startswith(("--bot=", "--session-id=", "--q=")):
                continue
            if token in {"--", "set", "add", "remove", "-h", "--help"} or token.startswith(("--label", "--unlabel")):
                return False
        return True
    return len(argv) >= 2 and (first, argv[1]) in _TWO_TOKEN_COMMANDS


def _resolve_avibe_home() -> str:
    custom = os.environ.get("AVIBE_HOME")
    if custom:
        return os.path.realpath(os.path.expanduser(custom))
    user_home = os.path.expanduser("~")
    avibe_dir = os.path.join(user_home, ".avibe")
    legacy_dir = os.path.join(user_home, ".vibe_remote")
    if os.path.exists(avibe_dir) or os.path.islink(avibe_dir):
        return os.path.realpath(avibe_dir)
    if os.path.exists(legacy_dir) or os.path.islink(legacy_dir):
        return os.path.realpath(legacy_dir)
    return os.path.realpath(avibe_dir)


def _resolve_socket_path(avibe_home: str) -> str:
    override = os.environ.get("VIBE_INTERNAL_DISPATCH_SOCKET")
    if override:
        return os.path.expanduser(override)
    return os.path.join(avibe_home, "state", "dispatch.sock")


def _verified_socket_path(socket_path: str) -> str | None:
    """Verify the local control IPC socket mirrors ``vibe.internal_client._verified_socket_path``."""
    try:
        info = os.lstat(socket_path)
    except OSError:
        return None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISSOCK(info.st_mode):
        return None
    if hasattr(os, "getuid") and info.st_uid != os.getuid():
        return None
    if stat.S_IMODE(info.st_mode) not in _OWNER_ONLY_SOCKET_MODES:
        return None
    return socket_path


def _stdout_is_tty() -> bool:
    try:
        return bool(sys.stdout.isatty())
    except (AttributeError, OSError, ValueError):
        return False


def _terminal_columns() -> int:
    raw = os.environ.get("COLUMNS")
    if raw:
        try:
            cols = int(raw)
            if cols > 0:
                return cols
        except ValueError:
            pass
    try:
        cols = os.get_terminal_size(sys.stdout.fileno()).columns
        if cols > 0:
            return cols
    except (AttributeError, OSError, ValueError):
        pass
    return 80


def _decode_chunked(data: bytes) -> bytes | None:
    chunks = bytearray()
    pos = 0
    total = len(data)
    while True:
        line_end = data.find(b"\r\n", pos)
        if line_end == -1:
            return None
        size_token = data[pos:line_end].split(b";", 1)[0].strip()
        try:
            chunk_size = int(size_token, 16)
        except ValueError:
            return None
        if chunk_size < 0:
            return None
        pos = line_end + 2
        if chunk_size == 0:
            return bytes(chunks)
        if pos + chunk_size + 2 > total or data[pos + chunk_size : pos + chunk_size + 2] != b"\r\n":
            return None
        if len(chunks) + chunk_size > _MAX_RESPONSE_BYTES:
            return None
        chunks.extend(data[pos : pos + chunk_size])
        pos += chunk_size + 2


def _post_unix_json(socket_path: str, path: str, payload: dict[str, object]) -> tuple[int, bytes] | None:
    try:
        body_bytes = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    except UnicodeEncodeError:
        body_bytes = json.dumps(payload, separators=(",", ":")).encode("utf-8")

    from core import unix_control

    try:
        pair = unix_control.credentials(socket_path)
    except (OSError, ValueError):
        return None
    auth = f"Authorization: Bearer {pair[1]}\r\n" if pair else ""
    request_head = (
        f"POST {path} HTTP/1.1\r\n"
        f"Host: localhost\r\n"
        f"{auth}"
        f"Content-Type: application/json\r\n"
        f"Content-Length: {len(body_bytes)}\r\n"
        f"Connection: close\r\n"
        f"\r\n"
    ).encode("ascii")

    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.settimeout(_CONNECT_TIMEOUT_SECONDS)
        sock.connect(socket_path)
        sock.settimeout(_READ_TIMEOUT_SECONDS)
        sock.sendall(request_head)
        sock.sendall(body_bytes)

        raw = bytearray()
        max_total = _MAX_RESPONSE_BYTES + 65536
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            raw.extend(chunk)
            if len(raw) > max_total:
                return None
    except OSError:
        return None
    finally:
        try:
            sock.close()
        except OSError:
            pass

    header_end = raw.find(b"\r\n\r\n")
    if header_end == -1:
        return None
    header_bytes = bytes(raw[:header_end])
    body = bytes(raw[header_end + 4 :])

    lines = header_bytes.split(b"\r\n")
    if not lines:
        return None
    status_parts = lines[0].split(b" ", 2)
    if len(status_parts) < 2 or not status_parts[0].startswith(b"HTTP/1."):
        return None
    try:
        status_code = int(status_parts[1])
    except ValueError:
        return None

    headers: dict[str, str] = {}
    for line in lines[1:]:
        sep = line.find(b":")
        if sep == -1:
            continue
        name = line[:sep].strip().decode("latin-1").lower()
        value = line[sep + 1 :].strip().decode("latin-1")
        headers[name] = value

    if pair and headers.get(unix_control.INSTANCE_HEADER.lower()) != pair[0]:
        return None
    if "chunked" in headers.get("transfer-encoding", "").lower():
        decoded = _decode_chunked(body)
        if decoded is None:
            return None
        body = decoded
    elif "content-length" in headers:
        try:
            expected_len = int(headers["content-length"])
        except ValueError:
            return None
        if expected_len < 0 or expected_len > _MAX_RESPONSE_BYTES or len(body) != expected_len:
            return None

    return status_code, body


def _try_fast_dispatch(argv: list[str]) -> int | None:
    if os.name != "posix" or not hasattr(socket, "AF_UNIX"):
        return None
    if _fast_path_disabled():
        return None
    if not _is_fast_path_argv(argv):
        return None
    if ("--help" in argv or "-h" in argv) and _stdout_is_tty():
        return None

    avibe_home = _resolve_avibe_home()
    socket_path = _verified_socket_path(_resolve_socket_path(avibe_home))
    if socket_path is None:
        return None

    caller_env = {key: os.environ[key] for key in _CALLER_CONTEXT_ENV_NAMES if key in os.environ}
    payload: dict[str, object] = {
        "version": FAST_CLI_VERSION,
        "argv": argv,
        "caller_env": caller_env,
        "avibe_home": avibe_home,
        "stdout_encoding": getattr(sys.stdout, "encoding", None) or "utf-8",
        "stderr_encoding": getattr(sys.stderr, "encoding", None) or "utf-8",
        "terminal_columns": _terminal_columns(),
    }

    response = _post_unix_json(socket_path, _DISPATCH_PATH, payload)
    if response is None:
        return None
    status_code, body = response
    if status_code != 200:
        return None

    try:
        data = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return None
    if (
        not isinstance(data, dict)
        or type(data.get("version")) is not int
        or data["version"] != FAST_CLI_VERSION
        or type(data.get("exit_code")) is not int
        or not isinstance(data.get("stdout"), str)
        or not isinstance(data.get("stderr"), str)
    ):
        return None

    if argv[:1] == ["who"] and data["exit_code"] == 2:
        # An older running service may not know newer `vibe who` forms (ADDRESS, --q);
        # fall back to the local CLI parser instead of failing with exit code 2.
        return None

    stdout_text = data["stdout"]
    stderr_text = data["stderr"]
    if stdout_text:
        try:
            sys.stdout.write(stdout_text)
            sys.stdout.flush()
        except BrokenPipeError:
            pass
    if stderr_text:
        try:
            sys.stderr.write(stderr_text)
            sys.stderr.flush()
        except BrokenPipeError:
            pass
    return data["exit_code"]


def _write_utf8() -> None:
    """In an Agent's shell on Windows. Python writes a pipe in the ANSI code page there: ``vibe send --react 👍`` had put the emoji
    and then failed at saying so, and the programs read what a command prints as UTF-8 (Codex, 2026-12-31)."""
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and not stream.isatty():
            stream.reconfigure(encoding="utf-8", errors=stream.errors)


def main():
    if os.name == "nt" and not _CALLER_CONTEXT_ENV_NAMES.isdisjoint(os.environ):
        _write_utf8()
    argv = sys.argv[1:]
    # Only a supervisor spawned without caller provenance is local here.
    # Even empty or malformed markers must go through full activation admission.
    if (argv[:1] == ["__restart-supervisor"] and not _fast_path_disabled()
            and _CALLER_CONTEXT_ENV_NAMES.isdisjoint(os.environ)):
        from vibe.restart_supervisor import main as restart_supervisor_main

        sys.exit(restart_supervisor_main(argv[1:]))

    exit_code = _try_fast_dispatch(argv)
    if exit_code is not None:
        sys.exit(exit_code)
    from vibe.cli import main as full_main

    return full_main()
