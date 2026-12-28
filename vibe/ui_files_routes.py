"""Workbench File Browser HTTP routes extracted from ``vibe.ui_server``."""

from __future__ import annotations

import asyncio
import sys
from concurrent.futures import Future
from urllib.parse import quote

from fastapi import Request as FastAPIRequest
from fastapi.responses import Response as FastAPIResponse, StreamingResponse
from starlette.datastructures import UploadFile as StarletteUploadFile
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.formparsers import MultiPartException

from core.file_browser_work import BrowserTimeout, file_work
from core.daemon_pool import DaemonPool
from vibe import ui_static_compression
from vibe.i18n import t
from vibe.ui_compat import jsonify, request


def _ui_server():
    from vibe import ui_server

    return ui_server


def _file_browser_error_response(exc: Exception):
    from core.file_browser_service import FileBrowserError

    if isinstance(exc, BrowserTimeout):
        error = {"code": exc.code, "message": t(f"error.{exc.code}", "en")}
        if sys.platform == "darwin":
            error["on_macos"] = True
        return jsonify({"ok": False, "error": error, **exc.partial}), 423
    if isinstance(exc, FileBrowserError):
        return jsonify({"ok": False, "error": {"code": exc.code, "message": exc.message}}), exc.status_code
    _ui_server().logger.exception("file browser request failed")
    return jsonify({"ok": False, "error": {"code": "internal_error", "message": "Internal server error"}}), 500


async def files_list(starlette_request: FastAPIRequest):
    async def handler():
        from core import file_browser_service

        try:
            return jsonify(
                await file_work(
                    file_browser_service.list_directory,
                    request.args.get("path") or "",
                    directory=True, quick=True,
                    show_hidden=request.args.get("show_hidden") == "1",
                )
            )
        except Exception as exc:
            return _file_browser_error_response(exc)

    return await _ui_server()._dispatch_native_ui_request(starlette_request, handler)


async def files_meta(starlette_request: FastAPIRequest):
    async def handler():
        from core import file_browser_service

        try:
            return jsonify(await file_work(file_browser_service.metadata, request.args.get("path") or "", quick=True))
        except Exception as exc:
            return _file_browser_error_response(exc)

    return await _ui_server()._dispatch_native_ui_request(starlette_request, handler)


def _joined_header(headers, name: str) -> str | None:
    getlist = getattr(headers, "getlist", None)
    if callable(getlist):
        values = [value for value in getlist(name) if value]
        return ", ".join(values) if values else None
    value = headers.get(name)
    return value if value else None


_CLOSE = DaemonPool(2, thread_name_prefix="file-close")


async def _close_stream(stream):
    # Never queue cleanup behind a silent reader of this same directory.
    job = asyncio.wrap_future(_CLOSE.submit(stream.close))
    job.add_done_callback(lambda f: f.exception() if not f.cancelled() else None)
    await asyncio.wait([job], timeout=0.05)


async def _chunk(stream, length):
    return await file_work(stream.read_chunk, length, root=stream.path.parent, quick=True)


