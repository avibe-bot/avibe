"""The canonical private Runtime ZIP and installed-tree hash format."""

import hashlib
import os
import stat
import zipfile
from pathlib import Path


COPY_CHUNK = 1024 * 1024
FIXED_ZIP_TIME = (2020, 1, 1, 0, 0, 0)
TREE_HASH_DOMAIN = b"avibe-runtime-tree-v1\0"


def create_runtime_zip(payload: Path, archive: Path) -> tuple[int, int, str]:
    unpacked_size = 0
    entry_count = 0
    tree_hasher = hashlib.sha256(TREE_HASH_DOMAIN)
    files = [
        (path.relative_to(payload).as_posix(), path)
        for path in payload.rglob("*")
        if path.is_file()
    ]
    files.sort(key=lambda item: item[0])
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9, allowZip64=True) as output:
        for relative, path in files:
            relative_bytes = relative.encode("utf-8")
            file_size = path.stat().st_size
            tree_hasher.update(len(relative_bytes).to_bytes(8, "big"))
            tree_hasher.update(relative_bytes)
            tree_hasher.update(file_size.to_bytes(8, "big"))
            mode = 0o755 if os.access(path, os.X_OK) else 0o644
            info = zipfile.ZipInfo(relative, FIXED_ZIP_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = (stat.S_IFREG | mode) << 16
            with path.open("rb") as source, output.open(info, "w", force_zip64=True) as destination:
                for chunk in iter(lambda: source.read(COPY_CHUNK), b""):
                    tree_hasher.update(chunk)
                    destination.write(chunk)
            unpacked_size += file_size
            entry_count += 1
    return unpacked_size, entry_count, tree_hasher.hexdigest()
