"""Opt-in process scratch on a separate, mounted filesystem."""

from __future__ import annotations

import logging
import os
import stat
import sys
import tempfile
from collections.abc import MutableMapping
from contextlib import ExitStack
from functools import lru_cache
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

        # st_uid is not authoritative anywhere on a noowners mount; check the
        # target volume and any mounted ancestors of its path.
        mounts = [part for part in psutil.disk_partitions(all=True) if path.is_relative_to(part.mountpoint)]
        mount = max(mounts, key=lambda part: len(part.mountpoint))
        if os.stat(mount.mountpoint).st_dev != device:
            raise ValueError("the scratch volume changed during validation")
        if any("ignore-ownership" in part.opts.split(",") for part in mounts):
            raise ValueError("the scratch volume or an ancestor mount ignores file ownership")


@lru_cache(maxsize=1)
def _darwin_acl_lib():
    import ctypes

    libc = ctypes.CDLL(None, use_errno=True)
    libc.acl_get_fd_np.argtypes = (ctypes.c_int, ctypes.c_int)
    libc.acl_get_fd_np.restype = ctypes.c_void_p
    libc.acl_get_entry.argtypes = (ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p))
    libc.acl_get_tag_type.argtypes = (ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint))
    libc.acl_free.argtypes = (ctypes.c_void_p,)
    return libc


def _check_macos_acl(fd: int, *, ancestor: bool) -> None:
    """Deny-only ancestor ACLs are safe; a leaf must have no extended ACL."""
    import ctypes
    from errno import EINVAL, ENOENT

    libc = _darwin_acl_lib()
    acl = libc.acl_get_fd_np(fd, 0x100)  # ACL_TYPE_EXTENDED
    if not acl:
        error = ctypes.get_errno()
        if error == ENOENT:  # No extended ACL.
            return
        raise OSError(error, os.strerror(error))
    try:
        if not ancestor:
            raise ValueError("the directory has an extended ACL")
        entry = ctypes.c_void_p()
        entry_id = 0  # ACL_FIRST_ENTRY
        while libc.acl_get_entry(acl, entry_id, ctypes.byref(entry)) == 0:
            tag = ctypes.c_uint()
            if libc.acl_get_tag_type(entry, ctypes.byref(tag)) != 0:
                error = ctypes.get_errno()
                raise OSError(error, os.strerror(error))
            if tag.value != 2:  # ACL_EXTENDED_DENY; refuse any grant conservatively.
                raise ValueError("ancestor has an extended ACL grant")
            entry_id = -1  # ACL_NEXT_ENTRY
        error = ctypes.get_errno()
        if error != EINVAL:  # Darwin's end-of-entries result.
            raise OSError(error, os.strerror(error))
    finally:
        libc.acl_free(acl)


def _check_ancestor(path: Path, fd: int, info: os.stat_result) -> None:
    if info.st_uid not in (0, os.geteuid()):
        raise ValueError(f"ancestor {str(path)!r} is not owned by root or the service user")
    if info.st_mode & 0o022 and not (info.st_uid == 0 and info.st_mode & stat.S_ISVTX):
        raise ValueError(f"ancestor {str(path)!r} is writable by group or others")
    if sys.platform == "darwin":
        _check_macos_acl(fd, ancestor=True)


def _open_dir(name: str, parent_fd: int | None = None) -> int:
    try:
        return os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
    except OSError as exc:
        from errno import ELOOP, ENOTDIR

        if exc.errno in (ELOOP, ENOTDIR):
            raise ValueError(f"{name!r} is not a real directory (symlinks are not accepted)") from exc
        raise


def _private_directory(path: Path, *, external: bool) -> Path:
    # Walk from / through held descriptors. /Volumes is a real directory, not
    # a symlink exception. No configured component is resolved through an alias.
    with ExitStack() as held:
        fd = _open_dir("/")
        held.callback(os.close, fd)
        component = Path("/")
        chain = [(component, os.fstat(fd))]
        for name in path.parts[1:-1]:
            _check_ancestor(component, fd, chain[-1][1])
            component /= name
            try:
                fd = _open_dir(name, fd)
            except FileNotFoundError as exc:
                raise ValueError("the scratch volume or parent directory is missing") from exc
            held.callback(os.close, fd)
            chain.append((component, os.fstat(fd)))
        _check_ancestor(component, fd, chain[-1][1])

        try:
            leaf = _open_dir(path.name, fd)
        except FileNotFoundError:
            # Create only the leaf, never through an unavailable mount.
            if external:
                _check_volume(component, chain[-1][1].st_dev)
            try:
                os.mkdir(path.name, mode=0o700, dir_fd=fd)
            except FileExistsError:
                pass  # A concurrent startup won; treat it as pre-existing.
            leaf = _open_dir(path.name, fd)
        held.callback(os.close, leaf)
        info = os.fstat(leaf)
        if external:
            _check_volume(path, info.st_dev)
        if info.st_uid != os.geteuid():
            raise ValueError("not owned by the service user")
        if stat.S_IMODE(info.st_mode) != 0o700:
            raise ValueError("directory mode is not 0700")
        if sys.platform == "darwin":
            _check_macos_acl(leaf, ancestor=False)
        probe = f".avibe-tmpdir-{uuid4().hex}"
        try:
            os.close(os.open(probe, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=leaf))
            os.unlink(probe, dir_fd=leaf)
        except OSError as exc:
            raise ValueError(f"directory is not writable: {exc.strerror}") from exc
        # The path exported to children must still name the tree we checked.
        if any(not os.path.samestat(p.lstat(), s) for p, s in [*chain, (path, info)]):
            raise ValueError("the directory or an ancestor changed during validation")
    return path


