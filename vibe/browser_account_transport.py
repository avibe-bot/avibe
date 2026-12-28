"""Strict, single-attempt transport for the browser account service."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import http.client
import json
import re
import socket
import time
from typing import Callable, Iterator
from urllib.parse import quote, urlsplit

from config.v2_config import V2Config
from vibe import browser_channel_custody as custody
from vibe import remote_access

_MAX_PUBLICATION_REPLY_BYTES = 4096
_MAX_AUTHORIZATION_REPLY_BYTES = 64 * 1024
_MAX_HEADER_BYTES = 32 * 1024
_MAX_LINE_BYTES = 8192
_TOKEN = re.compile(rb"[!#$%&'*+\-.^_`|~0-9A-Za-z]+\Z")
_STATUS = re.compile(rb"HTTP/1\.([01]) ([0-9]{3})(?: [\x20-\x7e]*)?\Z")
_CONTENT_LENGTH = re.compile(r"(?:0|[1-9][0-9]{0,9})\Z")
_CHUNK_SIZE = re.compile(rb"(?:0|[1-9A-Fa-f][0-9A-Fa-f]*)\Z")
_FORBIDDEN_TRAILERS = frozenset(
    {
        "age",
        "authorization",
        "cache-control",
        "connection",
        "content-encoding",
        "content-length",
        "content-range",
        "content-type",
        "cookie",
        "host",
        "location",
        "proxy-authenticate",
        "proxy-authorization",
        "retry-after",
        "set-cookie",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
        "vary",
    }
)
_BROWSER_ACCOUNT_SUFFIXES = frozenset(
    {
        "browser-channel-key",
        "browser-link/authorization",
    }
)
_REPLY_LIMITS = {
    "browser-channel-key": _MAX_PUBLICATION_REPLY_BYTES,
    "browser-link/authorization": _MAX_AUTHORIZATION_REPLY_BYTES,
}
_before_send: ContextVar[Callable[[], None] | None] = ContextVar(
    "browser_account_before_send",
    default=None,
)


@dataclass(frozen=True)
class Response:
    status: int
    payload: object


@contextmanager
def recheck_before_send(check: Callable[[], None]) -> Iterator[None]:
    """Install the caller's live-state fence for one synchronous request."""

    token = _before_send.set(check)
    try:
        yield
    finally:
        _before_send.reset(token)


def handles(suffix: str) -> bool:
    return suffix.strip("/") in _BROWSER_ACCOUNT_SUFFIXES


class _Reader:
    def __init__(self, sock: socket.socket, deadline: float) -> None:
        self.sock = sock
        self.deadline = deadline
        self.buffer = bytearray()

    def _receive(self) -> None:
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Browser account response timed out")
        self.sock.settimeout(remaining)
        try:
            block = self.sock.recv(4096)
        except socket.timeout:
            raise TimeoutError("Browser account response timed out") from None
        if not block:
            raise ValueError("Browser account response ended before its frame")
        self.buffer.extend(block)

    def line(self, *, limit: int = _MAX_LINE_BYTES) -> bytes:
        while True:
            newline = self.buffer.find(b"\n")
            if newline >= 0:
                if newline == 0 or self.buffer[newline - 1] != 0x0D:
                    raise ValueError("Browser account response used bare LF framing")
                if newline - 1 > limit:
                    raise ValueError("Browser account response line exceeds its limit")
                line = bytes(self.buffer[: newline - 1])
                del self.buffer[: newline + 1]
                return line
            if len(self.buffer) > limit + 1:
                raise ValueError("Browser account response line exceeds its limit")
            self._receive()

    def exact(self, size: int) -> bytes:
        while len(self.buffer) < size:
            self._receive()
        value = bytes(self.buffer[:size])
        del self.buffer[:size]
        return value


