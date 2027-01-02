"""Pre-execution verification and immutable staging for ``avault``.

Verification against the code-owned digest table (``core/data/avault_verified_binaries.json``)
is the invariant: no ``avault`` candidate is executed before its bytes are verified against
the shipped digests (six targets per published release since ``0.1.8``; ``0.1.9``
has no published release asset). Launches run from a private, verified, version-and-digest
generation directory rather than directly from a mutable external pathname.
"""

from __future__ import annotations

from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import secrets
import shutil
import stat
import sys
import threading
from typing import Any, Iterator, Mapping

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None

try:
    import msvcrt
except ImportError:  # pragma: no cover - POSIX
    msvcrt = None

from core.private_fs import (
    PrivatePathError,
    ensure_private_directory,
    is_private,
    is_trusted_windows_directory_ancestor,
    make_private_file,
)

VERIFIED_BINARIES_PATH = Path(__file__).resolve().parent / "data" / "avault_verified_binaries.json"
_HASH_CHUNK_BYTES = 64 * 1024
_STATUS_CACHE_MAX_ENTRIES = 32
_DARWIN_USER_TEMP_DIR_CONFSTR = 65537  # _CS_DARWIN_USER_TEMP_DIR (macOS SDK unistd.h)

_POSIX_STRIPPED_ENV_EXACT = frozenset({
    "LD_PRELOAD",
    "LD_LIBRARY_PATH",
    "LD_AUDIT",
    "LD_DEBUG",
    "LD_DEBUG_OUTPUT",
    "LD_DYNAMIC_WEAK",
    "LD_ORIGIN_PATH",
    "LD_PROFILE",
    "LD_PROFILE_OUTPUT",
    "LD_USE_LOAD_BIAS",
    "LD_ASSUME_KERNEL",
    "LD_SHOW_AUXV",
    "GCONV_PATH",
    "IFS",
    "BASH_ENV",
    "ENV",
})

_STATUS_CACHE_LOCK = threading.Lock()
_STATUS_CACHE: OrderedDict[tuple[Any, ...], "VerifiedAvaultBinary"] = OrderedDict()
_STAGE_THREAD_LOCK = threading.Lock()
# One active generation, guarded by _staging_lock. Never used for the CLI.
_LAST_WINDOWS_HELPER: tuple[Any, ...] | None = None
_DIGEST_TABLE_LOCK = threading.Lock()
_DIGEST_TABLE_CACHE: "_DigestTable | None" = None


class AvaultVerificationError(Exception):
    """An ``avault`` binary could not be verified or staged for execution."""


class AvaultVersionTooOldError(AvaultVerificationError):
    """The verified ``avault`` binary is genuine but older than the required floor."""

    def __init__(self, message: str, *, actual_version: str, minimum_version: str) -> None:
        super().__init__(message)
        self.actual_version = actual_version
        self.minimum_version = minimum_version


class AvaultStagingError(AvaultVerificationError):
    """The private staging directory or staged generation failed validation."""


@dataclass(frozen=True)
class VerifiedAvaultBinary:
    """A verified ``avault`` executable matched against the code-owned digest table."""

    source_path: str
    resolved_path: str
    version: str
    sha256: str
    size: int
    target: str


@dataclass(frozen=True)
class VerifiedAvaultLaunch:
    """An immutable, verified staged ``avault`` generation ready to execute."""

    exec_path: str
    exec_dir: str
    source_path: str
    resolved_source_path: str
    version: str
    sha256: str
    size: int
    target: str


@dataclass(frozen=True)
class _DigestTable:
    releases: dict[str, dict[str, tuple[str, int]]]
    by_target_digest: dict[str, dict[str, tuple[str, int]]]
    by_target_sizes: dict[str, frozenset[int]]
    versions: tuple[str, ...]


def avault_platform_target() -> tuple[str | None, str]:
    """Return ``(release_target, platform_label)`` for the current host."""
    system = platform.system()
    machine = platform.machine()
    normalized_system = system.lower()
    normalized_machine = machine.lower()
    platform_label = f"{system or 'unknown'}-{machine or 'unknown'}"

    if normalized_system == "darwin" and normalized_machine == "arm64":
        return "macos-arm64", platform_label
    if normalized_system == "darwin" and normalized_machine in {"x86_64", "amd64"}:
        return "macos-x64", platform_label
    if normalized_system == "linux" and normalized_machine in {"x86_64", "amd64"}:
        return "linux-x64", platform_label
    if normalized_system == "linux" and normalized_machine in {"aarch64", "arm64"}:
        return "linux-arm64", platform_label
    if normalized_system == "windows" and normalized_machine in {"amd64", "x86_64"}:
        return "windows-x64", platform_label
    if normalized_system == "windows" and normalized_machine == "arm64":
        return "windows-arm64", platform_label
    return None, platform_label


def avault_binary_name_for_target(target: str) -> str:
    return "avault.exe" if target.startswith("windows-") else "avault"


def version_at_least(current: str | None, minimum: str) -> bool:
    """Compare dotted semantic versions cleanly without trusting external helpers."""
    if not current:
        return False
    try:
        from packaging.version import InvalidVersion, Version

        try:
            return Version(current) >= Version(minimum)
        except InvalidVersion:
            pass
    except Exception:  # pragma: no cover - fallback when packaging absent
        pass

    def _parts(value: str) -> tuple[int, ...] | None:
        core = value.split("+", 1)[0].split("-", 1)[0]
        try:
            return tuple(int(part) for part in core.split("."))
        except ValueError:
            return None

    cur_parts = _parts(current)
    min_parts = _parts(minimum)
    if cur_parts is None or min_parts is None:
        return False
    width = max(len(cur_parts), len(min_parts))
    return cur_parts + (0,) * (width - len(cur_parts)) >= min_parts + (0,) * (width - len(min_parts))


