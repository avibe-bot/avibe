"""Bounded generation cache for the local log viewer, including exact source badges."""

from __future__ import annotations

import os
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from typing import BinaryIO

_TAIL = 512 * 1024  # Fits a typical 2,000-line LogsPanel request.
_MAX_FILES = 18
_PROBE = 64


@dataclass(frozen=True)
class _Generation:
    size: int
    mtime_ns: int
    breaks: int
    prefix: bytes
    tail: bytes

    @property
    def total(self) -> int:
        return self.breaks + int(bool(self.tail) and self.tail[-1:] not in (b"\r", b"\n"))


_cache: OrderedDict[tuple[int, int], _Generation] = OrderedDict()
_lock = Lock()


def _appended(stream: BinaryIO, old: _Generation, info: os.stat_result) -> bool:
    if old.size >= info.st_size or old.mtime_ns > info.st_mtime_ns:
        return False
    # A copy-truncate may have regrown past the old EOF between polls. Check
    # both ends of the old prefix without rereading the body.
    if stream.read(len(old.prefix)) != old.prefix:
        return False
    suffix = old.tail[-_PROBE:]
    stream.seek(old.size - len(suffix))
    return stream.read(len(suffix)) == suffix


def _breaks(data: bytes) -> int:
    return data.count(b"\n") + data.count(b"\r") - data.count(b"\r\n")


def _scan(stream: BinaryIO, info: os.stat_result, old: _Generation | None) -> _Generation:
    if old and _appended(stream, old, info):
        breaks, prefix, tail = old.breaks, old.prefix, old.tail
        offset = old.size
    else:
        breaks, prefix, tail, offset = 0, b"", b"", 0
    stream.seek(offset)
    while offset < info.st_size:
        chunk = stream.read(min(_TAIL, info.st_size - offset))
        if not chunk:
            raise OSError("log truncated during read")
        # TextIOWrapper's universal newlines, including CRLF split across
        # chunks or polls. Keep bytes, not decoded text: UTF-8 can split too.
        breaks += _breaks(chunk)
        if tail.endswith(b"\r") and chunk.startswith(b"\n"):
            breaks -= 1
        if len(prefix) < _PROBE:
            prefix += chunk[:_PROBE - len(prefix)]
        tail = (tail + chunk)[-_TAIL:]
        offset += len(chunk)
    return _Generation(offset, info.st_mtime_ns, breaks, prefix, tail)


def _lines(path: Path, info: os.stat_result, gen: _Generation, limit: int) -> list[str]:
    if not limit:
        return []
    # If an unusually large request or line exceeds the resident tail, read
    # backwards only to its start. One extra break discards any partial line.
    data = gen.tail
    offset = gen.size - len(data)
    breaks = _breaks(data)
    if offset and breaks <= limit:
        chunks = [data]
        with path.open("rb", buffering=0) as stream:
            opened = os.fstat(stream.fileno())
            if not os.path.samestat(info, opened) or (opened.st_size, opened.st_mtime_ns) != (gen.size, gen.mtime_ns):
                raise OSError("log changed during tail read")
            while offset and breaks <= limit:
                size = min(offset, _TAIL)
                offset -= size
                stream.seek(offset)
                chunk = stream.read(size)
                if len(chunk) != size:
                    raise OSError("short log read")
                breaks += _breaks(chunk)
                if chunk.endswith(b"\r") and chunks[-1].startswith(b"\n"):
                    breaks -= 1
                chunks.append(chunk)
        data = b"".join(reversed(chunks))
    # bytes.splitlines handles exactly CR, LF and CRLF, not Unicode separators.
    return [line.decode("utf-8", errors="replace") for line in data.splitlines()[-limit:]]


def read_log_tail(path: Path, limit: int) -> tuple[list[str], int, int]:
    """Return newline-stripped tail, total and sort timestamp. Zero limit is count-only."""
    with _lock:
        info = path.stat()
        key = (info.st_dev, info.st_ino)
        gen = _cache.get(key)
        if gen is None or (gen.size, gen.mtime_ns) != (info.st_size, info.st_mtime_ns):
            with path.open("rb", buffering=0) as stream:
                # Rotation can race the path stat. Only cache the opened file.
                info = os.fstat(stream.fileno())
                key = (info.st_dev, info.st_ino)
                gen = _scan(stream, info, _cache.get(key))
                end = os.fstat(stream.fileno())
                if (end.st_size, end.st_mtime_ns) == (gen.size, gen.mtime_ns):
                    _cache[key] = gen
                    if len(_cache) > _MAX_FILES:
                        _cache.popitem(last=False)
        if key in _cache:
            _cache.move_to_end(key)
    return _lines(path, info, gen, limit), gen.total, gen.mtime_ns
