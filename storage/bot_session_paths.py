"""Recognize released Bot directories lexically, without opening an old home."""
from __future__ import annotations

import os
import stat
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath

from config import paths


def _absolute(value: str) -> PurePath | None:
    windows = PureWindowsPath(value)
    if windows.is_absolute():
        normalized = value.replace("\\", "/")
        if (normalized.startswith(("//?/", "//./"))
                or any(part.endswith((".", " ")) or ":" in part for part in windows.parts[1:])):
            return None
        path = windows
    else:
        normalized = value
        path = PurePosixPath(value)
    if not path.is_absolute() or "\x00" in value or any(p in {".", ".."} for p in normalized.split("/")):
        return None
    return path


def _inside(path: PurePath, home: PurePath) -> bool:
    # Conservative on case-insensitive volumes (including POSIX mount points).
    return type(path) is type(home) and tuple(p.casefold() for p in path.parts[:len(home.parts)]) == tuple(
        p.casefold() for p in home.parts
    )


def under_former_home(stored: str, tail: tuple[str, str], homes: tuple[str, ...]) -> bool:
    """A foreign root and the exact case-sensitive tail the creator writes."""
    path = _absolute(stored)
    if path is None or path.parts[-2:] != tail:
        return False
    for spelling in homes:
        home = _absolute(spelling)
        if home is None:
            continue
        if _inside(path, home):
            return False
        # A forward-slash UNC can also spell a POSIX path with redundant leading slashes.
        if stored.startswith("//") and _inside(PurePosixPath("/" + stored.lstrip("/")), home):
            return False
    return True


def is_redirected(directory: Path) -> bool:
    """Inspect only the current child itself, not a symlink or junction's target."""
    try:
        info = directory.lstat()
    except FileNotFoundError:
        return False
    except OSError:
        return True  # Cannot establish a safe destination; leave the original mismatch alone.
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def current_home_spellings(home: Path) -> tuple[str, ...]:
    # Only the current trust anchor may be resolved. Explicit AVIBE_HOME is already
    # resolved by config.paths; its lexical spelling must not look foreign either.
    configured = os.environ.get(paths.AVIBE_HOME_ENV)
    return (str(home), str(paths.physical_home(home)),
            os.path.abspath(os.path.expanduser(configured)) if configured else str(home))