def _load_digest_table() -> _DigestTable:
    global _DIGEST_TABLE_CACHE
    with _DIGEST_TABLE_LOCK:
        if _DIGEST_TABLE_CACHE is not None:
            return _DIGEST_TABLE_CACHE
        raw = json.loads(VERIFIED_BINARIES_PATH.read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or raw.get("schema_version") != 1 or not isinstance(raw.get("releases"), dict):
            raise AvaultVerificationError("shipped avault verification table is invalid")
        releases: dict[str, dict[str, tuple[str, int]]] = {}
        by_target_digest: dict[str, dict[str, tuple[str, int]]] = {}
        by_target_sizes_mut: dict[str, set[int]] = {}
        versions: list[str] = []
        for version, targets in raw["releases"].items():
            if not isinstance(version, str) or not version or not isinstance(targets, dict):
                raise AvaultVerificationError("shipped avault verification table has invalid release entry")
            versions.append(version)
            rel_map: dict[str, tuple[str, int]] = {}
            for target, entry in targets.items():
                if not isinstance(target, str) or not isinstance(entry, dict):
                    raise AvaultVerificationError("shipped avault verification table has invalid target entry")
                sha256 = entry.get("sha256")
                size = entry.get("size")
                if (
                    not isinstance(sha256, str)
                    or len(sha256) != 64
                    or any(ch not in "0123456789abcdef" for ch in sha256)
                    or type(size) is not int
                    or size <= 0
                ):
                    raise AvaultVerificationError(
                        f"shipped avault verification table has invalid digest entry for {version}/{target}"
                    )
                rel_map[target] = (sha256, size)
                target_digests = by_target_digest.setdefault(target, {})
                if sha256 in target_digests and target_digests[sha256] != (version, size):
                    raise AvaultVerificationError(
                        f"duplicate digest in avault verification table for {target}: {sha256}"
                    )
                target_digests[sha256] = (version, size)
                by_target_sizes_mut.setdefault(target, set()).add(size)
            releases[version] = rel_map
        table = _DigestTable(
            releases=releases,
            by_target_digest=by_target_digest,
            by_target_sizes={t: frozenset(sizes) for t, sizes in by_target_sizes_mut.items()},
            versions=tuple(versions),
        )
        _DIGEST_TABLE_CACHE = table
        return table


def supported_avault_versions() -> tuple[str, ...]:
    return _load_digest_table().versions


def expected_avault_binary_digest(version: str, target: str) -> tuple[str, int] | None:
    """Return ``(sha256, size)`` for the given ``(version, target)`` in the code-owned table."""
    return _load_digest_table().releases.get(version, {}).get(target)


def clear_avault_verification_cache() -> None:
    """Clear the bounded read-only status verification cache."""
    with _STATUS_CACHE_LOCK:
        _STATUS_CACHE.clear()


def _is_bare_command_name(value: str) -> bool:
    if not value:
        return True
    if os.path.isabs(value) or value.startswith("~"):
        return False
    seps = {os.sep}
    if os.altsep:
        seps.add(os.altsep)
    return not any(sep in value for sep in seps)


def _passive_search_dirs(path_env: str | None = None, *, managed_first: bool = False) -> list[Path]:
    raw_path = os.environ.get("PATH", "") if path_env is None else path_env
    dirs: list[Path] = []
    seen: set[str] = set()

    def _add(candidate: Path) -> None:
        try:
            expanded = candidate.expanduser()
            key = os.path.normcase(os.path.abspath(os.fspath(expanded)))
        except (OSError, ValueError, RuntimeError):
            return
        if key not in seen:
            seen.add(key)
            dirs.append(expanded)

    home = Path.home()
    if managed_first:
        _add(home / ".local" / "bin")
    for entry in raw_path.split(os.pathsep):
        cleaned = entry.strip().strip('"')
        if cleaned:
            _add(Path(cleaned))
    if not managed_first:
        _add(home / ".local" / "bin")
    if sys.platform != "win32":
        for extra in (Path("/opt/homebrew/bin"), Path("/usr/local/bin")):
            _add(extra)
    return dirs


def versioned_avault_path(version: str, target: str) -> Path:
    return Path.home() / ".local" / "bin" / "avault-versions" / version / avault_binary_name_for_target(target)


def ensure_avault_install_directories(install_path: Path) -> None:
    """Keep both managed directories private; never follow a redirect back to bin."""
    for directory in (install_path.parent.parent, install_path.parent):
        if os.name == "nt":
            try:
                if directory.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                    raise PrivatePathError(f"redirected avault directory at {directory}")
            except FileNotFoundError:
                pass
        _ensure_owned_private_staging_dir(directory)


def iter_passive_avault_candidates(
    configured_path: str | None = None,
    *,
    path_env: str | None = None,
    target: str | None = None,
) -> list[str]:
    """Return concrete candidate paths for ``avault`` without running any subprocess.

    Unlike ``shutil.which``, enumerates EVERY matching file across ``PATH`` and
    standard user bin directories so an unverified look-alike earlier in ``PATH``
    cannot shadow a genuine binary later in ``PATH`` or in ``~/.local/bin``.
    Malformed configured/PATH entries (e.g. unknown ``~user`` or NUL bytes) are
    isolated per entry and skipped cleanly. Check explicit paths first, then
    known versioned installs (newest first). For a failed explicit path the
    legacy managed location also takes precedence over ambient ``PATH``.
    """
    resolved_target = target or avault_platform_target()[0] or ""
    binary_name = avault_binary_name_for_target(resolved_target)
    raw = (configured_path or "avault").strip()
    candidates: list[str] = []
    seen: set[str] = set()

    def _push(path_obj: Path) -> None:
        try:
            expanded = path_obj.expanduser()
            abs_str = os.path.abspath(os.fspath(expanded))
            real_str = os.path.realpath(abs_str)
        except (OSError, ValueError, RuntimeError):
            return
        dedupe_key = os.path.normcase(real_str)
        if dedupe_key in seen:
            return
        seen.add(dedupe_key)
        candidates.append(abs_str)

    explicit_configured = bool(raw) and not _is_bare_command_name(raw)
    if explicit_configured:
        try:
            explicit = Path(raw)
            _push(explicit)
            if resolved_target.startswith("windows-") and explicit.suffix.lower() != ".exe":
                _push(explicit.with_suffix(".exe"))
        except (OSError, ValueError, RuntimeError):
            pass

    # Only probe releases shipped with the side-by-side layout. Never enumerate
    # an untrusted tree; the directory name is a hint, not proof of version.
    releases = (
        (tuple(map(int, parts)), version)
        for version in supported_avault_versions()
        if len(parts := version.split(".")) == 3 and all(part.isdecimal() for part in parts)
    )
    for parts, version in sorted(releases, reverse=True):
        if parts < (0, 1, 22):
            break
        candidate = versioned_avault_path(version, resolved_target)
        try:
            candidate.lstat()
        except OSError:
            continue
        _push(candidate)

    bare_names: list[str] = []
    if raw and _is_bare_command_name(raw) and "\x00" not in raw:
        bare_names.append(raw)
        if resolved_target.startswith("windows-") and not raw.lower().endswith(".exe"):
            bare_names.append(f"{raw}.exe")
    if binary_name not in bare_names:
        bare_names.append(binary_name)

    for directory in _passive_search_dirs(path_env, managed_first=explicit_configured):
        for name in bare_names:
            try:
                candidate = directory / name
                candidate.lstat()
            except (OSError, ValueError, RuntimeError):
                continue
            _push(candidate)
    return candidates


def _candidate_is_executable(resolved_path: str, target: str) -> bool:
    if target.startswith("windows-"):
        return resolved_path.lower().endswith(".exe") and os.access(resolved_path, os.R_OK)
    return os.access(resolved_path, os.R_OK | os.X_OK)


def _open_readonly_regular_fd(resolved_path: str) -> tuple[int, os.stat_result]:
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
    if os.name == "nt":
        flags |= getattr(os, "O_BINARY", 0)
    else:
        flags |= getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(resolved_path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise AvaultVerificationError("avault candidate is not a regular file")
        return fd, st
    except Exception:
        os.close(fd)
        raise


def _stat_identity(st: os.stat_result) -> tuple[int, int, int, int, int]:
    return (
        st.st_dev,
        st.st_ino,
        st.st_size,
        st.st_mtime_ns,
        st.st_ctime_ns if os.name != "nt" else 0,
    )


def _hash_open_fd_bounded(fd: int, expected_size: int) -> str:
    hasher = hashlib.sha256()
    remaining = expected_size
    while remaining > 0:
        chunk = os.read(fd, min(_HASH_CHUNK_BYTES, remaining))
        if not chunk:
            raise AvaultVerificationError("avault candidate shrank while hashing")
        hasher.update(chunk)
        remaining -= len(chunk)
    extra = os.read(fd, 1)
    if extra:
        raise AvaultVerificationError("avault candidate grew while hashing")
    return hasher.hexdigest()


def _verify_single_path_uncached(
    candidate_path: str,
    *,
    target: str | None = None,
) -> VerifiedAvaultBinary | None:
    resolved_target = target or avault_platform_target()[0]
    if not resolved_target:
        return None
    table = _load_digest_table()
    known_sizes = table.by_target_sizes.get(resolved_target)
    if not known_sizes:
        return None
    try:
        abs_source = os.path.abspath(os.fspath(Path(candidate_path).expanduser()))
        resolved_path = os.path.realpath(abs_source)
    except (OSError, ValueError, RuntimeError):
        return None
    if not _candidate_is_executable(resolved_path, resolved_target):
        return None
    try:
        fd, pre_st = _open_readonly_regular_fd(resolved_path)
    except (OSError, AvaultVerificationError):
        return None
    try:
        if pre_st.st_size not in known_sizes:
            return None
        digest = _hash_open_fd_bounded(fd, pre_st.st_size)
        post_st = os.fstat(fd)
        if _stat_identity(post_st) != _stat_identity(pre_st):
            return None
    except (OSError, AvaultVerificationError):
        return None
    finally:
        os.close(fd)
    match = table.by_target_digest.get(resolved_target, {}).get(digest)
    if match is None:
        return None
    version, expected_size = match
    if pre_st.st_size != expected_size:
        return None
    return VerifiedAvaultBinary(
        source_path=abs_source,
        resolved_path=resolved_path,
        version=version,
        sha256=digest,
        size=expected_size,
        target=resolved_target,
    )


def verify_avault_binary_for_status(
    candidate_path: str,
    *,
    target: str | None = None,
) -> VerifiedAvaultBinary | None:
    """Verify ``candidate_path`` for read-only status/capability reporting.

    Uses a bounded positive-only stat cache keyed on ``(target, realpath, dev,
    ino, size, mtime_ns, ctime_ns)`` so repeated status polls avoid re-hashing
    unchanged binaries while failures are never cached. Never use this cache to
    authorize a subprocess launch; launches must call
    :func:`prepare_verified_avault_launch`.
    """
    resolved_target = target or avault_platform_target()[0]
    if not resolved_target or not candidate_path:
        return None
    try:
        abs_source = os.path.abspath(os.fspath(Path(candidate_path).expanduser()))
        resolved_path = os.path.realpath(abs_source)
        st = os.lstat(resolved_path)
    except (OSError, ValueError, RuntimeError):
        return None
    if not stat.S_ISREG(st.st_mode) or not _candidate_is_executable(resolved_path, resolved_target):
        return None
    cache_key = (resolved_target, resolved_path, *_stat_identity(st))
    with _STATUS_CACHE_LOCK:
        cached = _STATUS_CACHE.get(cache_key)
        if cached is not None:
            _STATUS_CACHE.move_to_end(cache_key)
            if cached.source_path == abs_source:
                return cached
            return VerifiedAvaultBinary(
                source_path=abs_source,
                resolved_path=cached.resolved_path,
                version=cached.version,
                sha256=cached.sha256,
                size=cached.size,
                target=cached.target,
            )

    verified = _verify_single_path_uncached(abs_source, target=resolved_target)
    if verified is None:
        return None
    try:
        post_st = os.lstat(verified.resolved_path)
    except OSError:
        return None
    if _stat_identity(post_st) != _stat_identity(st):
        return None
    with _STATUS_CACHE_LOCK:
        _STATUS_CACHE[cache_key] = verified
        _STATUS_CACHE.move_to_end(cache_key)
        while len(_STATUS_CACHE) > _STATUS_CACHE_MAX_ENTRIES:
            _STATUS_CACHE.popitem(last=False)
    return verified


def resolve_verified_avault_for_status(
    configured_path: str | None = None,
    *,
    path_env: str | None = None,
    target: str | None = None,
) -> VerifiedAvaultBinary | None:
    """Resolve and verify the first genuine ``avault`` candidate for read-only status."""
    for candidate in iter_passive_avault_candidates(configured_path, path_env=path_env, target=target):
        verified = verify_avault_binary_for_status(candidate, target=target)
        if verified is not None:
            return verified
    return None


def verify_avault_binary_uncached(
    candidate_path: str,
    *,
    target: str | None = None,
) -> VerifiedAvaultBinary | None:
    """Verify ``candidate_path`` directly from disk without consulting the status cache."""
    if not candidate_path:
        return None
    return _verify_single_path_uncached(candidate_path, target=target)


def resolve_verified_avault_uncached(
    configured_path: str | None = None,
    *,
    path_env: str | None = None,
    target: str | None = None,
) -> VerifiedAvaultBinary | None:
    """Resolve and freshly verify the first genuine ``avault`` candidate (never uses status cache)."""
    for candidate in iter_passive_avault_candidates(configured_path, path_env=path_env, target=target):
        verified = _verify_single_path_uncached(candidate, target=target)
        if verified is not None:
            return verified
    return None


def managed_avault_path_is_unverified(
    managed_path: Path | str,
    *,
    target: str | None = None,
) -> bool:
    """Return True if Avibe's managed ``avault`` path exists on disk but fails digest verification.

    Strictly passive: performs only lstat/realpath/open+hash checks and never
    executes the candidate or mutates disk state.
    """
    resolved_target = target or avault_platform_target()[0]
    if not resolved_target:
        return False
    try:
        expanded = Path(managed_path).expanduser()
        lst = os.lstat(os.fspath(expanded))
    except (OSError, ValueError, RuntimeError):
        return False
    if not (stat.S_ISREG(lst.st_mode) or stat.S_ISLNK(lst.st_mode)):
        return False
    return _verify_single_path_uncached(os.fspath(expanded), target=resolved_target) is None


def has_unverified_avault_candidate(
    configured_path: str | None = None,
    *,
    path_env: str | None = None,
    target: str | None = None,
) -> bool:
    """Return True if any passive ``avault`` executable candidate exists on disk but fails verification.

    Used on refusal paths so an offline user whose installed helper is not in
    this release's digest table receives an accurate message instead of
    "avault is not installed".
    """
    resolved_target = target or avault_platform_target()[0]
    if not resolved_target:
        return False
    for candidate in iter_passive_avault_candidates(
        configured_path,
        path_env=path_env,
        target=resolved_target,
    ):
        try:
            abs_source = os.path.abspath(os.fspath(Path(candidate).expanduser()))
            resolved_path = os.path.realpath(abs_source)
            st = os.lstat(resolved_path)
        except (OSError, ValueError, RuntimeError):
            continue
        if not stat.S_ISREG(st.st_mode) or not _candidate_is_executable(resolved_path, resolved_target):
            continue
        if _verify_single_path_uncached(abs_source, target=resolved_target) is None:
            return True
    return False


def _clear_macos_quarantine(path: Path) -> None:
    if sys.platform != "darwin":
        return
    try:
        os.removexattr(path, "com.apple.quarantine")
    except (AttributeError, FileNotFoundError, OSError):
        pass


_DARWIN_ACL_TYPE_EXTENDED = 0x00000100
_DARWIN_MNT_NOEXEC = 0x00000004
_DARWIN_ACL_MUTATION_PERMS = frozenset({
    "write",
    "append",
    "add_file",
    "add_subdirectory",
    "delete",
    "delete_child",
    "writeattr",
    "writeextattr",
    "writesecurity",
    "chown",
})
_DARWIN_LIBC: Any = None


def _get_darwin_libc():
    global _DARWIN_LIBC
    if _DARWIN_LIBC is None:
        import ctypes

        libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
        libc.acl_get_file.argtypes = [ctypes.c_char_p, ctypes.c_int]
        libc.acl_get_file.restype = ctypes.c_void_p
        libc.acl_get_fd_np.argtypes = [ctypes.c_int, ctypes.c_int]
        libc.acl_get_fd_np.restype = ctypes.c_void_p
        libc.acl_to_text.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ssize_t)]
        libc.acl_to_text.restype = ctypes.c_void_p
        libc.acl_free.argtypes = [ctypes.c_void_p]
        libc.acl_free.restype = ctypes.c_int
        statfs_fn = getattr(libc, "statfs$INODE64", libc.statfs)
        statfs_fn.argtypes = [ctypes.c_char_p, ctypes.c_void_p]
        statfs_fn.restype = ctypes.c_int
        _DARWIN_LIBC = (libc, statfs_fn)
    return _DARWIN_LIBC