def _private_tmpdir(configured: object) -> Path:
    if os.name != "posix":
        raise ValueError("private scratch volumes require POSIX directory permissions")
    if not isinstance(configured, str):
        raise ValueError("expected an absolute path")
    path = Path(configured)
    if path.anchor != "/" or not path.name or ".." in path.parts:
        raise ValueError("expected an absolute path without '..'")
    return _private_directory(path, external=True)


def _fallback_tmpdir() -> str | None:
    if sys.platform == "darwin":
        # Python's confstr_names omits this Darwin extension; use the SDK's
        # _CS_DARWIN_USER_TEMP_DIR constant. Children need it in the environment.
        try:
            path = os.confstr(65537)
            if path and Path(path).is_absolute() and not os.path.samefile(path, "/tmp"):
                return path
        except OSError:
            pass  # The instance-private fallback below is still available.
    if os.name != "posix":
        return None  # The opted-in feature is not supported on non-POSIX.

    # An unset TMPDIR generally selects shared /tmp on Linux. Prefer stable
    # instance-private scratch but never modify an unsafe existing directory.
    from config.paths import get_vibe_remote_dir

    home = get_vibe_remote_dir()
    candidates = (home / "tmp", home / "runtime" / "tmp", Path("/tmp") / f"avibe-tmp-{uuid4().hex}")
    failures = []
    for candidate in candidates:
        try:
            # Allow the existing instance-home alias and macOS's OS-owned /tmp
            # alias for these built-in fallbacks, never for a configured path.
            parent = candidate.parent.resolve(strict=True)
            return str(_private_directory(parent / candidate.name, external=False))
        except (OSError, RuntimeError, ValueError) as exc:
            failures.append(f"{str(candidate)!r}: {exc}")
    raise ValueError("no private fallback could be used (" + "; ".join(failures) + ")")


def apply_runtime_tmpdir(
    configured: object, env: MutableMapping[str, str], logger: logging.Logger | None = None,
) -> bool:
    """Apply at process startup; False means an opted-in directory was refused."""
    old_override = env.pop(_MANAGED_TMPDIR, None)
    if configured == "" and (old_override is None or env.get("TMPDIR") != old_override):
        return True

    reason = None
    if configured != "":
        try:
            path = str(_private_tmpdir(configured))
        except (OSError, RuntimeError, ValueError) as exc:
            reason = exc
        else:
            env["TMPDIR"] = env[_MANAGED_TMPDIR] = path
            if logger is not None:
                logger.info("Using runtime.tmpdir %r for TMPDIR", path)
            return True

    try:
        fallback = _fallback_tmpdir()
    except (OSError, RuntimeError, ValueError) as exc:
        # Even exhaustion of all private scratch locations must not make the
        # optional setting prevent startup. Never keep the invalid override.
        env.pop("TMPDIR", None)
        if logger is not None:
            logger.warning(
                "Ignoring runtime.tmpdir %r; TMPDIR unset, children use platform defaults: %s; %s",
                configured, reason or "override disabled", exc,
            )
        return reason is None
    if fallback is None:
        env.pop("TMPDIR", None)
    else:
        env["TMPDIR"] = fallback
    if logger is not None:
        if reason is not None:
            logger.warning("Ignoring runtime.tmpdir %r; using system scratch %r: %s", configured, fallback, reason)
        else:
            logger.info("runtime.tmpdir disabled; using system scratch %r", fallback)
    return reason is None


def configure_process_tmpdir(configured: object, logger: logging.Logger) -> None:
    """Set the process environment before any service children start."""
    previous = os.environ.get("TMPDIR")
    apply_runtime_tmpdir(configured, os.environ, logger)
    if configured != "" or previous != os.environ.get("TMPDIR"):
        tempfile.tempdir = os.environ.get("TMPDIR")
