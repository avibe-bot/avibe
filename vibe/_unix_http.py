"""One-shot HTTP/1.1 exchanges on already verified local controller sockets."""

from __future__ import annotations

from dataclasses import dataclass
from http.client import HTTPConnection, HTTPMessage
import json
from pathlib import Path
import socket
from typing import Any


@dataclass(frozen=True)
class UnixResponse:
    status_code: int
    headers: HTTPMessage
    content: bytes

    def json(self) -> Any:
        return json.loads(self.content)


class UnixHTTPConnection(HTTPConnection):
    # Connect explicitly so that failures before submission are distinguishable
    # from a lost response. Never reconnect or replay a partially sent request.
    auto_open = False

    def __init__(self, path: Path, connect_timeout: float, timeout: float | None) -> None:
        super().__init__("localhost", timeout=timeout)
        self.path = path
        self.connect_timeout = connect_timeout

    def connect(self) -> None:
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.connect_timeout)
        self.sock.connect(str(self.path))
        self.sock.settimeout(self.timeout)

    def exchange(self, method: str, path: str, content: bytes | None, headers: dict[str, str]) -> UnixResponse:
        self.request(method, path, body=content, headers={**headers, "Connection": "close"})
        with self.getresponse() as response:
            return UnixResponse(response.status, response.headers, response.read())