def _headers(reader: _Reader, *, trailer: bool = False) -> dict[str, list[str]]:
    result: dict[str, list[str]] = {}
    consumed = 0
    while True:
        line = reader.line()
        consumed += len(line) + 2
        if consumed > _MAX_HEADER_BYTES:
            raise ValueError("Browser account response headers exceed their limit")
        if not line:
            return result
        if line[:1] in b" \t" or b":" not in line:
            raise ValueError("Browser account response contains a malformed header")
        raw_name, raw_value = line.split(b":", 1)
        if not _TOKEN.fullmatch(raw_name):
            raise ValueError("Browser account response contains a malformed header")
        if any(byte < 0x20 and byte != 0x09 for byte in raw_value) or 0x7F in raw_value:
            raise ValueError("Browser account response contains a malformed header")
        try:
            name = raw_name.decode("ascii").lower()
            value = raw_value.decode("latin-1").strip(" \t")
        except UnicodeDecodeError:
            raise ValueError("Browser account response contains a malformed header") from None
        if trailer and name in _FORBIDDEN_TRAILERS:
            raise ValueError("Browser account response contains a forbidden trailer")
        if name in result:
            raise ValueError("Browser account response contains an ambiguous repeated header")
        result[name] = [value]


def _declared_trailers(headers: dict[str, list[str]]) -> frozenset[str]:
    values = headers.get("trailer")
    if values is None:
        return frozenset()
    declared: set[str] = set()
    for raw_name in values[0].split(","):
        name = raw_name.strip().lower()
        try:
            encoded = name.encode("ascii")
        except UnicodeEncodeError:
            raise ValueError("Browser account response declares an invalid trailer") from None
        if not name or not _TOKEN.fullmatch(encoded) or name in _FORBIDDEN_TRAILERS or name in declared:
            raise ValueError("Browser account response declares an invalid trailer")
        declared.add(name)
    return frozenset(declared)


def _fixed_body(reader: _Reader, value: str, *, limit: int) -> bytes:
    if not _CONTENT_LENGTH.fullmatch(value):
        raise ValueError("Browser account response has an invalid content length")
    length = int(value)
    if length > limit:
        raise ValueError("Browser account response exceeds its size limit")
    return reader.exact(length)


def _chunked_body(reader: _Reader, headers: dict[str, list[str]], *, limit: int) -> bytes:
    body = bytearray()
    declared = _declared_trailers(headers)
    while True:
        raw_size = reader.line()
        if not _CHUNK_SIZE.fullmatch(raw_size):
            raise ValueError("Browser account response has an invalid chunk size")
        size = int(raw_size, 16)
        if size == 0:
            trailers = _headers(reader, trailer=True)
            if not set(trailers).issubset(declared):
                raise ValueError("Browser account response contains an undeclared trailer")
            return bytes(body)
        if len(body) + size > limit:
            raise ValueError("Browser account response exceeds its size limit")
        body.extend(reader.exact(size))
        if reader.exact(2) != b"\r\n":
            raise ValueError("Browser account response has an invalid chunk terminator")


def _response(sock: socket.socket, deadline: float, *, limit: int) -> Response:
    reader = _Reader(sock, deadline)
    match = _STATUS.fullmatch(reader.line())
    if match is None:
        raise ValueError("Browser account response has an invalid status line")
    minor_version = int(match.group(1))
    status = int(match.group(2))
    if status < 200:
        raise ValueError("Browser account response contains an unsupported interim status")
    headers = _headers(reader)
    content_type = headers.get("content-type")
    if (
        content_type is None
        or content_type[0].split(";", 1)[0].strip().lower() != "application/json"
    ):
        raise ValueError("Browser account response is not JSON")
    if headers.get("age", ["0"])[0].strip() != "0":
        raise ValueError("Browser account response is stale")
    lengths = headers.get("content-length")
    encodings = headers.get("transfer-encoding")
    if bool(lengths) == bool(encodings):
        raise ValueError("Browser account response has ambiguous framing")
    if lengths:
        if "trailer" in headers:
            raise ValueError("Browser account fixed response declares trailers")
        raw = _fixed_body(reader, lengths[0], limit=limit)
    else:
        if minor_version == 0:
            raise ValueError("Browser account HTTP/1.0 response uses transfer encoding")
        if encodings[0].strip().lower() != "chunked":
            raise ValueError("Browser account response has an invalid transfer encoding")
        raw = _chunked_body(reader, headers, limit=limit)
    try:
        payload = custody.parse_document(raw)
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise ValueError("Browser account response contains invalid JSON") from None
    return Response(status, payload)


