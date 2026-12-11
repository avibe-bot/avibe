"""Pre-execution verification, immutable staging, and launch receipts for ``avault``.

Verification against the code-owned digest table (``core/data/avault_verified_binaries.json``)
is the invariant: no ``avault`` candidate is executed before its bytes are verified against
the shipped digests, and launches run from a private, verified, version-and-digest generation
directory rather than directly from a mutable external pathname.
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


class AvaultReceiptStorageUnavailableError(AvaultVerificationError):
    """The independent OS-runtime receipt store could not be validated or accessed."""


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


def lookup_verified_avault_version(target: str, sha256: str) -> str | None:
    """Return the code-authenticated release version for ``(target, sha256)``, or ``None``."""
    if not target or not isinstance(sha256, str) or len(sha256) != 64:
        return None
    entry = _load_digest_table().by_target_digest.get(target, {}).get(sha256.lower())
    return entry[0] if entry is not None else None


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
    isolated per entry and skipped cleanly. When an explicit configured path
    fails verification, Avibe's managed ``~/.local/bin`` directory is checked
    before ambient ``PATH``.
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


def _clear_macos_quarantine(path: Path) -> None:
    if sys.platform != "darwin":
        return
    try:
        os.removexattr(path, "com.apple.quarantine")
    except (AttributeError, FileNotFoundError, OSError):
        pass


def _path_is_noexec(path: Path) -> bool:
    if os.name == "nt" or not hasattr(os, "statvfs"):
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


def _validate_private_dir_strict(path: Path) -> bool:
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
    return st.st_uid == os.getuid() and stat.S_IMODE(st.st_mode) == 0o700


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
        return True
    except (OSError, ValueError):
        return False


def _validate_private_executable_file_strict(path: Path, *, expected_sha256: str, expected_size: int) -> bool:
    try:
        st_l = path.lstat()
    except OSError:
        return False
    if not stat.S_ISREG(st_l.st_mode) or path.is_symlink():
        return False
    if os.name != "nt":
        if st_l.st_uid != os.getuid() or stat.S_IMODE(st_l.st_mode) != 0o500:
            return False
    try:
        fd, pre_st = _open_readonly_regular_fd(str(path))
    except (OSError, AvaultVerificationError):
        return False
    try:
        if os.name == "nt":
            if not is_private(path, pre_st.st_mode, fd=fd):
                return False
            if bool(pre_st.st_mode & stat.S_IWRITE):
                return False
        else:
            if pre_st.st_uid != os.getuid() or stat.S_IMODE(pre_st.st_mode) != 0o500:
                return False
        if pre_st.st_size != expected_size:
            return False
        digest = _hash_open_fd_bounded(fd, expected_size)
        post_st = os.fstat(fd)
        if _stat_identity(post_st) != _stat_identity(pre_st):
            return False
        return digest == expected_sha256
    except (OSError, AvaultVerificationError):
        return False
    finally:
        os.close(fd)


def verify_staged_avault_path(
    exec_path: str | Path,
    *,
    expected_sha256: str,
    expected_size: int,
    expected_binary_name: str,
) -> bool:
    """Verify an already-staged generation directory, its full ancestor chain, and its sole binary file."""
    bin_path = Path(exec_path)
    gen_dir = bin_path.parent
    if bin_path.name != expected_binary_name:
        return False
    if not _validate_private_dir_strict(gen_dir) or not _validate_trusted_dir_chain(gen_dir):
        return False
    try:
        entries = os.listdir(gen_dir)
    except OSError:
        return False
    if entries != [expected_binary_name]:
        return False
    return _validate_private_executable_file_strict(
        bin_path,
        expected_sha256=expected_sha256,
        expected_size=expected_size,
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


def _select_staging_root(explicit_stage_root: Path | None = None) -> Path:
    if explicit_stage_root is not None:
        candidate = explicit_stage_root
        try:
            ensure_private_directory(candidate, repair=True)
        except (OSError, PrivatePathError) as exc:
            raise AvaultStagingError(f"staging directory unavailable at {candidate}: {exc}") from exc
        if (
            _path_is_noexec(candidate)
            or not _validate_private_dir_strict(candidate)
            or not _validate_trusted_dir_chain(candidate)
        ):
            raise AvaultStagingError(f"staging directory is not executable, private, or safely anchored: {candidate}")
        return candidate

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
        try:
            ensure_private_directory(candidate, repair=True)
        except (OSError, PrivatePathError) as exc:
            last_error = str(exc)
            continue
        if anchor is not None and _has_symlink_component_below(anchor, candidate):
            last_error = f"untrusted symlink along staging path {candidate}"
            continue
        if _path_is_noexec(candidate):
            last_error = f"staging filesystem is mounted noexec at {candidate}"
            continue
        if not _validate_private_dir_strict(candidate) or not _validate_trusted_dir_chain(candidate):
            last_error = f"staging directory permissions or ancestor chain invalid at {candidate}"
            continue
        return candidate
    raise AvaultStagingError(last_error)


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


def _stage_verified_candidate_from_path(
    candidate_path: str,
    *,
    target: str,
    min_version: str | None = None,
    stage_root: Path | None = None,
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

        resolved_stage_root = _select_staging_root(stage_root)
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
    stage_root: Path | None = None,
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
                stage_root=stage_root,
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
    for key, value in source.items():
        upper = key.upper()
        if upper in _POSIX_STRIPPED_ENV_EXACT or upper.startswith("DYLD_"):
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
# Authoritative OS-runtime launch receipts OUTSIDE <avibe_home>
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


def _inspect_receipt_root_candidates(physical_home: Path) -> tuple[list[tuple[Path, Path]], list[str]]:
    """Return ``(valid_candidates, storage_errors)`` for OS-owned receipt roots outside ``physical_home``.

    Completely ignores ``TMPDIR`` and ``XDG_RUNTIME_DIR`` so controller, Web,
    and CLI processes with different environments always agree on the same
    independent OS-owned receipt namespace. Preserves errors for inaccessible,
    symlinked, or untrusted OS roots rather than silently dropping them into a
    false confirmed-absent outcome.
    """
    if os.name == "nt":
        return [], []
    raw_candidates: list[tuple[Path, Path]] = []
    errors: list[str] = []
    if sys.platform == "darwin":
        darwin_tmp = _darwin_user_temp_dir()
        if darwin_tmp is None:
            errors.append("macOS user temp directory unavailable")
        else:
            raw_candidates.append((darwin_tmp / "avibe-avault-receipts", darwin_tmp))
    elif sys.platform.startswith("linux"):
        uid = os.getuid()
        run_user = Path(f"/run/user/{uid}")
        try:
            run_user.lstat()
        except FileNotFoundError:
            pass
        except OSError as exc:
            errors.append(f"could not inspect {run_user}: {exc}")
        else:
            if _is_trusted_linux_run_user_dir(run_user, uid) and _validate_trusted_dir_chain(run_user):
                raw_candidates.append((run_user / "avibe-avault-receipts", run_user))
            else:
                errors.append(f"untrusted Linux runtime directory {run_user}")
        tmp_root = Path("/tmp")
        if _is_trusted_sticky_tmp(tmp_root) and _validate_trusted_dir_chain(tmp_root):
            raw_candidates.append((tmp_root / f"avibe-avault-receipts-{uid}", tmp_root))
        else:
            errors.append("untrusted /tmp receipt root")
    else:
        uid = os.getuid()
        tmp_root = Path("/tmp")
        if _is_trusted_sticky_tmp(tmp_root) and _validate_trusted_dir_chain(tmp_root):
            raw_candidates.append((tmp_root / f"avibe-avault-receipts-{uid}", tmp_root))
        else:
            errors.append("untrusted /tmp receipt root")

    valid: list[tuple[Path, Path]] = []
    for root, parent in raw_candidates:
        if _is_same_or_descendant(root, physical_home) or _is_same_or_descendant(physical_home, root):
            errors.append(f"receipt root {root} overlaps Avibe home {physical_home}")
            continue
        if _has_symlink_component_below(parent, root):
            errors.append(f"untrusted symlink at receipt root {root}")
            continue
        valid.append((root, parent))
    return valid, errors


def _receipt_root_candidates(physical_home: Path) -> list[tuple[Path, Path]]:
    valid, _errors = _inspect_receipt_root_candidates(physical_home)
    return valid


def _ensure_receipt_dir(root: Path, parent: Path, *, create: bool) -> Path | None:
    if _has_symlink_component_below(parent, root):
        raise AvaultReceiptStorageUnavailableError(f"untrusted symlink at receipt dir {root}")
    try:
        st = root.lstat()
    except FileNotFoundError:
        if not create:
            return None
        try:
            os.mkdir(root, 0o700)
        except FileExistsError:
            st = root.lstat()
        except OSError as exc:
            raise AvaultReceiptStorageUnavailableError(f"could not create receipt dir {root}: {exc}") from exc
        else:
            st = root.lstat()
    except OSError as exc:
        raise AvaultReceiptStorageUnavailableError(f"could not inspect receipt dir {root}: {exc}") from exc

    if not stat.S_ISDIR(st.st_mode) or root.is_symlink():
        raise AvaultReceiptStorageUnavailableError(f"receipt dir is not a real directory: {root}")
    if st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) != 0o700:
        raise AvaultReceiptStorageUnavailableError(f"receipt dir has unsafe owner or mode: {root}")
    return root


def _receipt_filename(canonical_socket_path: str) -> str:
    digest = hashlib.sha256(canonical_socket_path.encode("utf-8")).hexdigest()[:32]
    return f"{digest}.json"


def _canonical_socket_path_str(socket_path: Path) -> str:
    parent = os.path.realpath(str(socket_path.parent))
    return os.path.join(parent, socket_path.name)


def write_agent_launch_receipt(
    *,
    home_dir: Path,
    socket_path: Path,
    pid: int,
    start_token: str,
    exec_path: str,
    sha256: str,
    target: str,
    store_args: list[str],
    fingerprint: str,
) -> Path:
    """Publish an authoritative OS-runtime launch receipt outside ``home_dir``."""
    physical_home = Path(os.path.realpath(str(home_dir)))
    canonical_socket = _canonical_socket_path_str(socket_path)
    candidates = _receipt_root_candidates(physical_home)
    if not candidates:
        raise AvaultReceiptStorageUnavailableError("no valid OS-runtime receipt store available")

    preferred_root, preferred_parent = candidates[0]
    receipt_dir = _ensure_receipt_dir(preferred_root, preferred_parent, create=True)
    assert receipt_dir is not None
    filename = _receipt_filename(canonical_socket)
    dest = receipt_dir / filename
    tmp = receipt_dir / f".{filename}.{secrets.token_hex(6)}.tmp"
    payload = {
        "schema": 2,
        "home_id": str(physical_home),
        "socket_path": canonical_socket,
        "pid": pid,
        "start_token": start_token,
        "exec_path": exec_path,
        "sha256": sha256,
        "target": target,
        "store_args": list(store_args),
        "fingerprint": fingerprint,
    }
    encoded = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(tmp, flags, 0o600)
        try:
            view = memoryview(encoded)
            written = 0
            while written < len(view):
                written += os.write(fd, view[written:])
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, dest)
    except OSError as exc:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise AvaultReceiptStorageUnavailableError(f"failed to publish agent receipt: {exc}") from exc

    # Remove any superseded receipt for the same socket in secondary Linux fallback roots.
    for other_root, other_parent in candidates[1:]:
        try:
            other_dir = _ensure_receipt_dir(other_root, other_parent, create=False)
            if other_dir is not None:
                (other_dir / filename).unlink(missing_ok=True)
        except (OSError, AvaultReceiptStorageUnavailableError):
            pass
    return dest


def read_agent_launch_receipt(
    *,
    home_dir: Path,
    socket_path: Path,
) -> dict[str, Any] | None:
    """Read an authoritative OS-runtime launch receipt for ``socket_path``.

    Checks all independently validated OS-runtime roots (e.g. both
    ``/run/user/<uid>`` and ``/tmp`` on Linux so a live daemon started before
    ``/run/user/<uid>`` appeared keeps its receipt). Raises
    :class:`AvaultReceiptStorageUnavailableError` if any designated receipt root
    was inaccessible/untrusted and no valid receipt was found, preserving
    uncertainty rather than falsely claiming confirmed absence.
    """
    physical_home = Path(os.path.realpath(str(home_dir)))
    canonical_socket = _canonical_socket_path_str(socket_path)
    candidates, root_errors = _inspect_receipt_root_candidates(physical_home)
    if not candidates:
        detail = "; ".join(root_errors) if root_errors else "no valid OS-runtime receipt store available"
        raise AvaultReceiptStorageUnavailableError(detail)

    filename = _receipt_filename(canonical_socket)
    validated_any = False
    last_storage_error: AvaultReceiptStorageUnavailableError | None = (
        AvaultReceiptStorageUnavailableError("; ".join(root_errors)) if root_errors else None
    )
    for root, parent in candidates:
        try:
            receipt_dir = _ensure_receipt_dir(root, parent, create=False)
        except AvaultReceiptStorageUnavailableError as exc:
            last_storage_error = exc
            continue
        validated_any = True
        if receipt_dir is None:
            continue
        receipt_path = receipt_dir / filename
        flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        try:
            fd = os.open(receipt_path, flags)
        except FileNotFoundError:
            continue
        except OSError as exc:
            last_storage_error = AvaultReceiptStorageUnavailableError(
                f"failed to open agent receipt {receipt_path}: {exc}"
            )
            continue
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                continue
            if st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) != 0o600:
                continue
            if st.st_size <= 0 or st.st_size > 16 * 1024:
                continue
            raw = os.read(fd, 16 * 1024 + 1)
            if len(raw) > 16 * 1024:
                continue
        finally:
            os.close(fd)
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            continue
        if not isinstance(parsed, dict):
            continue
        return parsed

    if last_storage_error is not None:
        raise last_storage_error
    if not validated_any:
        raise AvaultReceiptStorageUnavailableError("no valid OS-runtime receipt store available")
    return None


def clear_agent_launch_receipt(*, home_dir: Path, socket_path: Path) -> None:
    """Remove any OS-runtime launch receipt for ``socket_path`` across validated roots."""
    physical_home = Path(os.path.realpath(str(home_dir)))
    canonical_socket = _canonical_socket_path_str(socket_path)
    filename = _receipt_filename(canonical_socket)
    for root, parent in _receipt_root_candidates(physical_home):
        try:
            receipt_dir = _ensure_receipt_dir(root, parent, create=False)
        except AvaultReceiptStorageUnavailableError:
            continue
        if receipt_dir is None:
            continue
        try:
            (receipt_dir / filename).unlink(missing_ok=True)
        except OSError:
            pass