def _darwin_acl_text_has_untrusted_mutation(
    acl_text: str,
    my_uid: int,
    *,
    reject_inheritable_mutation: bool = False,
) -> bool:
    """Return True if macOS ``acl_to_text`` output grants any non-root/non-self principal mutation rights.

    Harmless ``deny`` entries (such as macOS's default ``everyone:12:deny:delete`` on home
    directories) are ignored. When ``reject_inheritable_mutation`` is False (ancestor checks),
    ``only_inherit`` entries are ignored because they do not grant access to the existing
    ancestor itself; when True (staging-root selection), untrusted ``only_inherit`` entries
    with ``directory_inherit`` or ``file_inherit`` and mutation rights are rejected because
    newly created ``.staging-*`` children would inherit effective write access immediately.
    Unexpected/malformed allow entries fail closed (return True).
    """
    trusted_uids = {"0", str(my_uid)}
    for raw_line in acl_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("!#acl"):
            continue
        parts = line.split(":", 5)
        if len(parts) < 6:
            return True
        principal_type, _uuid, _name, principal_id, action_raw, perms_raw = parts
        action_tokens = [tok.strip().lower() for tok in action_raw.split(",") if tok.strip()]
        if not action_tokens:
            return True
        verb = action_tokens[0]
        action_flags = set(action_tokens[1:])
        if verb == "deny":
            continue
        if verb != "allow":
            return True
        if principal_type == "user" and principal_id in trusted_uids:
            continue
        perms = {p.strip().lower() for p in perms_raw.split(",") if p.strip()}
        all_flags = action_flags | perms
        if "only_inherit" in all_flags:
            if not reject_inheritable_mutation:
                continue
            if not (all_flags & {"directory_inherit", "file_inherit"}):
                continue
        if perms & _DARWIN_ACL_MUTATION_PERMS:
            return True
    return False


