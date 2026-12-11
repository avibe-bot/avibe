"""Recognize released Bot directories lexically, without opening an old home."""
from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from unicodedata import normalize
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
    def key(parts):
        return tuple(normalize("NFC", p.casefold()) for p in parts)

    return type(path) is type(home) and key(path.parts[:len(home.parts)]) == key(home.parts)


def former_home_parts(stored: str, homes: tuple[str, ...]) -> tuple[str, ...]:
    """Absolute components outside every spelling of the present home, or no match."""
    path = _absolute(stored)
    if not homes or path is None:
        return ()
    for spelling in homes:
        home = _absolute(spelling)
        if home is None or _inside(path, home):
            return ()
        # A forward-slash UNC can also spell a POSIX path with redundant leading slashes.
        if stored.startswith("//") and _inside(PurePosixPath("/" + stored.lstrip("/")), home):
            return ()
    return path.parts


def under_former_home(stored: str, tail: tuple[str, str], homes: tuple[str, ...]) -> bool:
    """A foreign root and the exact case-sensitive tail the creator writes."""
    return former_home_parts(stored, homes)[-2:] == tail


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


@dataclass(frozen=True)
class BotSessionLocation:
    handle: str
    workdir: str
    legacy_main: str
    homes: tuple[str, ...]  # Empty means relocating this directory is not allowed.


@dataclass(frozen=True)
class BotSessionHome:
    home: Path
    spellings: tuple[str, ...]

    @classmethod
    def capture(cls) -> BotSessionHome:
        home = paths.get_vibe_remote_dir()
        return cls(home, () if is_redirected(home / "bots") else current_home_spellings(home))

    def location(self, handle: str) -> BotSessionLocation:
        directory = self.home / "bots" / handle
        homes = self.spellings if self.spellings and not is_redirected(directory) else ()
        return BotSessionLocation(handle, str(directory), str(self.home / "main" / "owner"), homes)
