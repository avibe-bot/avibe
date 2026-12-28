"""Read local attachments without giving a transport the original filesystem path."""
from __future__ import annotations

import errno
import io
import os
import tempfile
from pathlib import Path
from typing import BinaryIO


def open_attachment(path: Path) -> BinaryIO:
    """Worker only. Check the database boundary and the actual descriptor's kind."""
    from core.agent_core.tools.paths import open_regular

    return os.fdopen(open_regular(str(path)), 'rb')


async def _read(path: Path, *, stream: bool, max_bytes: int | None = None):
    from core.agent_core.tools.paths import folder_steps

    def chunks():
        # On Windows TemporaryFile is a deleting wrapper, not an IOBase. Keep
        # that owner inside the actual binary stream Discord and aiohttp need.
        copy = io.BufferedRandom(tempfile.TemporaryFile(buffering=0)) if stream else io.BytesIO()
        try:
            with open_attachment(path) as source:
                if max_bytes is not None and os.fstat(source.fileno()).st_size > max_bytes:
                    raise OSError(errno.EFBIG, os.strerror(errno.EFBIG))
                while chunk := source.read(1024 * 1024):
                    if max_bytes is not None and copy.tell() + len(chunk) > max_bytes:
                        raise OSError(errno.EFBIG, os.strerror(errno.EFBIG))
                    copy.write(chunk)
                    if len(chunk) == 1024 * 1024:
                        yield  # The same descriptor, a fresh folder slot for the next chunk.
            if not stream:
                return copy.getvalue()
            copy.seek(0)
            return copy
        except BaseException:
            copy.close()
            raise

    return await folder_steps(str(path.parent), chunks(), abandon=(lambda f: f.close()) if stream else None)


async def attachment_bytes(path: str | Path, *, max_bytes: int | None = None) -> bytes:
    return await _read(Path(path), stream=False, max_bytes=max_bytes)


async def attachment_stream(path: str | Path, *, max_bytes: int | None = None) -> BinaryIO:
    """A private, seekable copy. The caller closes it after the upload."""
    return await _read(Path(path), stream=True, max_bytes=max_bytes)