def _darwin_acl_handle_is_trusted(
    acl_ptr: Any,
    errno_val: int,
    my_uid: int,
    *,
    reject_inheritable_mutation: bool = False,
) -> bool:
    import ctypes
    import errno as _errno

    if not acl_ptr:
        return errno_val in (_errno.ENOENT, _errno.ENOTSUP, _errno.EOPNOTSUPP)
    libc, _ = _get_darwin_libc()
    txt_ptr = None
    try:
        txt_ptr = libc.acl_to_text(acl_ptr, None)
        if not txt_ptr:
            return False
        acl_text = ctypes.string_at(txt_ptr).decode("utf-8", "replace")
        return not _darwin_acl_text_has_untrusted_mutation(
            acl_text,
            my_uid,
            reject_inheritable_mutation=reject_inheritable_mutation,
        )
    finally:
        if txt_ptr:
            libc.acl_free(txt_ptr)
        libc.acl_free(acl_ptr)


def _darwin_path_acl_is_trusted(
    path: Path,
    my_uid: int,
    *,
    reject_inheritable_mutation: bool = False,
) -> bool:
    if sys.platform != "darwin":
        return True
    import ctypes

    try:
        libc, _ = _get_darwin_libc()
        ctypes.set_errno(0)
        acl_ptr = libc.acl_get_file(os.fsencode(os.fspath(path)), _DARWIN_ACL_TYPE_EXTENDED)
        return _darwin_acl_handle_is_trusted(
            acl_ptr,
            ctypes.get_errno(),
            my_uid,
            reject_inheritable_mutation=reject_inheritable_mutation,
        )
    except OSError:
        return False


def _darwin_fd_acl_is_trusted(
    fd: int,
    my_uid: int,
    *,
    reject_inheritable_mutation: bool = False,
) -> bool:
    if sys.platform != "darwin":
        return True
    import ctypes

    try:
        libc, _ = _get_darwin_libc()
        ctypes.set_errno(0)
        acl_ptr = libc.acl_get_fd_np(fd, _DARWIN_ACL_TYPE_EXTENDED)
        return _darwin_acl_handle_is_trusted(
            acl_ptr,
            ctypes.get_errno(),
            my_uid,
            reject_inheritable_mutation=reject_inheritable_mutation,
        )
    except OSError:
        return False


def _darwin_path_is_noexec(path: Path) -> bool:
    import ctypes
    import struct

    try:
        _libc, statfs_fn = _get_darwin_libc()
        buf = ctypes.create_string_buffer(2500)
        if statfs_fn(os.fsencode(os.fspath(path)), buf) != 0:
            return True
        # 64-bit Darwin struct statfs: f_flags (uint32) sits at byte offset 64.
        (f_flags,) = struct.unpack_from("<I", buf.raw, 64)
        return bool(f_flags & _DARWIN_MNT_NOEXEC)
    except OSError:
        return True


def _path_is_noexec(path: Path) -> bool:
    if os.name == "nt":
        return False
    if sys.platform == "darwin":
        return _darwin_path_is_noexec(path)
    if not hasattr(os, "statvfs"):
        return False
    st_noexec = getattr(os, "ST_NOEXEC", 0)
    if not st_noexec:
        return False
    try:
        return bool(os.statvfs(path).f_flag & st_noexec)
    except OSError:
        return True


def _physical_avibe_home() -> Path:
    from config import paths

    vibe_home = paths.get_vibe_remote_dir()
    return paths.physical_home(vibe_home)


def _has_symlink_component_below(anchor: Path, target: Path) -> bool:
    if ".." in target.parts:
        return True
    try:
        rel = target.relative_to(anchor)
    except ValueError:
        return False
    cur = anchor
    for part in rel.parts:
        cur = cur / part
        try:
            if cur.is_symlink():
                return True
        except OSError:
            return True
    return False


def _is_same_or_descendant(candidate: Path, root: Path) -> bool:
    try:
        cand_norm = os.path.normcase(os.path.realpath(str(candidate)))
        root_norm = os.path.normcase(os.path.realpath(str(root)))
        return os.path.commonpath([cand_norm, root_norm]) == root_norm
    except (OSError, ValueError):
        return True  # fail closed on ambiguity


def _darwin_user_temp_dir() -> Path | None:
    if sys.platform != "darwin" or not hasattr(os, "confstr"):
        return None
    try:
        raw = os.confstr(_DARWIN_USER_TEMP_DIR_CONFSTR)
    except (OSError, ValueError):
        return None
    if not raw or not isinstance(raw, str):
        return None
    base = Path(raw)
    try:
        st = base.lstat()
    except OSError:
        return None
    if not stat.S_ISDIR(st.st_mode) or base.is_symlink():
        return None
    if st.st_uid != os.getuid() or (stat.S_IMODE(st.st_mode) & 0o077) != 0:
        return None
    return base


def _validate_private_dir_strict(path: Path, *, reject_inheritable_mutation: bool = False) -> bool:
    try:
        st = path.lstat()
    except OSError:
        return False
    if not stat.S_ISDIR(st.st_mode) or path.is_symlink():
        return False
    if os.name == "nt":
        if bool(getattr(st, "st_file_attributes", 0) & 0x0400):
            return False
        return is_private(path, st.st_mode)
    my_uid = os.getuid()
    if st.st_uid != my_uid or stat.S_IMODE(st.st_mode) != 0o700:
        return False
    return _darwin_path_acl_is_trusted(
        path,
        my_uid,
        reject_inheritable_mutation=reject_inheritable_mutation,
    )


