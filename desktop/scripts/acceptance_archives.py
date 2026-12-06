"""Read the two bounded archive formats produced by acceptance packaging.

Treat members as data, never as instructions to extract metadata or links.
The destination belongs exclusively to this process and must not yet exist.
"""

from __future__ import annotations

import os
import stat
import struct
import tarfile
import zipfile
from pathlib import Path
from typing import BinaryIO


class AdmissionError(ValueError):
    pass


# Runtime host caps (private_runtime.rs). Leave room in the app TAR for the shell.
MAX_ZIP = 1 << 30
MAX_BYTES = 2 << 30
MAX_ENTRIES = 200_000
MAX_DIRECTORY = 32 << 20  # Bound central-directory allocation before ZipFile parses it.
BLOCK = 1 << 20


class Tree:
    def __init__(self, root: Path):
        root.mkdir(mode=0o700)
        self.root = root
        self.names: set[str] = set()
        self.spellings: dict[str, str] = {}
        self.total = 0

    def member(self, name: str, directory: bool, mode: int, size: int) -> Path:
        parts = name.split("/")
        if (not name.isascii() or not name.isprintable() or len(name) > 1024 or len(parts) > 48 or "\\" in name or ":" in name
                or any(p in {"", ".", "..", "..namedfork"} or p.startswith("._") for p in parts)):
            raise AdmissionError("unsafe archive path")
        if mode & 0o7000:
            raise AdmissionError("special permission bits (setuid/setgid/sticky)")
        if name in self.names:
            raise AdmissionError("duplicate archive path")
        self.names.add(name)
        self.total += size
        if size < 0 or (directory and size) or self.total > MAX_BYTES:
            raise AdmissionError("archive size limit or invalid member size")
        for n in range(1, len(parts) + 1):
            prefix = "/".join(parts[:n])
            key = prefix.casefold()
            if self.spellings.setdefault(key, prefix) != prefix:
                raise AdmissionError("case or Unicode collision in archive path")
        if len(self.spellings) > MAX_ENTRIES:
            raise AdmissionError("archive entry count limit")
        path = self.root.joinpath(*parts)
        path.parent.mkdir(parents=True, exist_ok=True)
        if directory:
            path.mkdir(mode=0o755, exist_ok=True)
        return path


def copy_member(source: BinaryIO, dest: Path, size: int, mode: int) -> None:
    # Only new, single-linked regular files are created. Neither xattrs (including
    # resource forks) nor ownership, ACLs, privileged or writable group modes transfer.
    with dest.open("xb") as out:
        while size:
            chunk = source.read(min(size, BLOCK))
            if not chunk:
                raise AdmissionError("truncated archive member")
            out.write(chunk)
            size -= len(chunk)
    dest.chmod(0o755 if mode & 0o111 else 0o644)


def read_app_tar(archive: Path, dest: Path) -> None:
    if archive.stat().st_size > MAX_BYTES:
        raise AdmissionError("app tar size limit")
    tree = Tree(dest)
    # The unsigned producer writes uncompressed POSIX ustar, with no PAX, GNU
    # longname or sparse headers. Handle each physical header before its payload.
    with archive.open("rb") as stream:
        while True:
            header = stream.read(512)
            if header == bytes(512):
                if stream.read(512) != bytes(512) or any(any(c) for c in iter(lambda: stream.read(BLOCK), b"")):
                    raise AdmissionError("invalid tar trailer")
                return
            if len(header) != 512 or header[257:263] != b"ustar\0":
                raise AdmissionError("expected uncompressed ustar header")
            item = tarfile.TarInfo.frombuf(header, "utf-8", "strict")
            directory = item.type == tarfile.DIRTYPE
            if (not directory and item.type not in (tarfile.REGTYPE, tarfile.AREGTYPE)) or item.linkname:
                raise AdmissionError("tar links, special files and extended headers not allowed")
            if item.name.split("/", 1)[0] != "Avibe.app":
                raise AdmissionError("tar member outside Avibe.app")
            path = tree.member(item.name, directory, item.mode, item.size)
            if not directory:
                copy_member(stream, path, item.size, item.mode)
                if any(stream.read(-item.size % 512)):
                    raise AdmissionError("invalid tar padding")


def read_runtime_zip(archive: Path, dest: Path) -> None:
    size = archive.stat().st_size
    if not 22 <= size <= MAX_ZIP:
        raise AdmissionError("runtime zip size limit")
    # No archive comment, split disks, prefixed data or ZIP64 central directory.
    # The real writer uses ZIP64 *local sizes*, not ZIP64 EOCD, at this scale.
    # Check actual directory bytes too: do not trust the EOCD's entry count.
    with archive.open("rb") as stream:
        stream.seek(-22, os.SEEK_END)
        magic, disk, start, local, count, length, offset, comment = struct.unpack("<4s4H2IH", stream.read(22))
        if (magic != b"PK\x05\x06" or disk or start or comment or count != local or not 0 < count < 65535
                or count > MAX_ENTRIES or length > MAX_DIRECTORY or offset + length + 22 != size):
            raise AdmissionError("invalid or oversized zip directory")
        stream.seek(offset)
        for _ in range(count):
            record = stream.read(46)
            if len(record) != 46 or record[:4] != b"PK\x01\x02":
                raise AdmissionError("invalid zip directory entry count")
            stream.seek(sum(struct.unpack_from("<3H", record, 28)), os.SEEK_CUR)
        if stream.tell() != size - 22:
            raise AdmissionError("invalid zip directory length or count")
    tree = Tree(dest)
    with zipfile.ZipFile(archive) as source:
        if len(source.infolist()) != count or min(i.header_offset for i in source.infolist()) != 0:
            raise AdmissionError("invalid zip directory or prefix")
        for item in source.infolist():
            directory = item.is_dir()
            mode = item.external_attr >> 16
            if (item.orig_filename != item.filename or item.flag_bits & ~0x800 or item.comment or item.extra
                    or item.compress_type not in (zipfile.ZIP_DEFLATED, zipfile.ZIP_STORED)
                    or stat.S_IFMT(mode) != (stat.S_IFDIR if directory else stat.S_IFREG)):
                raise AdmissionError("zip links, special files or unexpected metadata not allowed")
            path = tree.member(item.filename.removesuffix("/"), directory, mode, item.file_size)
            with source.open(item) as data:
                if not directory:
                    copy_member(data, path, item.file_size, mode)
                if data.read(1):
                    raise AdmissionError("unexpected zip member data")
