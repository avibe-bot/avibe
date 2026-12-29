"""Private, bounded listener diagnostics. Never persist arbitrary child output or request data."""
from __future__ import annotations

import datetime
import json
import os
from pathlib import Path
import stat

SOURCES = {"settings", "experiment_off", "uninstall", "cli", "service", "signal", "runtime"}
DIAGNOSTICS = {"address_in_use", "permission_denied", "codec_unavailable", "listener_already_running",
               "state_unavailable", "state_io", "os_error", "startup_error"}
STDERR_LIMIT = 2048
FILE_LIMIT = 128 * 1024


def source(value: object) -> str:
    return value if isinstance(value, str) and value in SOURCES else "service"


def event(root: Path, action: str, origin: str, *, pid: int | None = None,
          nonblocking: bool = False, **fields) -> None:
    import fcntl  # Only a running POSIX listener uses this; importing the plugin must stay portable.

    # All call sites provide fixed labels and integers; no argv, URLs, exception strings or bodies.
    row = {"time": datetime.datetime.now(datetime.timezone.utc).isoformat(), "action": action,
           "source": source(origin), "pid": os.getpid() if pid is None else pid, **fields}
    try:
        fd = os.open(root / "plugin.log", os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1 or info.st_mode & 0o077:
                return
            # Managed lifecycle ownership must never wait for diagnostics.
            fcntl.flock(fd, fcntl.LOCK_EX | (fcntl.LOCK_NB if nonblocking else 0))
            data = (json.dumps(row, separators=(",", ":")) + "\n").encode()
            if os.fstat(fd).st_size + len(data) > FILE_LIMIT:
                os.ftruncate(fd, 0)
            os.write(fd, data)
        finally:
            os.close(fd)
    except OSError:
        pass  # A diagnostic failure never starts, stops or keeps a listener alive.


def reap(root: Path, child, origin: str) -> None:
    # Drain continuously to avoid blocking the child; keep at most STDERR_LIMIT bytes. Only a
    # whole, known diagnostic line is retained. Exception messages can contain addresses or keys.
    tail = bytearray()
    truncated = False
    with child.stderr as stream:
        while chunk := stream.read(4096):
            tail.extend(chunk)
            if len(tail) > STDERR_LIMIT:
                truncated = True
                del tail[:-STDERR_LIMIT]
    code = child.wait()
    lines = bytes(tail).splitlines()
    if truncated and lines:
        lines = lines[1:]  # Its beginning may have been dropped.
    allowed_lines = {name.encode(): name for name in DIAGNOSTICS}
    safe = sorted({allowed_lines[line] for line in lines if line in allowed_lines})
    event(root, "exit", origin, pid=child.pid, exit_code=code,
          reason="signal" if code < 0 else "error" if code else "clean",
          stderr=safe, stderr_redacted=truncated or any(line not in allowed_lines for line in lines),
          stderr_truncated=truncated)