def _validate_trusted_dir_chain(path: Path) -> bool:
    """Verify every directory along ``path``'s canonical chain cannot be rewritten by untrusted accounts.

    On POSIX, every ancestor from ``/`` to ``path`` must be owned by root or the
    current UID and must not be group/world-writable (except a root-owned sticky
    OS temp directory such as ``/tmp``). On Windows, rejects symlink or reparse
    point redirections along the chain.
    """
    try:
        if ".." in path.parts:
            return False
        if os.name == "nt":
            cur = type(path)(os.path.abspath(os.fspath(path)))
            chain = [cur, *cur.parents]
            for ancestor in reversed(chain):
                try:
                    st = ancestor.lstat()
                except OSError:
                    return False
                if not stat.S_ISDIR(st.st_mode) or ancestor.is_symlink():
                    return False
                if bool(getattr(st, "st_file_attributes", 0) & 0x0400):
                    return False
                if not is_trusted_windows_directory_ancestor(
                    ancestor,
                    is_drive_root=(ancestor == ancestor.parent),
                ):
                    return False
            return True

        # Reject symlink on the target itself; walk the canonical ancestor chain for
        # ownership and write-bit safety (accommodating macOS system links like /var -> /private/var).
        target_st = path.lstat()
        if not stat.S_ISDIR(target_st.st_mode) or path.is_symlink():
            return False
        canonical = Path(os.path.realpath(os.fspath(path)))
        my_uid = os.getuid()
        chain = [canonical, *canonical.parents]
        for ancestor in reversed(chain):
            st = ancestor.lstat()
            if not stat.S_ISDIR(st.st_mode) or ancestor.is_symlink():
                return False
            if st.st_uid not in (0, my_uid):
                return False
            mode = stat.S_IMODE(st.st_mode)
            if (mode & 0o022) != 0:
                if not (st.st_uid == 0 and bool(st.st_mode & stat.S_ISVTX)):
                    return False
            if not _darwin_path_acl_is_trusted(ancestor, my_uid):
                return False
        return True
    except (OSError, ValueError):
        return False


def _windows_helper_stamp(fd: int, path: Path, pin: str, info: os.stat_result) -> tuple[Any, ...] | None:
    from core.agent_core.tools.windows_files import change_time_ns

    # Windows st_ctime can be birth time; even a write restoring mtime must
    # invalidate the remembered hash. Without that information, hash normally.
    try:
        changed = change_time_ns(fd)
    except OSError:
        return None
    if not info.st_ino or changed <= 0:
        return None
    return (path, pin, *_stat_identity(info), changed)


def _verify_private_executable_file_strict_stat(
    path: Path,
    *,
    expected_sha256: str,
    expected_size: int,
    windows_helper: bool = False,
) -> os.stat_result | None:
    global _LAST_WINDOWS_HELPER
    try:
        st_l = path.lstat()
    except OSError:
        return None
    if not stat.S_ISREG(st_l.st_mode) or path.is_symlink():
        return None
    if os.name != "nt":
        if st_l.st_uid != os.getuid() or stat.S_IMODE(st_l.st_mode) != 0o500:
            return None
    try:
        fd, pre_st = _open_readonly_regular_fd(str(path))
    except (OSError, AvaultVerificationError):
        return None
    try:
        if os.name == "nt":
            if not is_private(path, pre_st.st_mode, fd=fd):
                return None
            if bool(pre_st.st_mode & stat.S_IWRITE):
                return None
        else:
            my_uid = os.getuid()
            if pre_st.st_uid != my_uid or stat.S_IMODE(pre_st.st_mode) != 0o500:
                return None
            if not _darwin_fd_acl_is_trusted(fd, my_uid):
                return None
        if pre_st.st_size != expected_size:
            return None
        # Only staging the inert Windows sibling can reuse a read. avault
        # independently verifies its full pin under the launch lock every time.
        stamp = _windows_helper_stamp(fd, path, expected_sha256, pre_st) if windows_helper else None
        if stamp is None or stamp != _LAST_WINDOWS_HELPER:
            if _hash_open_fd_bounded(fd, expected_size) != expected_sha256:
                return None
        post_st = os.fstat(fd)
        if _stat_identity(post_st) != _stat_identity(pre_st):
            return None
        if stamp is not None and _windows_helper_stamp(fd, path, expected_sha256, post_st) != stamp:
            return None
        # Confirm the path entry still points to the exact verified FD without symlinks.
        end_l = path.lstat()
        if not stat.S_ISREG(end_l.st_mode) or path.is_symlink() or _stat_identity(end_l) != _stat_identity(post_st):
            return None
        if windows_helper:
            if not _windows_helper_layout(path, end_l):
                return None
            _LAST_WINDOWS_HELPER = stamp
        return post_st
    except (OSError, AvaultVerificationError):
        return None
    finally:
        os.close(fd)


OP_HELPER_NAME = re.compile(r"avault-op-[0-9a-f]{12}")
WINDOWS_OP_HELPER_NAME = re.compile(r"avault-op-[0-9a-f]{12}\.exe")


def _windows_helper_layout(path: Path, info: os.stat_result) -> bool:
    return (
        bool(WINDOWS_OP_HELPER_NAME.fullmatch(path.name))
        and stat.S_ISREG(info.st_mode)
        and not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        and not info.st_mode & stat.S_IWRITE
        and info.st_nlink == 1
        and 0 < info.st_size <= 128 * 1024 * 1024
        and is_private(path, info.st_mode)
    )


def _verify_staged_avault_path_stat(
    exec_path: str | Path,
    *,
    expected_sha256: str,
    expected_size: int,
    expected_binary_name: str,
) -> os.stat_result | None:
    bin_path = Path(exec_path)
    gen_dir = bin_path.parent
    if bin_path.name != expected_binary_name:
        return None
    if not _validate_private_dir_strict(gen_dir) or not _validate_trusted_dir_chain(gen_dir):
        return None
    try:
        entries = os.listdir(gen_dir)
    except OSError:
        return None
    if entries != [expected_binary_name]:
        # One inert sibling, never a DLL or an additional search directory.
        # avault verifies the full pin again under its launch lock.
        if len(entries) != 2 or expected_binary_name not in entries:
            return None
        entries.remove(expected_binary_name)
        sibling = gen_dir / entries[0]
        try:
            st = sibling.lstat()
            if os.name == "nt":
                if expected_binary_name != "avault.exe" or not _windows_helper_layout(sibling, st):
                    return None
            elif (expected_binary_name != "avault" or not OP_HELPER_NAME.fullmatch(sibling.name)
                  or not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) != 0o500):
                return None
        except OSError:
            return None
    return _verify_private_executable_file_strict_stat(
        bin_path,
        expected_sha256=expected_sha256,
        expected_size=expected_size,
    )


def verify_staged_avault_path(
    exec_path: str | Path,
    *,
    expected_sha256: str,
    expected_size: int,
    expected_binary_name: str,
) -> bool:
    """Verify a staged generation, its full ancestor chain, and the avault binary."""
    return (
        _verify_staged_avault_path_stat(
            exec_path,
            expected_sha256=expected_sha256,
            expected_size=expected_size,
            expected_binary_name=expected_binary_name,
        )
        is not None
    )


def _os_staging_fallback_candidates() -> list[tuple[Path, Path | None]]:
    """Return OS-owned fallback staging roots used when ``AVIBE_HOME/run`` is unavailable."""
    fallbacks: list[tuple[Path, Path | None]] = []
    if sys.platform == "darwin":
        darwin_tmp = _darwin_user_temp_dir()
        if darwin_tmp is not None:
            fallbacks.append((darwin_tmp / "avibe-avault-verified", darwin_tmp))
    elif sys.platform.startswith("linux"):
        uid = os.getuid()
        run_user = Path(f"/run/user/{uid}")
        if _is_trusted_linux_run_user_dir(run_user, uid):
            fallbacks.append((run_user / "avibe-avault-verified", run_user))
        tmp_root = Path("/tmp")
        if _is_trusted_sticky_tmp(tmp_root):
            fallbacks.append((tmp_root / f"avibe-avault-verified-{uid}", tmp_root))
    elif os.name == "nt":
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            fallbacks.append((Path(local_app_data) / "Avibe" / "verified-avault", None))
    return fallbacks


