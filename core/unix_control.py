"""Unix control endpoint discovery shared with the stdlib-only CLI."""

from __future__ import annotations

import json
import os
import re
import stat

INSTANCE_HEADER = "X-Avibe-Control-Instance"
INSTANCE_ID = re.compile(r"[0-9a-f]{32}")
BEARER_TOKEN = re.compile(r"[A-Za-z0-9_-]{43,128}")
MAX_BYTES = 4096


def generation(info: os.stat_result) -> tuple[int, int, int]:
    return info.st_dev, info.st_ino, info.st_ctime_ns


def open_directory(path: str, *, repair: bool = False) -> int:
    fd = os.open(path + ".ipc", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            raise PermissionError("invalid control IPC directory")
        # setgid inherited from a shared parent grants no access by itself.
        if repair and stat.S_IMODE(info.st_mode) != 0o700:
            try:
                os.fchmod(fd, 0o700)
            except OSError:
                if info.st_mode & 0o077:
                    raise
            info = os.fstat(fd)
        if info.st_mode & 0o077:
            raise PermissionError("invalid control IPC directory")
        return fd
    except BaseException:
        os.close(fd)
        raise


def read_descriptor(path: str) -> dict | None:
    try:
        directory = open_directory(path)
        try:
            fd = os.open("endpoint.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        finally:
            os.close(directory)
    except FileNotFoundError:
        return None  # Controller of an earlier version.
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o600
            or not 0 < info.st_size <= MAX_BYTES
        ):
            raise PermissionError("invalid control IPC file")
        raw = os.read(fd, MAX_BYTES + 1)
    finally:
        os.close(fd)
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        raise ValueError("invalid control IPC descriptor") from None
    if (
        len(raw) != info.st_size
        or not isinstance(data, dict)
        or data.keys() != {"schema_version", "transport", "socket", "instance_id", "bearer_token"}
        or type(data["schema_version"]) is not int
        or data["schema_version"] != 1
        or data["transport"] != "unix"
        or not isinstance(data["socket"], list)
        or len(data["socket"]) != 3
        or not all(type(value) is int for value in data["socket"])
        or not isinstance(data["instance_id"], str)
        or not INSTANCE_ID.fullmatch(data["instance_id"])
        or not isinstance(data["bearer_token"], str)
        or not BEARER_TOKEN.fullmatch(data["bearer_token"])
    ):
        raise ValueError("invalid control IPC descriptor")
    return data


def credentials(path: str) -> tuple[str, str] | None:
    """Read a whole generation before connecting. Never retry the operation."""
    for _ in range(2):
        try:
            data = read_descriptor(path)
        except (OSError, ValueError):
            # A listener can start without publishing. Never send credentials
            # from an unusable descriptor; let that listener decide.
            return None
        if data is None:
            return None
        info = os.lstat(path)
        if (
            not stat.S_ISSOCK(info.st_mode)
            or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) not in (0o600, 0o700)
        ):
            raise PermissionError("invalid control IPC socket")
        if data["socket"] == list(generation(info)):
            return data["instance_id"], data["bearer_token"]
    # A previous generation may have exited without cleanup before a rollback.
    # Never send its bearer to the replacement socket.
    return None
