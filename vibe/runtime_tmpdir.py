"""Opt-in process scratch on a separate, mounted filesystem."""

from __future__ import annotations

import logging
import os
import stat
import sys
import tempfile
from collections.abc import MutableMapping
from pathlib import Path
from uuid import uuid4

# Distinguish a restarted service's old override from a caller's own TMPDIR.
_MANAGED_TMPDIR = "AVIBE_MANAGED_TMPDIR"


def _check_volume(path: Path, device: int) -> None:
    if device == os.stat("/").st_dev:
        raise ValueError("the scratch volume is not mounted (path is on the startup filesystem)")
    if sys.platform == "darwin":
        # On modern macOS / is the sealed system snapshot, not the writable
        # startup volume where an absent external mount would leave a stub.
        if device == os.stat("/System/Volumes/Data").st_dev:
            raise ValueError("the scratch volume is not mounted (path is on the startup data volume)")

        import psutil

        # psutil exposes Darwin's MNT_IGNORE_OWNERSHIP mount flag. An apparent
        # matching uid and 0700 are not enough on a noowners volume.
        mount = max(
            (part for part in psutil.disk_partitions(all=True) if path.is_relative_to(part.mountpoint)),
            key=lambda part: len(part.mountpoint),
        )
        if os.stat(mount.mountpoint).st_dev != device:
            raise ValueError("the scratch volume changed during validation")
        if "ignore-ownership" in mount.opts.split(","):
            raise ValueError("the scratch volume ignores file ownership")


def _check_macos_acl(fd: int) -> None:
    # Extended Darwin ACLs can grant access despite 0700. Refuse any ACL on
    # this dedicated scratch directory, rather than changing a user's ACL.
    import ctypes
    from errno import ENOENT

    libc = ctypes.CDLL(None, use_errno=True)
    libc.acl_get_fd_np.argtypes = (ctypes.c_int, ctypes.c_int)
    libc.acl_get_fd_np.restype = ctypes.c_void_p
    libc.acl_free.argtypes = (ctypes.c_void_p,)
    acl = libc.acl_get_fd_np(fd, 0x100)  # ACL_TYPE_EXTENDED
    if acl:
        libc.acl_free(acl)
        raise ValueError("the directory has an extended ACL")
    error = ctypes.get_errno()
    if error != ENOENT:  # No extended ACL.
        raise OSError(error, os.strerror(error))


def _private_tmpdir(configured: object) -> Path:
    if not isinstance(configured, str) or not configured:
        raise ValueError("expected an absolute path")
    path = Path(configured)
    if not path.is_absolute() or not path.name or ".." in path.parts:
        raise ValueError("expected an absolute path without '..'")
    if os.name != "posix":
        raise ValueError("private scratch volumes require POSIX directory permissions")

    try:
        parent = path.parent.resolve(strict=True)
    except FileNotFoundError as exc:
        raise ValueError("the scratch volume or parent directory is missing") from exc
    path = parent / path.name
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent_fd = os.open(parent, flags)
    try:
        try:
            entry = os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            # Never mkdir -p through an unavailable mount; the operator supplies
            # an existing parent and Avibe may create only its scratch leaf.
            _check_volume(parent, os.fstat(parent_fd).st_dev)
            try:
                os.mkdir(path.name, mode=0o700, dir_fd=parent_fd)
            except FileExistsError:
                pass  # A concurrent startup won; treat it as pre-existing.
            entry = os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False)
        if not stat.S_ISDIR(entry.st_mode):
            raise ValueError("not a real directory (symlinks are not accepted)")
        fd = os.open(path.name, flags, dir_fd=parent_fd)
        try:
            opened = os.fstat(fd)
            if not os.path.samestat(entry, opened):
                raise ValueError("the directory changed during validation")
            _check_volume(path, opened.st_dev)
            if opened.st_uid != os.geteuid():
                raise ValueError("not owned by the service user")
            if stat.S_IMODE(opened.st_mode) != 0o700:
                raise ValueError("directory mode is not 0700")
            if sys.platform == "darwin":
                _check_macos_acl(fd)
            probe = f".avibe-tmpdir-{uuid4().hex}"
            try:
                os.close(os.open(probe, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=fd))
                os.unlink(probe, dir_fd=fd)
            except OSError as exc:
                raise ValueError(f"directory is not writable: {exc.strerror}") from exc
            if not os.path.samestat(path.lstat(), opened):
                raise ValueError("the directory changed during validation")
        finally:
            os.close(fd)
    finally:
        os.close(parent_fd)
    return path


def apply_runtime_tmpdir(
    configured: object, env: MutableMapping[str, str], logger: logging.Logger | None = None,
) -> bool:
    """Apply at process startup; False means an opted-in directory was refused."""
    old_override = env.pop(_MANAGED_TMPDIR, None)
    if old_override is not None and env.get("TMPDIR") == old_override:
        env.pop("TMPDIR", None)
    if configured == "":
        return True

    # An opted-in start never falls back to a caller's (possibly stale) TMPDIR.
    env.pop("TMPDIR", None)
    try:
        path = str(_private_tmpdir(configured))
    except (OSError, RuntimeError, ValueError) as exc:
        if logger is not None:
            logger.warning("Ignoring runtime.tmpdir %r; TMPDIR unset: %s", configured, exc)
        return False
    env["TMPDIR"] = env[_MANAGED_TMPDIR] = path
    if logger is not None:
        logger.info("Using runtime.tmpdir %r for TMPDIR", path)
    return True


def configure_process_tmpdir(configured: object, logger: logging.Logger) -> None:
    """Set the process environment before any service children start."""
    previous = os.environ.get("TMPDIR")
    valid = apply_runtime_tmpdir(configured, os.environ, logger)
    if not valid and sys.platform == "darwin":
        # CPython otherwise searches /tmp when TMPDIR is unset. Keep its own
        # scratch on Darwin's per-user default without exporting a fallback.
        try:
            tempfile.tempdir = os.confstr(65537)  # _CS_DARWIN_USER_TEMP_DIR
        except OSError:
            tempfile.tempdir = None
    elif configured != "" or previous != os.environ.get("TMPDIR"):
        tempfile.tempdir = os.environ.get("TMPDIR")