def _ensure_owned_private_staging_dir(candidate: Path, *, allow_repair_owned: bool = True) -> None:
    """Create or validate ``candidate`` as an owner-private directory without pathname-following chmod.

    On POSIX, if ``candidate`` already exists, opens it with ``O_NOFOLLOW | O_DIRECTORY`` and
    checks ``fstat`` ownership BEFORE touching permissions (via ``fchmod`` only), so a
    pre-existing directory owned by another user in shared ``/tmp`` is never mutated.
    """
    if os.name == "nt":
        ensure_private_directory(candidate, repair=allow_repair_owned)
        return

    candidate.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.mkdir(candidate, 0o700)
        return
    except FileExistsError:
        pass

    flags = (
        os.O_RDONLY
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    fd = os.open(candidate, flags)
    try:
        st = os.fstat(fd)
        my_uid = os.getuid()
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != my_uid:
            raise PrivatePathError(f"staging directory is not owned by current user at {candidate}")
        if not _darwin_fd_acl_is_trusted(fd, my_uid, reject_inheritable_mutation=True):
            raise PrivatePathError(f"staging directory has untrusted ACL at {candidate}")
        if stat.S_IMODE(st.st_mode) != 0o700:
            if not allow_repair_owned:
                raise PrivatePathError(f"staging directory permissions are unsafe at {candidate}")
            os.fchmod(fd, 0o700)
    finally:
        os.close(fd)


def _select_staging_root() -> Path:
    candidates: list[tuple[Path, Path | None]] = []
    try:
        physical_home = _physical_avibe_home()
        candidates.append((physical_home / "run" / "verified-avault", physical_home))
    except Exception:  # noqa: BLE001
        pass

    candidates.extend(_os_staging_fallback_candidates())

    last_error: str = "no writable executable private staging directory available"
    for candidate, anchor in candidates:
        if anchor is not None and _has_symlink_component_below(anchor, candidate):
            last_error = f"untrusted symlink along staging path {candidate}"
            continue
        # Never assume repairing the leaf fixes an unsafe existing parent chain.
        existing_parent = candidate.parent
        while not existing_parent.exists() and existing_parent != existing_parent.parent:
            existing_parent = existing_parent.parent
        if not _validate_trusted_dir_chain(existing_parent):
            last_error = f"untrusted staging parent chain at {existing_parent}"
            continue
        is_shared_tmp_leaf = os.name != "nt" and anchor == Path("/tmp")
        try:
            _ensure_owned_private_staging_dir(candidate, allow_repair_owned=not is_shared_tmp_leaf)
        except (OSError, PrivatePathError) as exc:
            last_error = str(exc)
            continue
        if anchor is not None and _has_symlink_component_below(anchor, candidate):
            last_error = f"untrusted symlink along staging path {candidate}"
            continue
        if _path_is_noexec(candidate):
            last_error = f"staging filesystem is mounted noexec at {candidate}"
            continue
        if (
            not _validate_private_dir_strict(candidate, reject_inheritable_mutation=True)
            or not _validate_trusted_dir_chain(candidate)
        ):
            last_error = f"staging directory permissions or ancestor chain invalid at {candidate}"
            continue
        return candidate
    raise AvaultStagingError(last_error)


def _owned_staging_dir_is_repairable(candidate: Path) -> bool:
    """Return True only when ``_ensure_owned_private_staging_dir`` would repair and accept ``candidate``.

    Matches the exact non-mutating preconditions of
    :func:`_ensure_owned_private_staging_dir`: same-UID directory opened with
    ``O_NOFOLLOW | O_DIRECTORY``, trusted Darwin ACL, trusted parent chain, and
    a mode-only difference (``!= 0o700``). Never modifies permissions.
    """
    if os.name == "nt":
        return False
    if not _validate_trusted_dir_chain(candidate.parent):
        return False
    flags = (
        os.O_RDONLY
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    try:
        fd = os.open(candidate, flags)
    except OSError:
        return False
    try:
        st = os.fstat(fd)
        my_uid = os.getuid()
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != my_uid:
            return False
        if not _darwin_fd_acl_is_trusted(fd, my_uid, reject_inheritable_mutation=True):
            return False
        return stat.S_IMODE(st.st_mode) != 0o700
    except OSError:
        return False
    finally:
        os.close(fd)


def find_existing_staged_avault_identity(verified: VerifiedAvaultBinary) -> dict[str, Any] | None:
    """Passively locate and bind the stat identity of an already-staged executable for ``verified``.

    Strictly read-only: never creates directories, lock files, or staged copies,
    and never repairs permissions. Preserves :func:`_select_staging_root` root
    precedence (if an earlier candidate is missing-and-creatable or owned and
    mode-repairable with a trusted ACL, stops and returns ``None`` rather than
    falling through to a lower-precedence fallback root), canonicalizes only the
    OS-owned anchor before verifying Avibe-owned components (matching macOS
    ``/var`` -> ``/private/var`` resolution without following leaf symlinks),
    and returns the ``dev/ino/size/mtime_ns`` identity directly from the
    verified open file descriptor that was hashed.
    """
    candidates: list[tuple[Path, Path | None]] = []
    try:
        physical_home = _physical_avibe_home()
        candidates.append((physical_home / "run" / "verified-avault", physical_home))
    except Exception:  # noqa: BLE001
        pass

    candidates.extend(_os_staging_fallback_candidates())
    binary_name = avault_binary_name_for_target(verified.target)
    gen_name = f"{verified.version}-{verified.sha256[:16]}"

    for candidate, anchor in candidates:
        if anchor is not None and _has_symlink_component_below(anchor, candidate):
            continue
        if anchor is not None:
            try:
                rel = candidate.relative_to(anchor)
                canonical_anchor = Path(os.path.realpath(os.fspath(anchor)))
                canonical_candidate = canonical_anchor / rel
            except (OSError, ValueError):
                continue
        else:
            canonical_candidate = candidate

        existing_parent = canonical_candidate.parent
        while not existing_parent.exists() and existing_parent != existing_parent.parent:
            existing_parent = existing_parent.parent
        if not _validate_trusted_dir_chain(existing_parent):
            continue
        is_shared_tmp_leaf = os.name != "nt" and anchor == Path("/tmp")
        try:
            st = os.lstat(canonical_candidate)
        except FileNotFoundError:
            # If `_select_staging_root()` would create this earlier root, stop here
            # so a stale fallback generation cannot falsely match.
            if not _path_is_noexec(existing_parent) and os.access(existing_parent, os.W_OK | os.X_OK):
                return None
            continue
        except OSError:
            continue
        if not stat.S_ISDIR(st.st_mode) or canonical_candidate.is_symlink():
            continue
        if _path_is_noexec(canonical_candidate):
            continue
        valid_private = (
            _validate_private_dir_strict(canonical_candidate, reject_inheritable_mutation=True)
            and _validate_trusted_dir_chain(canonical_candidate)
        )
        if not valid_private:
            # Stop only when `_ensure_owned_private_staging_dir()` would actually
            # repair this owned directory in place (mode-only, trusted ACL). An
            # ACL-rejected root fails staging and falls through to the next root.
            if not is_shared_tmp_leaf and _owned_staging_dir_is_repairable(canonical_candidate):
                return None
            continue
        gen_bin = canonical_candidate / gen_name / binary_name
        verified_st = _verify_staged_avault_path_stat(
            gen_bin,
            expected_sha256=verified.sha256,
            expected_size=verified.size,
            expected_binary_name=binary_name,
        )
        if verified_st is not None:
            return {
                "binary": str(gen_bin),
                "dev": verified_st.st_dev,
                "ino": verified_st.st_ino,
                "size": verified_st.st_size,
                "mtime_ns": verified_st.st_mtime_ns,
            }
        # `_select_staging_root()` would pick this valid existing root, not a later fallback.
        return None
    return None


@contextmanager
def _staging_lock(stage_root: Path) -> Iterator[None]:
    lock_path = stage_root / ".stage.lock"
    with _STAGE_THREAD_LOCK:
        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_CLOEXEC", 0)
        if os.name != "nt":
            flags |= getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(lock_path, flags, 0o600)
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_EX)
            elif msvcrt is not None:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                if fcntl is not None:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_UN)
                    except OSError:
                        pass
                elif msvcrt is not None:
                    try:
                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                    except OSError:
                        pass
        finally:
            try:
                os.close(fd)
            except OSError:
                pass