def _request_bytes(
    *,
    method: str,
    path: str,
    host: str,
    secret: str,
    payload: dict | None,
) -> bytes:
    if method not in {"GET", "PUT", "POST"}:
        raise ValueError("Unsupported browser account request method")
    if any("\r" in value or "\n" in value for value in (host, secret)):
        raise ValueError("Invalid browser account request header")
    body = (
        b""
        if payload is None
        else json.dumps(payload, separators=(",", ":"), ensure_ascii=True).encode("ascii")
    )
    headers = [
        f"{method} {path} HTTP/1.1",
        f"Host: {host}",
        "Accept: application/json",
        "Cache-Control: no-cache, no-store",
        "Connection: close",
        f"X-Vibe-Device-Secret: {secret}",
    ]
    if payload is not None:
        headers.extend(
            [
                "Content-Type: application/json",
                f"Content-Length: {len(body)}",
            ]
        )
    return ("\r\n".join(headers) + "\r\n\r\n").encode("ascii") + body


def _same_pairing(expected: tuple[str, str, str]) -> None:
    try:
        current = V2Config.load(recover=False)
        credentials = current.remote_access.vibe_cloud.runtime_credentials()
    except (OSError, ValueError, RecursionError):
        raise ValueError("Browser account pairing changed during connect") from None
    if current.load_warnings or credentials != expected:
        raise ValueError("Browser account pairing changed during connect")


def request(
    config: V2Config,
    method: str,
    suffix: str,
    payload: dict | None = None,
    *,
    timeout: float = 5.0,
) -> Response:
    """Send once after connect; only pre-write connect failures may try another address."""

    credentials = config.remote_access.vibe_cloud.runtime_credentials()
    if not credentials:
        raise ValueError("Missing browser account credentials")
    base, instance, secret = credentials
    target, _ = remote_access._normalize_pairing_backend_url(base)
    if target is None or instance in {".", ".."}:
        raise ValueError("Invalid browser account issuer")
    proxy = remote_access._validated_backend_proxy_url(target.base_url)
    if target.requires_proxy and not proxy:
        raise ValueError("Browser account issuer unavailable")
    normalized_suffix = suffix.strip("/")
    try:
        reply_limit = _REPLY_LIMITS[normalized_suffix]
    except KeyError:
        raise ValueError("Unsupported browser account endpoint") from None
    path = (
        urlsplit(target.base_url).path.rstrip("/")
        + "/api/v1/instances/"
        + quote(instance, safe="")
        + "/"
        + normalized_suffix
    )
    wire = _request_bytes(
        method=method,
        path=path,
        host=target.host_header,
        secret=secret,
        payload=payload,
    )
    deadline = time.monotonic() + timeout
    last_connect_error: Exception | None = None
    for connection in remote_access._validated_backend_connections(
        target,
        timeout,
        proxy,
    ):
        try:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Browser account request timed out")
            connection.timeout = remaining
            try:
                connection.connect()
            except (OSError, http.client.HTTPException) as exc:
                last_connect_error = exc
                continue
            _same_pairing(credentials)
            check = _before_send.get()
            if check is not None:
                check()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Browser account request timed out")
            connection.sock.settimeout(remaining)
            connection.sock.sendall(wire)
            return _response(connection.sock, deadline, limit=reply_limit)
        finally:
            connection.close()
    if last_connect_error is not None:
        raise OSError("Browser account issuer unavailable") from last_connect_error
    raise ValueError("Browser account issuer unavailable")
