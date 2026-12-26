"""Read local attachments without giving a transport the original filesystem path."""
from __future__ import annotations

import asyncio
import os
import tempfile
from pathlib import Path
from typing import BinaryIO


def open_attachment(path: Path) -> BinaryIO:
    """Worker only. Check the database boundary and the actual descriptor's kind."""
    from core.agent_core.tools.paths import open_regular

    return os.fdopen(open_regular(str(path)), 'rb')


async def _read(path: Path, *, stream: bool):
    from core.agent_core.tools.paths import folder_steps

    def chunks():
        # SDKs which normally stream must not turn a large file into a heap allocation.
        copy = tempfile.TemporaryFile() if stream else None
        parts = []
        try:
            with open_attachment(path) as source:
                while chunk := source.read(1024 * 1024):
                    if copy is None:
                        parts.append(chunk)
                    else:
                        copy.write(chunk)
                    if len(chunk) == 1024 * 1024:
                        yield  # The same descriptor, a fresh folder slot for the next chunk.
            if copy is None:
                return parts
            copy.seek(0)
            return copy
        except BaseException:
            if copy is not None:
                copy.close()
            raise

    return await folder_steps(str(path.parent), chunks(), abandon=(lambda f: f.close()) if stream else None)


async def attachment_bytes(path: str | Path) -> bytes:
    parts = await _read(Path(path), stream=False)
    return await asyncio.to_thread(b''.join, parts) if len(parts) > 1 else b''.join(parts)


async def attachment_stream(path: str | Path) -> BinaryIO:
    """A private, seekable copy. The caller closes it after the upload."""
    return await _read(Path(path), stream=True)