def stage_windows_source_helper(launch: VerifiedAvaultLaunch, *, name: str, sha256: str) -> Path:
    """Publish just the image named and pinned by this verified Windows CLI.

    Never replace a staged image. The executable can outlive its launcher, and
    avault checks its full SHA-256 again with the image and its parents locked.
    """
    from core.private_fs import windows_security

    if (os.name != "nt" or not launch.target.startswith("windows-")
            or not re.fullmatch(r"[0-9a-f]{64}", sha256) or name != f"avault-op-{sha256[:12]}.exe"):
        raise AvaultStagingError("invalid Windows helper pin")
    directory = Path(launch.exec_dir)
    target = directory / name
    with _staging_lock(directory.parent):
        if not verify_staged_avault_path(launch.exec_path, expected_binary_name="avault.exe",
                                         expected_sha256=launch.sha256, expected_size=launch.size):
            raise AvaultStagingError("unverified Windows generation")
        try:
            target.lstat()
        except FileNotFoundError:
            if os.listdir(directory) != ["avault.exe"]:
                raise AvaultStagingError("different Windows helper present")
            source = Path(launch.resolved_source_path).with_name(name)
            info = source.lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
                    or not 0 < info.st_size <= 128 * 1024 * 1024):
                raise AvaultStagingError("invalid Windows helper file")
            fd, tmp = windows_security().create_private_temporary_file(directory.parent / name)
            try:
                with os.fdopen(fd, "w+b") as out, source.open("rb") as src:
                    if _stat_identity(os.fstat(src.fileno())) != _stat_identity(info):
                        raise AvaultStagingError("Windows helper changed before staging")
                    remaining = info.st_size
                    while remaining:
                        block = src.read(min(remaining, _HASH_CHUNK_BYTES))
                        if not block:
                            raise AvaultStagingError("truncated Windows helper")
                        out.write(block)
                        remaining -= len(block)
                    out.flush()
                    out.seek(0)
                    if src.read(1) or _hash_open_fd_bounded(fd, info.st_size) != sha256:
                        raise AvaultStagingError("Windows helper digest mismatch")
                    os.fsync(fd)
                tmp.chmod(stat.S_IREAD)
                os.rename(tmp, target)  # Fails if the destination exists on Windows.
            finally:
                if tmp.exists():
                    tmp.chmod(stat.S_IWRITE)
                    tmp.unlink()
        info = target.lstat()
        if not _windows_helper_layout(target, info) or _verify_private_executable_file_strict_stat(
            target, expected_sha256=sha256, expected_size=info.st_size, windows_helper=True,
        ) is None:
            raise AvaultStagingError("unverified Windows helper")
        return target


def _stage_verified_candidate_from_path(
    candidate_path: str,
    *,
    target: str,
    min_version: str | None = None,
) -> VerifiedAvaultLaunch:
    table = _load_digest_table()
    known_sizes = table.by_target_sizes.get(target)
    if not known_sizes:
        raise AvaultVerificationError(f"unsupported avault platform target: {target}")
    try:
        abs_source = os.path.abspath(os.fspath(Path(candidate_path).expanduser()))
        resolved_path = os.path.realpath(abs_source)
    except OSError as exc:
        raise AvaultVerificationError(f"avault candidate path unreadable: {exc}") from exc
    if not _candidate_is_executable(resolved_path, target):
        raise AvaultVerificationError("avault candidate is not executable")

    src_fd, pre_st = _open_readonly_regular_fd(resolved_path)
    try:
        if pre_st.st_size not in known_sizes:
            raise AvaultVerificationError("avault candidate size does not match any verified release")
        digest = _hash_open_fd_bounded(src_fd, pre_st.st_size)
        post_st = os.fstat(src_fd)
        if _stat_identity(post_st) != _stat_identity(pre_st):
            raise AvaultVerificationError("avault candidate changed during verification")
        match = table.by_target_digest.get(target, {}).get(digest)
        if match is None:
            raise AvaultVerificationError("avault binary digest does not match any verified release")
        version, expected_size = match
        if pre_st.st_size != expected_size:
            raise AvaultVerificationError("avault binary size mismatch")
        if min_version is not None and not version_at_least(version, min_version):
            raise AvaultVersionTooOldError(
                f"avault {version} is older than required {min_version}",
                actual_version=version,
                minimum_version=min_version,
            )

        resolved_stage_root = _select_staging_root()
        binary_name = avault_binary_name_for_target(target)
        gen_dir = resolved_stage_root / f"{version}-{digest[:16]}"
        gen_bin = gen_dir / binary_name

        with _staging_lock(resolved_stage_root):
            try:
                os.lstat(gen_dir)
                gen_exists = True
            except FileNotFoundError:
                gen_exists = False
            except OSError as exc:
                raise AvaultStagingError(f"failed to inspect staged generation {gen_dir}: {exc}") from exc

            if gen_exists:
                # Strict no-replace: never overwrite or repair an existing generation directory in place.
                if not verify_staged_avault_path(
                    gen_bin,
                    expected_sha256=digest,
                    expected_size=expected_size,
                    expected_binary_name=binary_name,
                ):
                    raise AvaultStagingError(
                        f"existing staged avault generation failed verification at {gen_dir}"
                    )
            else:
                tmp_dir = resolved_stage_root / f".staging-{secrets.token_hex(8)}"
                tmp_bin = tmp_dir / binary_name
                try:
                    if os.name == "nt":
                        ensure_private_directory(tmp_dir, repair=False)
                    else:
                        os.mkdir(tmp_dir, 0o700)
                    os.lseek(src_fd, 0, os.SEEK_SET)
                    out_flags = os.O_CREAT | os.O_EXCL | os.O_RDWR | getattr(os, "O_CLOEXEC", 0)
                    if os.name == "nt":
                        out_flags |= getattr(os, "O_BINARY", 0)
                    out_fd = os.open(tmp_bin, out_flags, 0o600)
                    try:
                        copy_hasher = hashlib.sha256()
                        remaining = expected_size
                        while remaining > 0:
                            chunk = os.read(src_fd, min(_HASH_CHUNK_BYTES, remaining))
                            if not chunk:
                                raise AvaultStagingError("avault source shrank while staging")
                            view = memoryview(chunk)
                            written = 0
                            while written < len(view):
                                written += os.write(out_fd, view[written:])
                            copy_hasher.update(chunk)
                            remaining -= len(chunk)
                        if os.read(src_fd, 1):
                            raise AvaultStagingError("avault source grew while staging")
                        if copy_hasher.hexdigest() != digest:
                            raise AvaultStagingError("avault source changed while copying to staging")
                        # Re-read and re-hash from the exact same open RW fd BEFORE publication.
                        os.lseek(out_fd, 0, os.SEEK_SET)
                        staged_digest = _hash_open_fd_bounded(out_fd, expected_size)
                        if staged_digest != digest:
                            raise AvaultStagingError("staged avault binary failed pre-publication digest check")
                        os.fsync(out_fd)
                    finally:
                        os.close(out_fd)

                    if os.name == "nt":
                        make_private_file(tmp_bin)
                        os.chmod(tmp_bin, stat.S_IREAD)
                    else:
                        os.chmod(tmp_bin, 0o500)
                        _clear_macos_quarantine(tmp_bin)
                    os.rename(tmp_dir, gen_dir)
                except Exception:
                    shutil.rmtree(tmp_dir, ignore_errors=True)
                    raise

                if not verify_staged_avault_path(
                    gen_bin,
                    expected_sha256=digest,
                    expected_size=expected_size,
                    expected_binary_name=binary_name,
                ):
                    raise AvaultStagingError(
                        f"newly published staged avault generation failed verification at {gen_dir}"
                    )

        return VerifiedAvaultLaunch(
            exec_path=str(gen_bin),
            exec_dir=str(gen_dir),
            source_path=abs_source,
            resolved_source_path=resolved_path,
            version=version,
            sha256=digest,
            size=expected_size,
            target=target,
        )
    finally:
        os.close(src_fd)


