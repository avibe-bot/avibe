"""The page must not wait for a picture to release a shared worker."""
from __future__ import annotations

import os
from concurrent.futures import Future
from functools import partial
from pathlib import Path
from secrets import token_hex
from typing import Any, Callable, TypeVar

from starlette.datastructures import MutableHeaders
from starlette.responses import JSONResponse

from core.daemon_pool import DaemonPool
from core.folder_health import FolderTimeout, read_folder
from vibe.ui_static_compression import _StaticFileResponse

_T = TypeVar('_T')
_MEDIA = DaemonPool(max_workers=8, thread_name_prefix='page-media')


async def media_step(path, fn: Callable[..., _T], /, *args: Any, abandon=None, **kwargs: Any) -> _T | None:
    """A short probe. An inaccessible source gets the same response as any other missing file."""
    try:
        return await read_folder(Path(path).parent, partial(fn, *args, **kwargs), pool=_MEDIA, abandon=abandon)
    except FolderTimeout:
        return None


async def generate_media(fn: Callable[..., _T], path: Path, /, **kwargs: Any) -> _T:
    """A second open in the decoder must not pin the pool after a successful probe.

    Allow more than the short probe budget here for image conversion. A video
    transcode runs separately and retains its own wait and cache lifetime.
    """
    return await read_folder(path.parent, partial(fn, path, **kwargs), pool=_MEDIA, timeout=30)


class MediaFileResponse(_StaticFileResponse):
    """Keep Starlette's range parsing, validation and framing, not its shared-pool reads.

    Override the three send paths: Starlette on Python 3.10 opens the file
    directly in each of them, without going through the newer _open_file.
    """

    async def _handle_simple(self, send, send_header_only, send_pathsend):
        await self._serve(send, send_header_only, self.stat_result.st_size, [])

    async def _handle_single_range(self, send, start, end, file_size, send_header_only):
        await self._serve(send, send_header_only, file_size, [(start, end)])

    async def _handle_multiple_ranges(self, send, ranges, file_size, send_header_only):
        await self._serve(send, send_header_only, file_size, ranges)

    async def _serve(self, send, head, size, ranges):
        headers = MutableHeaders(raw=list(self.raw_headers))
        part = None
        if len(ranges) == 1:
            start, end = ranges[0]
            headers['content-range'] = f'bytes {start}-{end - 1}/{size}'
            headers['content-length'] = str(end - start)
        elif ranges:
            boundary = token_hex(13)
            length, part = self.generate_multipart(ranges, boundary, size, headers['content-type'])
            headers['content-type'] = f'multipart/byteranges; boundary={boundary}'
            headers['content-length'] = str(length)

        async def start_response():
            await send({'type': 'http.response.start', 'status': 206 if ranges else 200, 'headers': headers.raw})

        async def body(data, more=True):
            await send({'type': 'http.response.body', 'body': data, 'more_body': more})

        if head:
            await start_response()
            return await body(b'', False)

        def chunks():
            with open(self.path, 'rb') as stream:
                if not os.path.samestat(self.stat_result, os.fstat(stream.fileno())):
                    raise OSError('Media changed before opening')
                for start, end in ranges or [(0, size)]:
                    if part:
                        yield part(start, end)
                    stream.seek(start)
                    while start < end:
                        chunk = stream.read(min(self.chunk_size, end - start))
                        if not chunk:
                            raise OSError('Media shorter than expected')
                        start += len(chunk)
                        yield chunk
                    if part:
                        yield b'\r\n'
                if part:
                    yield f'--{boundary}--'.encode('ascii')

        # Each worker owns the iterator for one chunk. On disconnect only a
        # started worker may still be inside read(); it closes on return.
        reader = chunks()
        root = Path(self.path).parent

        def advance():
            if claim.set_running_or_notify_cancel():
                return next(reader, None)

        started = False
        while True:
            claim = Future()
            try:
                chunk = await read_folder(root, advance, pool=_MEDIA, abandon=lambda _: reader.close())
            except BaseException as exc:
                if claim.cancel():
                    _MEDIA.submit(reader.close)
                if not started and isinstance(exc, OSError):
                    missing = JSONResponse({'error': 'not_found'}, status_code=404)
                    await send({'type': 'http.response.start', 'status': 404, 'headers': missing.raw_headers})
                    return await body(missing.body, False)
                raise
            try:
                if not started:
                    await start_response()
                    started = True
                if chunk is None:
                    return await body(b'', False)
                await body(chunk)
            except BaseException:
                _MEDIA.submit(reader.close)
                raise
