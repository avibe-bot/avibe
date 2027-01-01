"""Strict, single-attempt transport for the browser account service."""

from __future__ import annotations

from dataclasses import dataclass
import http.client
import json
import re
import socket
import time
from urllib.parse import quote, urlsplit

from config.v2_config import V2Config
from vibe import remote_access
from vibe.system_secrets import request_credentials

_MAX_PUBLICATION_REPLY_BYTES = 4096
# 256 group IDs x 200 code points x 12 JSON bytes for escaped astral
# characters, plus the remaining authorization fields and structural margin.
_MAX_AUTHORIZATION_REPLY_BYTES = 768 * 1024
_MAX_HEADER_BYTES = 32 * 1024
_MAX_LINE_BYTES = 8192
_TOKEN = re.compile(rb"[!#$%&'*+\-.^_`|~0-9A-Za-z]+\Z")
_STATUS = re.compile(rb"HTTP/1\.([01]) ([0-9]{3})(?: [\x20-\x7e]*)?\Z")
_DECIMAL = re.compile(rb"(?:0|[1-9][0-9]{0,9})\Z")
_CHUNK_SIZE = re.compile(rb"(?:0|[1-9A-Fa-f][0-9A-Fa-f]*)\Z")
_ALLOWED_TRAILERS = frozenset()
_ALLOWED_CONTENT_TYPES = frozenset(
    {
        (b"application/json", ()),
        (b"application/json", ((b"charset", b"utf-8"),)),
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
_REPLY_STATUSES = {
    ("browser-channel-key", "GET"): frozenset({200, 409}),
    ("browser-channel-key", "PUT"): frozenset({200, 409}),
    ("browser-channel-key", "POST"): frozenset({200, 409}),
    ("browser-link/authorization", "POST"): frozenset({200, 403}),
}
@dataclass(frozen=True)
class Response:
    status: int
    payload: object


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


def _field_value(raw: bytes) -> bytes:
    if any(byte != 0x09 and not 0x20 <= byte <= 0x7E for byte in raw):
        raise ValueError("Browser account response contains a malformed header")
    return raw.strip(b" \t")


def _field_token(value: bytes, *, field: str) -> bytes:
    if not _TOKEN.fullmatch(value):
        raise ValueError(f"Browser account response has an invalid {field}")
    return value.lower()


def _field_decimal(value: bytes, *, field: str) -> int:
    if not _DECIMAL.fullmatch(value):
        raise ValueError(f"Browser account response has an invalid {field}")
    return int(value)


def _headers(reader: _Reader, *, trailer: bool = False) -> dict[str, bytes]:
    result: dict[str, bytes] = {}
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
        try:
            name = raw_name.decode("ascii").lower()
        except UnicodeDecodeError:
            raise ValueError("Browser account response contains a malformed header") from None
        value = _field_value(raw_value)
        if trailer and name not in _ALLOWED_TRAILERS:
            raise ValueError("Browser account response contains an unsupported trailer")
        if name in result:
            raise ValueError("Browser account response contains an ambiguous repeated header")
        result[name] = value


def _declared_trailers(headers: dict[str, bytes]) -> frozenset[str]:
    value = headers.get("trailer")
    if value is None:
        return frozenset()
    declared: set[str] = set()
    for raw_name in value.split(b","):
        encoded = _field_value(raw_name)
        if not encoded:
            raise ValueError("Browser account response declares an invalid trailer")
        name = _field_token(encoded, field="trailer").decode("ascii")
        if name not in _ALLOWED_TRAILERS or name in declared:
            raise ValueError("Browser account response declares an invalid trailer")
        declared.add(name)
    return frozenset(declared)


def _content_type(value: bytes) -> tuple[bytes, tuple[tuple[bytes, bytes], ...]]:
    parts = value.split(b";")
    media_type = _field_value(parts[0])
    kind, separator, subtype = media_type.partition(b"/")
    if (
        separator != b"/"
        or not _TOKEN.fullmatch(kind)
        or not _TOKEN.fullmatch(subtype)
    ):
        raise ValueError("Browser account response has an invalid content type")
    normalized_media_type = kind.lower() + b"/" + subtype.lower()
    parameters: list[tuple[bytes, bytes]] = []
    names: set[bytes] = set()
    for raw_parameter in parts[1:]:
        name, separator, raw_value = _field_value(raw_parameter).partition(b"=")
        name = _field_value(name)
        parameter_value = _field_value(raw_value)
        if (
            separator != b"="
            or not name
            or not parameter_value
            or not _TOKEN.fullmatch(name)
            or not _TOKEN.fullmatch(parameter_value)
            or name.lower() in names
        ):
            raise ValueError("Browser account response has an invalid content type")
        normalized_name = name.lower()
        names.add(normalized_name)
        parameters.append((normalized_name, parameter_value.lower()))
    return normalized_media_type, tuple(parameters)


def _fixed_body(reader: _Reader, value: bytes, *, limit: int) -> bytes:
    length = _field_decimal(value, field="content length")
    if length > limit:
        raise ValueError("Browser account response exceeds its size limit")
    return reader.exact(length)


def _chunked_body(reader: _Reader, headers: dict[str, bytes], *, limit: int) -> bytes:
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


def _parse_json(raw: bytes) -> object:
    def unique(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("Browser account response repeats a JSON field")
        return result

    def reject_constant(_value):
        raise ValueError("Browser account response uses a non-JSON number")

    return json.loads(
        raw.decode("utf-8"),
        object_pairs_hook=unique,
        parse_constant=reject_constant,
    )


def _response(
    sock: socket.socket,
    deadline: float,
    *,
    limit: int,
    allowed_statuses: frozenset[int],
) -> Response:
    reader = _Reader(sock, deadline)
    match = _STATUS.fullmatch(reader.line())
    if match is None:
        raise ValueError("Browser account response has an invalid status line")
    minor_version = int(match.group(1))
    status = int(match.group(2))
    if status < 200:
        raise ValueError("Browser account response contains an unsupported interim status")
    if status not in allowed_statuses:
        raise ValueError("Browser account response has an unsupported status")
    headers = _headers(reader)
    content_type = headers.get("content-type")
    if content_type is None or _content_type(content_type) not in _ALLOWED_CONTENT_TYPES:
        raise ValueError("Browser account response is not JSON")
    content_encoding = headers.get("content-encoding")
    if (
        content_encoding is not None
        and _field_token(content_encoding, field="content encoding") != b"identity"
    ):
        raise ValueError("Browser account response has an unsupported content encoding")
    age = headers.get("age")
    if age is not None and _field_decimal(age, field="age") != 0:
        raise ValueError("Browser account response is stale")
    lengths = headers.get("content-length")
    encodings = headers.get("transfer-encoding")
    if (lengths is None) == (encodings is None):
        raise ValueError("Browser account response has ambiguous framing")
    if lengths is not None:
        if "trailer" in headers:
            raise ValueError("Browser account fixed response declares trailers")
        raw = _fixed_body(reader, lengths, limit=limit)
    else:
        if minor_version == 0:
            raise ValueError("Browser account HTTP/1.0 response uses transfer encoding")
        if _field_token(encodings, field="transfer encoding") != b"chunked":
            raise ValueError("Browser account response has an invalid transfer encoding")
        raw = _chunked_body(reader, headers, limit=limit)
    try:
        payload = _parse_json(raw)
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise ValueError("Browser account response contains invalid JSON") from None
    if not isinstance(payload, dict) or not payload:
        raise ValueError("Browser account response is not a nonempty JSON object")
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
        "Accept-Encoding: identity",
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


def request(
    config: V2Config,
    method: str,
    suffix: str,
    payload: dict | None = None,
    *,
    timeout: float = 5.0,
) -> Response:
    """Send once after connect; only pre-write connect failures may try another address."""

    credentials = request_credentials(config.remote_access.vibe_cloud)
    if not credentials:
        raise ValueError("Missing browser account credentials")
    base, instance, secret = credentials
    target, _ = remote_access._normalize_pairing_backend_url(base)
    if target is None or instance in {".", ".."}:
        raise ValueError("Invalid browser account issuer")
    proxy = remote_access._validated_backend_proxy_url(target.base_url)
    if target.requires_proxy and not proxy:
        raise ValueError("Browser account issuer unavailable")
    if proxy and urlsplit(proxy).scheme.lower() == "https":
        raise RuntimeError("unsupported_https_proxy_transport")
    normalized_suffix = suffix.strip("/")
    try:
        reply_limit = _REPLY_LIMITS[normalized_suffix]
        allowed_statuses = _REPLY_STATUSES[(normalized_suffix, method)]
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
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Browser account request timed out")
            connection.sock.settimeout(remaining)
            connection.sock.sendall(wire)
            return _response(
                connection.sock,
                deadline,
                limit=reply_limit,
                allowed_statuses=allowed_statuses,
            )
        finally:
            connection.close()
    if last_connect_error is not None:
        raise OSError("Browser account issuer unavailable") from last_connect_error
    raise ValueError("Browser account issuer unavailable")