def prepare_verified_avault_launch(
    candidate_path: str | None = None,
    *,
    configured_path: str | None = None,
    path_env: str | None = None,
    min_version: str | None = None,
    target: str | None = None,
) -> VerifiedAvaultLaunch:
    """Verify and stage an ``avault`` executable for launch (never uses status cache).

    If ``candidate_path`` is supplied, verifies and stages that exact candidate
    (resolving bare names passively to concrete files first). Otherwise enumerates
    passive candidates from ``configured_path`` and ``PATH`` and selects the first
    genuine verified binary. Enforces ``min_version`` against the authenticated
    version of the exact binary staged for execution.
    """
    resolved_target = target or avault_platform_target()[0]
    if not resolved_target:
        raise AvaultVerificationError("avault is not supported on this platform")

    if candidate_path is not None:
        if _is_bare_command_name(candidate_path):
            candidates = iter_passive_avault_candidates(
                candidate_path,
                path_env=path_env,
                target=resolved_target,
            )
        else:
            candidates = [candidate_path]
    else:
        candidates = iter_passive_avault_candidates(
            configured_path,
            path_env=path_env,
            target=resolved_target,
        )

    too_old_error: AvaultVersionTooOldError | None = None
    staging_error: AvaultStagingError | None = None
    for candidate in candidates:
        try:
            return _stage_verified_candidate_from_path(
                candidate,
                target=resolved_target,
                min_version=min_version,
            )
        except AvaultVersionTooOldError as exc:
            if too_old_error is None:
                too_old_error = exc
            continue
        except AvaultStagingError as exc:
            staging_error = exc
            break
        except (AvaultVerificationError, OSError):
            continue

    if staging_error is not None:
        raise staging_error
    if too_old_error is not None:
        raise too_old_error
    raise AvaultVerificationError("no verified avault binary found")


def _windows_trusted_system_dirs() -> tuple[str, str]:
    """Return OS-derived ``(system32_dir, windows_dir)`` via Win32 kernel32 APIs."""
    if os.name != "nt":
        raise AvaultVerificationError("Windows system directory lookup is only valid on Windows")
    import ctypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetSystemDirectoryW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint]
    kernel32.GetSystemDirectoryW.restype = ctypes.c_uint
    kernel32.GetWindowsDirectoryW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint]
    kernel32.GetWindowsDirectoryW.restype = ctypes.c_uint

    def _call(func: Any) -> str:
        buf = ctypes.create_unicode_buffer(512)
        length = func(buf, len(buf))
        if length == 0:
            raise AvaultVerificationError("failed to resolve Windows system directory")
        if length >= len(buf):
            buf = ctypes.create_unicode_buffer(length + 1)
            length = func(buf, len(buf))
            if length == 0 or length >= len(buf):
                raise AvaultVerificationError("failed to resolve Windows system directory")
        value = buf.value
        if not value or not os.path.isabs(value) or not os.path.isdir(value):
            raise AvaultVerificationError("Windows system directory is invalid")
        return value

    return _call(kernel32.GetSystemDirectoryW), _call(kernel32.GetWindowsDirectoryW)


def _store_env_needs_anchoring(value: str, *, is_windows: bool) -> bool:
    if value == "":
        return True
    if is_windows:
        import ntpath

        drive, _ = ntpath.splitdrive(value)
        return not (ntpath.isabs(value) and bool(drive))
    return not os.path.isabs(value)


def _anchor_store_env_path(value: str, *, caller_cwd: str, is_windows: bool) -> str:
    """Anchor empty, relative, or Windows drive-relative ``AVAULT_HOME``/``HOME`` before changing subprocess cwd."""
    if value == "":
        return caller_cwd
    if is_windows:
        import ntpath

        drive, rest = ntpath.splitdrive(value)
        if ntpath.isabs(value) and bool(drive):
            return value
        if os.path is ntpath:
            # On Windows, os.path.abspath delegates to Win32 GetFullPathNameW, which
            # resolves drive-relative paths (e.g. "D:store") and root-relative "\\store".
            return os.path.abspath(value)
        if drive:
            cwd_drive, _ = ntpath.splitdrive(caller_cwd)
            if cwd_drive.upper() == drive.upper():
                return ntpath.normpath(ntpath.join(caller_cwd, rest))
            return ntpath.normpath(f"{drive}\\{rest}")
        if value.startswith(("\\", "/")):
            cwd_drive = ntpath.splitdrive(caller_cwd)[0] or "C:"
            return ntpath.normpath(f"{cwd_drive}{value}")
        return ntpath.normpath(ntpath.join(caller_cwd, value))
    if os.path.isabs(value):
        return value
    return os.path.join(caller_cwd, value)


def build_avault_subprocess_env(
    *,
    base_env: Mapping[str, str] | None = None,
    deliver_run: bool = False,
) -> dict[str, str]:
    """Build a loader-isolated subprocess environment for ``avault``.

    Strips dynamic-linker and shell-startup override variables on EVERY launch
    (including ``deliver run``) and never prepends the helper's directory to
    ``PATH``. On Windows, non-``deliver run`` launches restrict ``PATH``,
    ``SystemRoot``, and ``WINDIR`` to OS-derived trusted system directories.
    """
    source = os.environ if base_env is None else base_env
    cleaned: dict[str, str] = {}
    is_windows = os.name == "nt"
    caller_cwd: str | None = None
    for key, value in source.items():
        upper = key.upper()
        if upper in _POSIX_STRIPPED_ENV_EXACT or upper.startswith(("LD_", "DYLD_")):
            continue
        if is_windows and upper in {"AVAULT_OP_LIFETIME", "AVAULT_SOURCE_REQUEST", "AVAULT_SOURCE_RESULT"}:
            # Only the source launcher may supply a control handle it just created.
            continue
        if upper in {"AVAULT_HOME", "HOME"} and _store_env_needs_anchoring(value, is_windows=is_windows):
            # Anchor empty, relative, or Windows drive-relative AVAULT_HOME / HOME
            # against the caller's cwd BEFORE spawning in launch.exec_dir so avault
            # never resolves relative store paths inside the immutable staged directory.
            if caller_cwd is None:
                caller_cwd = os.getcwd()
            cleaned[key] = _anchor_store_env_path(value, caller_cwd=caller_cwd, is_windows=is_windows)
            continue
        cleaned[key] = value

    if os.name == "nt" and not deliver_run:
        system_dir, windows_dir = _windows_trusted_system_dirs()
        for existing in list(cleaned):
            if existing.upper() in {"PATH", "SYSTEMROOT", "WINDIR"}:
                del cleaned[existing]
        cleaned["PATH"] = system_dir
        cleaned["SystemRoot"] = windows_dir
        cleaned["WINDIR"] = windows_dir
    return cleaned


# ---------------------------------------------------------------------------
# Trusted OS directory helpers for fallback staging roots
# ---------------------------------------------------------------------------


def _is_trusted_linux_run_user_dir(path: Path, uid: int) -> bool:
    try:
        st = path.lstat()
    except OSError:
        return False
    if not stat.S_ISDIR(st.st_mode) or path.is_symlink():
        return False
    return st.st_uid == uid and (stat.S_IMODE(st.st_mode) & 0o077) == 0


def _is_trusted_sticky_tmp(path: Path) -> bool:
    try:
        st = path.lstat()
    except OSError:
        return False
    if not stat.S_ISDIR(st.st_mode) or path.is_symlink():
        return False
    return st.st_uid == 0 and bool(st.st_mode & stat.S_ISVTX)

