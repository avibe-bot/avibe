"""Private, bounded storage for host-rendered device prompts, never a playback authority."""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
import json
import os
import re
import stat
import time

from config import paths
from vibe.account_session_revoke import pairing_epoch

HEADER = "X-Avibe-Speech-Config"
VALIDATOR = re.compile(r"v1:[0-9a-f]{64}")
_KEY = re.compile(r"[0-9a-f]{64}")
MAX_ENTRIES = 32
MAX_BYTES = 8 * 1024 * 1024
MAX_RECORD = 2_000_000 + 67 + 32


@dataclass(frozen=True)
class Prompt:
    """Only the Session owner constructs this from a fixed i18n branch."""

    kind: str
    language: str
    name: str | None = None

    def __post_init__(self):
        if self.kind not in {"sessionHandoff", "sessionHandoffGeneric", "sessionNotHeard",
                             "sessionCompletedNotice", "sessionCompletedNoticeGeneric"}:
            raise ValueError("invalid_fixed_prompt")


def scope(config, runtime):
    if binding := getattr(runtime, "prompt_binding", None):
        return runtime.base_url, runtime.instance_id, *binding
    cloud = getattr(getattr(config, "remote_access", None), "vibe_cloud", None)
    pairing = pairing_epoch(config)
    return runtime.base_url, runtime.instance_id, getattr(cloud, "instance_secret_generation", None), pairing


def key_for(binding, prompt, text, voice, current_scope):
    fields = (current_scope, binding.binding_id, binding.generation, binding.bot_agent_id,
              prompt.kind, prompt.language, prompt.name, text, voice)
    return sha256(json.dumps(fields, ensure_ascii=False).encode()).hexdigest()


@contextmanager
def _directory():
    import fcntl

    # Open each component relative to its pinned parent, never following links.
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(paths.get_state_dir(), flags)
    try:
        for name in ("device-prompt-cache", "v1"):
            try:
                os.mkdir(name, 0o700, dir_fd=fd)
            except FileExistsError:
                pass
            child = os.open(name, flags, dir_fd=fd)
            os.close(fd)
            fd = child
            info = os.fstat(fd)
            if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
                raise PermissionError("unsafe prompt cache directory")
        until = time.monotonic() + .1
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= until:
                    raise
                time.sleep(.002)
        yield fd
    finally:
        os.close(fd)


def _read(key):
    with _directory() as directory:
        try:
            fd = os.open(key, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        except FileNotFoundError:
            return None
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid()
                    or stat.S_IMODE(info.st_mode) != 0o600):
                return None
            record = stream.read(MAX_RECORD + 1)
        digest, data = record[:32], record[32:]
        if len(record) <= MAX_RECORD and digest == sha256(key.encode() + data).digest():
            validator = data[:67].decode("ascii")
            if VALIDATOR.fullmatch(validator):
                return validator, data[67:]
        return None


def _write(key, validator, wav):
    data = validator.encode("ascii") + wav
    record = sha256(key.encode() + data).digest() + data
    if len(record) > min(MAX_RECORD, MAX_BYTES):
        return
    with _directory() as directory:
        entries = []
        for name in os.listdir(directory):
            info = os.stat(name, dir_fd=directory, follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
                raise PermissionError("unsafe prompt cache entry")
            # Finder owns this metadata, not the cache. Never read, evict or rewrite it.
            if name == ".DS_Store":
                continue
            if stat.S_IMODE(info.st_mode) != 0o600:
                raise PermissionError("unsafe prompt cache entry")
            if name == ".pending":
                os.unlink(name, dir_fd=directory)
            elif _KEY.fullmatch(name):
                entries.append((info.st_mtime_ns, name, info.st_size))
            else:
                raise PermissionError("foreign prompt cache entry")
        # Count the temporary file too. Replacing a record never exposes partial bytes.
        size = sum(item[2] for item in entries)
        entries.sort(reverse=True)
        while len(entries) >= MAX_ENTRIES or size + len(record) > MAX_BYTES:
            _, oldest, length = entries.pop()
            os.unlink(oldest, dir_fd=directory)
            size -= length
        fd = os.open(".pending", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(record)
            os.replace(".pending", key, src_dir_fd=directory, dst_dir_fd=directory)
        except OSError:
            os.unlink(".pending", dir_fd=directory)
            raise


async def _access(operation, key, *args):
    """Disk is optional. Never borrow the provider's budget waiting for a busy cache."""
    if not _KEY.fullmatch(key):
        return None
    try:
        return await asyncio.wait_for(asyncio.to_thread(operation, key, *args), timeout=.15)
    except (OSError, ValueError, asyncio.TimeoutError):
        return None


async def load(key):
    return await _access(_read, key)


async def save(key, validator, wav):
    await _access(_write, key, validator, wav)