class _FileContentStreamingResponse(StreamingResponse):
    """Stream validated file bytes in 64 KB chunks and always close the fd."""

    def __init__(self, stream, *, chunk_size: int, first=None, **kwargs) -> None:
        self._stream = stream
        self._first = first
        self._chunk_size = chunk_size
        super().__init__(self._iter_chunks(), **kwargs)

    async def _iter_chunks(self):
        remaining = self._stream.content_length
        chunk = self._first
        while remaining > 0:
            if chunk is None:
                chunk = await _chunk(self._stream, min(self._chunk_size, remaining))
            if not chunk:
                raise RuntimeError("File truncated while streaming")
            remaining -= len(chunk)
            yield chunk
            chunk = None

    async def __call__(self, scope, receive, send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            await _close_stream(self._stream)


async def files_content(starlette_request: FastAPIRequest):
    async def handler():
        from core import file_browser_service

        base_headers = {
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
            "Accept-Ranges": "bytes",
        }
        range_header = starlette_request.headers.get("range")
        try:
            stream = await file_work(
                file_browser_service.open_file_content_stream,
                request.args.get("path") or "",
                quick=True,
                abandon=lambda stream: stream.close(),
                download=request.args.get("download") == "1",
                range_header=range_header,
                if_range_header=starlette_request.headers.get("if-range"),
            )
        except file_browser_service.RangeNotSatisfiableError as exc:
            return FastAPIResponse(
                status_code=416,
                headers={
                    **base_headers,
                    "Cache-Control": "private, no-store",
                    "Content-Range": f"bytes */{exc.size}",
                },
            )
        except Exception as exc:
            return _file_browser_error_response(exc)

        stream_handed_off = False
        try:
            if (
                starlette_request.method in {"GET", "HEAD"}
                and not (range_header or "").strip()
                and ui_static_compression.if_none_match_matches(
                    _joined_header(starlette_request.headers, "if-none-match"),
                    stream.etag,
                )
            ):
                return FastAPIResponse(
                    content=b"",
                    status_code=304,
                    headers={
                        **base_headers,
                        "Cache-Control": "private, no-cache",
                        "ETag": stream.etag,
                        "Vary": "Cookie",
                    },
                )
            headers = {
                **base_headers,
                "Cache-Control": "private, no-cache",
                "ETag": stream.etag,
                "Vary": "Cookie",
                "Content-Disposition": f"{stream.disposition}; filename*=UTF-8''{quote(stream.path.name)}",
                "Content-Length": str(stream.content_length),
            }
            status_code = 200
            if stream.byte_range is not None:
                start, end = stream.byte_range
                headers["Content-Range"] = f"bytes {start}-{end}/{stream.size}"
                status_code = 206
            if starlette_request.method == "HEAD":
                return FastAPIResponse(content=b"", status_code=status_code, media_type=stream.mime, headers=headers)
            # No status change is possible after sending the response headers.
            first = b""
            if stream.content_length:
                try:
                    first = await _chunk(stream, min(stream.content_length, file_browser_service.FILE_STREAM_CHUNK_BYTES))
                except BrowserTimeout as exc:
                    return _file_browser_error_response(exc)
            response = _FileContentStreamingResponse(
                stream,
                first=first,
                chunk_size=file_browser_service.FILE_STREAM_CHUNK_BYTES,
                status_code=status_code,
                media_type=stream.mime,
                headers=headers,
            )
            stream_handed_off = True
            return response
        finally:
            if not stream_handed_off:
                await _close_stream(stream)

    return await _ui_server()._dispatch_native_ui_request(starlette_request, handler)


async def files_write(starlette_request: FastAPIRequest):
    async def handler():
        from core import file_browser_service

        ui_server = _ui_server()
        payload = request.json or {}
        try:
            return jsonify(
                await file_work(
                    file_browser_service.write_file,
                    payload.get("path") or "",
                    payload.get("content"),
                    write=True,
                    expected_mtime=payload.get("expected_mtime"),
                    create_only=ui_server._parse_explicit_bool(payload.get("create_only")),
                )
            )
        except Exception as exc:
            return _file_browser_error_response(exc)

    return await _ui_server()._dispatch_native_ui_request(starlette_request, handler)


async def files_upload(starlette_request: FastAPIRequest):
    async def handler():
        from core import file_browser_service

        ui_server = _ui_server()
        try:
            ui_server._validate_file_upload_content_length(
                starlette_request.headers, file_browser_service.MAX_FILE_BYTES
            )
            form = await ui_server._parse_file_upload_form(
                starlette_request, max_file_bytes=file_browser_service.MAX_FILE_BYTES
            )
            borrowed = Future()
            try:
                upload = form.get("file")
                if not isinstance(upload, StarletteUploadFile):
                    raise file_browser_service.FileBrowserError("invalid_name", "File is required", 400)
                name_value = form.get("name")
                dir_value = form.get("dir")
                await upload.seek(0)

                def save(*args, **kwargs):
                    # The parser permits exactly one file. Transfer it only once the
                    # worker starts; a detached writer must close its own spool.
                    if not borrowed.set_running_or_notify_cancel():
                        raise asyncio.CancelledError
                    try:
                        return file_browser_service.upload_file(*args, **kwargs)
                    finally:
                        try:
                            upload.file.close()
                        finally:
                            borrowed.set_result(None)

                return jsonify(
                    await file_work(
                        save,
                        str(dir_value or ""),
                        upload.file,
                        write=True,
                        directory=True,
                        filename=upload.filename,
                        name=name_value if isinstance(name_value, str) else None,
                        overwrite=ui_server._parse_explicit_bool(form.get("overwrite")),
                    )
                )
            finally:
                if borrowed.cancel():
                    await form.close()
        except MultiPartException as exc:
            message = str(exc)
            if "too large" in message.lower():
                return _file_browser_error_response(
                    file_browser_service.FileBrowserError("too_large", "File is too large", 413)
                )
            return _file_browser_error_response(file_browser_service.FileBrowserError("fs_error", message, 400))
        except StarletteHTTPException as exc:
            return _file_browser_error_response(
                file_browser_service.FileBrowserError("fs_error", str(exc.detail), 400)
            )
        except Exception as exc:
            return _file_browser_error_response(exc)

    return await _ui_server()._dispatch_native_ui_request(starlette_request, handler)


async def files_mkdir(starlette_request: FastAPIRequest):
    async def handler():
        from core import file_browser_service

        payload = request.json or {}
        try:
            return jsonify(await file_work(file_browser_service.make_directory, payload.get("path") or "", write=True))
        except Exception as exc:
            return _file_browser_error_response(exc)

    return await _ui_server()._dispatch_native_ui_request(starlette_request, handler)


async def files_rename(starlette_request: FastAPIRequest):
    async def handler():
        from core import file_browser_service

        payload = request.json or {}
        try:
            return jsonify(
                await file_work(
                    file_browser_service.rename_path,
                    payload.get("path") or "",
                    payload.get("new_name") or "",
                    write=True,
                )
            )
        except Exception as exc:
            return _file_browser_error_response(exc)

    return await _ui_server()._dispatch_native_ui_request(starlette_request, handler)


async def files_move(starlette_request: FastAPIRequest):
    async def handler():
        from core import file_browser_service

        ui_server = _ui_server()
        payload = request.json or {}
        try:
            return jsonify(
                await file_work(
                    file_browser_service.move_path,
                    payload.get("src") or "",
                    payload.get("dst") or "",
                    pair=True,
                    write=True,
                    overwrite=ui_server._parse_explicit_bool(payload.get("overwrite")),
                )
            )
        except Exception as exc:
            return _file_browser_error_response(exc)

    return await _ui_server()._dispatch_native_ui_request(starlette_request, handler)


async def files_copy(starlette_request: FastAPIRequest):
    async def handler():
        from core import file_browser_service

        ui_server = _ui_server()
        payload = request.json or {}
        try:
            return jsonify(
                await file_work(
                    file_browser_service.copy_path,
                    payload.get("src") or "",
                    payload.get("dst") or "",
                    pair=True,
                    write=True,
                    overwrite=ui_server._parse_explicit_bool(payload.get("overwrite")),
                )
            )
        except Exception as exc:
            return _file_browser_error_response(exc)

    return await _ui_server()._dispatch_native_ui_request(starlette_request, handler)


async def files_delete(starlette_request: FastAPIRequest):
    async def handler():
        from core import file_browser_service

        ui_server = _ui_server()
        payload = request.json or {}
        try:
            return jsonify(
                await file_work(
                    file_browser_service.delete_path,
                    payload.get("path") or "",
                    write=True,
                    recursive=ui_server._parse_explicit_bool(payload.get("recursive")),
                )
            )
        except Exception as exc:
            return _file_browser_error_response(exc)

    return await _ui_server()._dispatch_native_ui_request(starlette_request, handler)


async def files_delete_undo(starlette_request: FastAPIRequest):
    async def handler():
        from core import file_browser_service

        payload = request.json or {}
        try:
            return jsonify(await file_work(file_browser_service.undo_delete_path, payload.get("token") or "", write=True,
                                           undo=True))
        except Exception as exc:
            return _file_browser_error_response(exc)

    return await _ui_server()._dispatch_native_ui_request(starlette_request, handler)


async def files_search(starlette_request: FastAPIRequest):
    async def handler():
        from core import file_browser_service

        args = request.args
        try:
            return jsonify(
                await file_work(
                    file_browser_service.search,
                    args.get("root") or "",
                    args.get("query") or "",
                    directory=True,
                    regex=args.get("regex") == "1",
                    case_sensitive=args.get("case") == "1",
                    whole_word=args.get("word") == "1",
                    include=args.get("include") or "",
                    exclude=args.get("exclude") or "",
                )
            )
        except Exception as exc:
            return _file_browser_error_response(exc)

    return await _ui_server()._dispatch_native_ui_request(starlette_request, handler)


async def files_search_names(starlette_request: FastAPIRequest):
    async def handler():
        from core import file_browser_service

        args = request.args
        try:
            return jsonify(
                await file_work(
                    file_browser_service.search_names,
                    args.get("root") or "",
                    args.get("query") or "",
                    directory=True,
                    show_hidden=args.get("show_hidden") == "1",
                )
            )
        except Exception as exc:
            return _file_browser_error_response(exc)

    return await _ui_server()._dispatch_native_ui_request(starlette_request, handler)


async def files_search_replace(starlette_request: FastAPIRequest):
    async def handler():
        from core import file_browser_service

        ui_server = _ui_server()
        payload = request.json or {}
        try:
            return jsonify(
                await file_work(
                    file_browser_service.replace,
                    payload.get("root") or "",
                    payload.get("query") or "",
                    payload.get("replacement") or "",
                    directory=True,
                    write=True,
                    regex=ui_server._parse_explicit_bool(payload.get("regex")),
                    case_sensitive=ui_server._parse_explicit_bool(payload.get("case")),
                    whole_word=ui_server._parse_explicit_bool(payload.get("word")),
                    include=payload.get("include") or "",
                    exclude=payload.get("exclude") or "",
                    paths=payload.get("paths"),
                    expected_mtimes=payload.get("expected_mtimes"),
                )
            )
        except BrowserTimeout as exc:
            # Admission can be refused before Replace has a progress record.
            if not exc.partial:
                exc.partial = {"changed": [], "skipped": [], "files_changed": 0, "total_replacements": 0}
            return _file_browser_error_response(exc)
        except Exception as exc:
            return _file_browser_error_response(exc)

    return await _ui_server()._dispatch_native_ui_request(starlette_request, handler)


async def files_search_undo(starlette_request: FastAPIRequest):
    async def handler():
        from core import file_browser_service

        payload = request.json or {}
        try:
            return jsonify(await file_work(file_browser_service.undo_replace, payload.get("token") or "", write=True,
                                           undo=True))
        except Exception as exc:
            return _file_browser_error_response(exc)

    return await _ui_server()._dispatch_native_ui_request(starlette_request, handler)


def register_files_routes(app) -> None:
    app.get("/api/files/list", include_in_schema=False)(files_list)
    app.get("/api/files/meta", include_in_schema=False)(files_meta)
    app.get("/api/files/content", include_in_schema=False)(files_content)
    app.put("/api/files/write", include_in_schema=False)(files_write)
    app.post("/api/files/upload", include_in_schema=False)(files_upload)
    app.post("/api/files/mkdir", include_in_schema=False)(files_mkdir)
    app.post("/api/files/rename", include_in_schema=False)(files_rename)
    app.post("/api/files/move", include_in_schema=False)(files_move)
    app.post("/api/files/copy", include_in_schema=False)(files_copy)
    app.post("/api/files/delete", include_in_schema=False)(files_delete)
    app.post("/api/files/delete/undo", include_in_schema=False)(files_delete_undo)
    app.get("/api/files/search", include_in_schema=False)(files_search)
    app.get("/api/files/search_names", include_in_schema=False)(files_search_names)
    app.post("/api/files/search/replace", include_in_schema=False)(files_search_replace)
    app.post("/api/files/search/undo", include_in_schema=False)(files_search_undo)
