"""Workbench File Browser HTTP routes extracted from ``vibe.ui_server``."""

from __future__ import annotations

import asyncio
from urllib.parse import quote

from fastapi import Request as FastAPIRequest
from fastapi.responses import Response as FastAPIResponse, StreamingResponse
from starlette.datastructures import UploadFile as StarletteUploadFile
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.formparsers import MultiPartException

from vibe import ui_static_compression
from vibe.ui_compat import jsonify, request


def _ui_server():
    from vibe import ui_server

    return ui_server


def _file_browser_error_response(exc: Exception):
    from core.file_browser_service import FileBrowserError

    if isinstance(exc, FileBrowserError):
        return jsonify({"ok": False, "error": {"code": exc.code, "message": exc.message}}), exc.status_code
    _ui_server().logger.exception("file browser request failed")
    return jsonify({"ok": False, "error": {"code": "internal_error", "message": "Internal server error"}}), 500


async def files_list(starlette_request: FastAPIRequest):
    async def handler():
        from core import file_browser_service

        try:
            return jsonify(
                await asyncio.to_thread(
                    file_browser_service.list_directory,
                    request.args.get("path") or "",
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
            return jsonify(await asyncio.to_thread(file_browser_service.metadata, request.args.get("path") or ""))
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


class _FileContentStreamingResponse(StreamingResponse):
    """Stream validated file bytes in 64 KB chunks and always close the fd."""

    def __init__(self, stream, *, chunk_size: int, **kwargs) -> None:
        self._stream = stream
        self._chunk_size = chunk_size
        super().__init__(self._iter_chunks(), **kwargs)

    async def _iter_chunks(self):
        remaining = self._stream.content_length
        try:
            while remaining > 0:
                chunk = await asyncio.to_thread(
                    self._stream.read_chunk,
                    min(self._chunk_size, remaining),
                )
                if not chunk:
                    raise RuntimeError("File truncated while streaming")
                remaining -= len(chunk)
                yield chunk
        finally:
            self._stream.close()

    async def __call__(self, scope, receive, send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._stream.close()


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
            stream = await asyncio.to_thread(
                file_browser_service.open_file_content_stream,
                request.args.get("path") or "",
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
            response = _FileContentStreamingResponse(
                stream,
                chunk_size=file_browser_service.FILE_STREAM_CHUNK_BYTES,
                status_code=status_code,
                media_type=stream.mime,
                headers=headers,
            )
            stream_handed_off = True
            return response
        finally:
            if not stream_handed_off:
                stream.close()

    return await _ui_server()._dispatch_native_ui_request(starlette_request, handler)


async def files_write(starlette_request: FastAPIRequest):
    async def handler():
        from core import file_browser_service

        ui_server = _ui_server()
        payload = request.json or {}
        try:
            return jsonify(
                await asyncio.to_thread(
                    file_browser_service.write_file,
                    payload.get("path") or "",
                    payload.get("content"),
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
            try:
                upload = form.get("file")
                if not isinstance(upload, StarletteUploadFile):
                    raise file_browser_service.FileBrowserError("invalid_name", "File is required", 400)
                name_value = form.get("name")
                dir_value = form.get("dir")
                await upload.seek(0)
                return jsonify(
                    await asyncio.to_thread(
                        file_browser_service.upload_file,
                        str(dir_value or ""),
                        upload.file,
                        filename=upload.filename,
                        name=name_value if isinstance(name_value, str) else None,
                        overwrite=ui_server._parse_explicit_bool(form.get("overwrite")),
                    )
                )
            finally:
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
            return jsonify(await asyncio.to_thread(file_browser_service.make_directory, payload.get("path") or ""))
        except Exception as exc:
            return _file_browser_error_response(exc)

    return await _ui_server()._dispatch_native_ui_request(starlette_request, handler)


async def files_rename(starlette_request: FastAPIRequest):
    async def handler():
        from core import file_browser_service

        payload = request.json or {}
        try:
            return jsonify(
                await asyncio.to_thread(
                    file_browser_service.rename_path,
                    payload.get("path") or "",
                    payload.get("new_name") or "",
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
                await asyncio.to_thread(
                    file_browser_service.move_path,
                    payload.get("src") or "",
                    payload.get("dst") or "",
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
                await asyncio.to_thread(
                    file_browser_service.copy_path,
                    payload.get("src") or "",
                    payload.get("dst") or "",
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
                await asyncio.to_thread(
                    file_browser_service.delete_path,
                    payload.get("path") or "",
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
            return jsonify(await asyncio.to_thread(file_browser_service.undo_delete_path, payload.get("token") or ""))
        except Exception as exc:
            return _file_browser_error_response(exc)

    return await _ui_server()._dispatch_native_ui_request(starlette_request, handler)


async def files_search(starlette_request: FastAPIRequest):
    async def handler():
        from core import file_browser_service

        args = request.args
        try:
            return jsonify(
                await asyncio.to_thread(
                    file_browser_service.search,
                    args.get("root") or "",
                    args.get("query") or "",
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
                await asyncio.to_thread(
                    file_browser_service.search_names,
                    args.get("root") or "",
                    args.get("query") or "",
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
                await asyncio.to_thread(
                    file_browser_service.replace,
                    payload.get("root") or "",
                    payload.get("query") or "",
                    payload.get("replacement") or "",
                    regex=ui_server._parse_explicit_bool(payload.get("regex")),
                    case_sensitive=ui_server._parse_explicit_bool(payload.get("case")),
                    whole_word=ui_server._parse_explicit_bool(payload.get("word")),
                    include=payload.get("include") or "",
                    exclude=payload.get("exclude") or "",
                    paths=payload.get("paths"),
                    expected_mtimes=payload.get("expected_mtimes"),
                )
            )
        except Exception as exc:
            return _file_browser_error_response(exc)

    return await _ui_server()._dispatch_native_ui_request(starlette_request, handler)


async def files_search_undo(starlette_request: FastAPIRequest):
    async def handler():
        from core import file_browser_service

        payload = request.json or {}
        try:
            return jsonify(await asyncio.to_thread(file_browser_service.undo_replace, payload.get("token") or ""))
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
