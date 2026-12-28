from __future__ import annotations

import json
import socket
import threading
import time
from dataclasses import dataclass

import pytest

from config.v2_config import V2Config
from vibe import browser_account_transport as transport
from vibe import remote_access


def _fixed(body: bytes, *, status: int = 200, headers: bytes = b"") -> bytes:
    return (
        f"HTTP/1.1 {status} Test\r\n".encode()
        + b"Content-Type: application/json\r\n"
        + f"Content-Length: {len(body)}\r\n".encode()
        + headers
        + b"\r\n"
        + body
    )


def _chunked(body: bytes, *, trailer_header: bytes = b"", trailers: bytes = b"") -> bytes:
    first = max(1, len(body) // 2)
    chunks = (body[:first], body[first:])
    encoded = b"".join(
        f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n"
        for chunk in chunks
        if chunk
    )
    return (
        b"HTTP/1.1 200 Test\r\n"
        b"Content-Type: application/json\r\n"
        b"Transfer-Encoding: chunked\r\n"
        + trailer_header
        + b"\r\n"
        + encoded
        + b"0\r\n"
        + trailers
        + b"\r\n"
    )


class _Server:
    def __init__(self, response: bytes | None, *, pause: float = 0.0) -> None:
        self.listener = socket.socket()
        self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen()
        self.listener.settimeout(0.1)
        self.address = self.listener.getsockname()
        self.response = response
        self.pause = pause
        self.requests: list[bytes] = []
        self.accepted = 0
        self.stopped = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self) -> None:
        try:
            while not self.stopped.is_set():
                try:
                    client, _ = self.listener.accept()
                except (OSError, socket.timeout):
                    continue
                self.accepted += 1
                client.settimeout(0.2)
                received = bytearray()
                try:
                    while True:
                        try:
                            block = client.recv(4096)
                        except socket.timeout:
                            break
                        if not block:
                            break
                        received.extend(block)
                        if b"\r\n\r\n" in received:
                            head, body = received.split(b"\r\n\r\n", 1)
                            length = 0
                            for line in head.split(b"\r\n")[1:]:
                                if line.lower().startswith(b"content-length:"):
                                    length = int(line.split(b":", 1)[1].strip())
                            if len(body) >= length:
                                break
                    self.requests.append(bytes(received))
                    if self.pause:
                        time.sleep(self.pause)
                    if self.response is not None:
                        client.sendall(self.response)
                except OSError:
                    self.requests.append(bytes(received))
                finally:
                    client.close()
                if self.response is not None:
                    return
        finally:
            self.listener.close()

    def close(self) -> None:
        self.stopped.set()
        self.listener.close()
        self.thread.join(timeout=1)

    def __enter__(self) -> _Server:
        return self

    def __exit__(self, *_args) -> None:
        self.close()


@dataclass
class _Connection:
    address: tuple[str, int]
    fail_connect: bool = False
    sock: socket.socket | None = None
    connected: bool = False

    def connect(self) -> None:
        self.connected = True
        if self.fail_connect:
            raise OSError("connect failed before write")
        self.sock = socket.create_connection(self.address, timeout=1)

    def close(self) -> None:
        if self.sock is not None:
            self.sock.close()


class _PartialSocket:
    def __init__(self, sock: socket.socket) -> None:
        self.sock = sock

    def settimeout(self, value: float) -> None:
        self.sock.settimeout(value)

    def sendall(self, data: bytes) -> None:
        self.sock.sendall(data[:24])
        raise OSError("connection lost after a possible write")

    def recv(self, size: int) -> bytes:
        return self.sock.recv(size)

    def close(self) -> None:
        self.sock.close()


class _PartialConnection(_Connection):
    def connect(self) -> None:
        super().connect()
        self.sock = _PartialSocket(self.sock)


@pytest.fixture
def paired_config(monkeypatch, tmp_path) -> V2Config:
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    for name in (
        "HTTPS_PROXY",
        "https_proxy",
        "ALL_PROXY",
        "all_proxy",
        "NO_PROXY",
        "no_proxy",
    ):
        monkeypatch.delenv(name, raising=False)
    config = V2Config.default()
    cloud = config.remote_access.vibe_cloud
    cloud.enabled = True
    cloud.backend_url = "https://backend.test"
    cloud.instance_id = "instance-1"
    cloud.instance_secret = "device-secret"
    config.save()
    return V2Config.load(recover=False)


def _route(monkeypatch, server: _Server, connections=None) -> None:
    target = remote_access._ValidatedPairingBackend(
        base_url="https://backend.test",
        hostname="backend.test",
        port=443,
        host_header="backend.test",
        connect_hosts=("first.test", "second.test"),
    )
    monkeypatch.setattr(
        remote_access,
        "_normalize_pairing_backend_url",
        lambda _url: (target, None),
    )
    monkeypatch.setattr(remote_access, "_validated_backend_proxy_url", lambda _url: None)
    if connections is None:
        connections = [_Connection(server.address)]
    monkeypatch.setattr(
        remote_access,
        "_validated_backend_connections",
        lambda *_args: iter(connections),
    )


@pytest.mark.parametrize(
    "response",
    [
        _fixed(b'{"ok":true}'),
        _chunked(b'{"ok":true}'),
        _chunked(
            b'{"ok":true}',
            trailer_header=b"Trailer: X-Trace\r\n",
            trailers=b"X-Trace: complete\r\n",
        ),
    ],
    ids=["fixed", "chunked", "declared-trailer"],
)
def test_get_put_and_post_accept_only_complete_frames(
    paired_config,
    monkeypatch,
    response,
) -> None:
    for method in ("GET", "PUT", "POST"):
        with _Server(response) as server:
            _route(monkeypatch, server)
            result = transport.request(
                paired_config,
                method,
                "browser-channel-key",
                None if method == "GET" else {"method": method},
            )
            assert result.status == 200 and result.payload == {"ok": True}
            assert server.requests[0].startswith(
                method.encode()
                + b" /api/v1/instances/instance-1/browser-channel-key HTTP/1.1\r\n"
            )


@pytest.mark.parametrize(
    "response",
    [
        (
            b"HTTP/1.1 200 Test\r\n"
            b"Content-Type: application/json\r\n"
            b"Content-Length: 20\r\n\r\n"
            b'{"ok":true}'
        ),
        (
            b"HTTP/1.1 200 Test\r\n"
            b"Content-Type: application/json\r\n"
            b"Transfer-Encoding: chunked\r\n\r\n"
            b'b\r\n{"ok":true}\r\n'
        ),
        (
            b"HTTP/1.1 200 Test\r\n"
            b"Content-Type: application/json\r\n"
            b"Transfer-Encoding: chunked\r\n\r\n"
            b'b\r\n{"ok":true}\r\n0\r\n'
        ),
    ],
    ids=["fixed-early-end", "valid-json-prefix", "missing-final-separator"],
)
def test_early_end_or_valid_json_prefix_is_unknown(
    paired_config,
    monkeypatch,
    response,
) -> None:
    with _Server(response) as server:
        _route(monkeypatch, server)
        with pytest.raises(ValueError):
            transport.request(
                paired_config,
                "GET",
                "browser-channel-key",
            )


@pytest.mark.parametrize(
    "response",
    [
        (
            b"HTTP/1.1 200 Test\r\n"
            b"Content-Type: application/json\r\n"
            b"Transfer-Encoding: chunked\r\n"
            b"Trailer: X-Trace\r\n\r\n"
            b"b\r\n{\"ok\":true}\r\n0\r\n"
            b"bad trailer\r\n\r\n"
        ),
        (
            b"HTTP/1.1 200 Test\r\n"
            b"Content-Type: application/json\r\n"
            b"Transfer-Encoding: chunked\r\n\r\n"
            b"b\r\n{\"ok\":true}\r\n0\r\n"
            b"Content-Length: 11\r\n\r\n"
        ),
        (
            b"HTTP/1.1 200 Test\r\n"
            b"Content-Type: application/json\r\n"
            b"Transfer-Encoding: chunked\r\n\r\n"
            b"b\r\n{\"ok\":true}\r\n0\r\n\n"
        ),
    ],
    ids=["malformed", "forbidden-content-length", "bare-lf-final-separator"],
)
def test_bad_or_forbidden_trailers_are_unknown(
    paired_config,
    monkeypatch,
    response,
) -> None:
    with _Server(response) as server:
        _route(monkeypatch, server)
        with pytest.raises(ValueError):
            transport.request(
                paired_config,
                "GET",
                "browser-channel-key",
            )


@pytest.mark.parametrize(
    "headers",
    [
        b"Content-Length: 11\r\nContent-Length: 11\r\n",
        b"Content-Length: 11\r\nTransfer-Encoding: chunked\r\n",
        b"Transfer-Encoding: gzip, chunked\r\n",
        b"Content-Length: 011\r\n",
    ],
    ids=["duplicate-length", "length-and-transfer", "multiple-codings", "noncanonical-length"],
)
def test_ambiguous_framing_headers_are_unknown(
    paired_config,
    monkeypatch,
    headers,
) -> None:
    response = (
        b"HTTP/1.1 200 Test\r\n"
        b"Content-Type: application/json\r\n"
        + headers
        + b"\r\n"
        + b'{"ok":true}'
    )
    with _Server(response) as server:
        _route(monkeypatch, server)
        with pytest.raises(ValueError):
            transport.request(
                paired_config,
                "GET",
                "browser-channel-key",
            )


def test_http_1_0_transfer_encoding_is_unknown(
    paired_config,
    monkeypatch,
) -> None:
    response = _chunked(b'{"ok":true}').replace(b"HTTP/1.1", b"HTTP/1.0", 1)
    with _Server(response) as server:
        _route(monkeypatch, server)
        with pytest.raises(ValueError):
            transport.request(
                paired_config,
                "GET",
                "browser-channel-key",
            )


def test_live_authority_or_endpoint_veto_after_connect_sends_nothing(
    paired_config,
    monkeypatch,
) -> None:
    first = _Connection(("127.0.0.1", 1))
    second = _Connection(("127.0.0.1", 1))
    with _Server(_fixed(b'{"ok":true}')) as server:
        first.address = server.address
        second.address = server.address
        _route(monkeypatch, server, [first, second])

        def veto() -> None:
            raise OSError("owner, Controller, or endpoint snapshot changed")

        with transport.recheck_before_send(veto), pytest.raises(OSError):
            transport.request(
                paired_config,
                "PUT",
                "browser-channel-key",
                {"loopback_port": 15130},
            )
        deadline = time.monotonic() + 1
        while not server.requests and time.monotonic() < deadline:
            time.sleep(0.01)
        assert server.accepted == 1
        assert server.requests == [b""]
        assert first.connected and not second.connected


def test_pairing_change_during_connect_sends_nothing(
    paired_config,
    monkeypatch,
) -> None:
    class PairingChangingConnection(_Connection):
        def connect(self) -> None:
            super().connect()
            changed = V2Config.load(recover=False)
            changed.remote_access.vibe_cloud.instance_secret = "replacement-secret"
            changed.save()

    with _Server(_fixed(b'{"ok":true}')) as server:
        connection = PairingChangingConnection(server.address)
        _route(monkeypatch, server, [connection])
        with pytest.raises(ValueError):
            transport.request(
                paired_config,
                "GET",
                "browser-channel-key",
            )
        deadline = time.monotonic() + 1
        while not server.requests and time.monotonic() < deadline:
            time.sleep(0.01)
        assert server.requests == [b""]


def test_address_fallback_stops_after_the_first_possible_write(
    paired_config,
    monkeypatch,
) -> None:
    with _Server(_fixed(b'{"ok":true}')) as server:
        failed = _Connection(server.address, fail_connect=True)
        connected = _Connection(server.address)
        _route(monkeypatch, server, [failed, connected])
        result = transport.request(
            paired_config,
            "GET",
            "browser-channel-key",
        )
        assert result.payload == {"ok": True}
        assert failed.connected and connected.connected
        assert len(server.requests) == 1

    with _Server(_fixed(b'{"ok":true}')) as server:
        partial = _PartialConnection(server.address)
        forbidden_retry = _Connection(server.address)
        _route(monkeypatch, server, [partial, forbidden_retry])
        with pytest.raises(OSError):
            transport.request(
                paired_config,
                "PUT",
                "browser-channel-key",
                {"public_key": "key"},
            )
        assert partial.connected and not forbidden_retry.connected


def test_response_time_and_size_are_bounded(
    paired_config,
    monkeypatch,
) -> None:
    with _Server(None, pause=0.2) as server:
        _route(monkeypatch, server)
        started = time.monotonic()
        with pytest.raises(TimeoutError):
            transport.request(
                paired_config,
                "GET",
                "browser-channel-key",
                timeout=0.05,
            )
        assert time.monotonic() - started < 0.5

    oversized = b"x" * 4097
    with _Server(_fixed(oversized)) as server:
        _route(monkeypatch, server)
        with pytest.raises(ValueError, match="size limit"):
            transport.request(
                paired_config,
                "GET",
                "browser-channel-key",
            )


def test_authorization_response_allows_supported_group_claims_with_a_separate_bound(
    paired_config,
    monkeypatch,
) -> None:
    group_ids = [f"group-{index:03d}-" + ("x" * 190) for index in range(256)]
    expected = {
        "vibe_instance_id": "instance-1",
        "vibe_instance_role": "viewer",
        "vibe_instance_access_source": "organization_group",
        "vibe_instance_authorization_revision": 1,
        "vibe_organization_id": "org-1",
        "vibe_organization_member_id": "member-1",
        "vibe_organization_role": "member",
        "vibe_group_ids": group_ids,
    }
    body = json.dumps(expected, separators=(",", ":")).encode()
    assert len(body) > 4096

    with _Server(_fixed(body)) as server:
        _route(monkeypatch, server)
        response = transport.request(
            paired_config,
            "POST",
            "browser-link/authorization",
            {"sub": "member-1"},
        )
        assert response.payload == expected
        claims = remote_access.session_claims_from_oidc(
            paired_config,
            response.payload,
        )
        assert claims["vibe_group_ids"] == group_ids

    with _Server(_fixed(body)) as server:
        _route(monkeypatch, server)
        with pytest.raises(ValueError):
            transport.request(
                paired_config,
                "PUT",
                "browser-channel-key",
                {"public_key": "key"},
            )

    with _Server(_fixed(b"x" * ((64 * 1024) + 1))) as server:
        _route(monkeypatch, server)
        with pytest.raises(ValueError):
            transport.request(
                paired_config,
                "POST",
                "browser-link/authorization",
                {"sub": "member-1"},
            )


def test_https_proxy_fails_closed_without_proxy_or_direct_connection(
    paired_config,
    monkeypatch,
) -> None:
    with _Server(None) as proxy, _Server(_fixed(b'{"ok":true}')) as account:
        target = remote_access._ValidatedPairingBackend(
            base_url="https://backend.test",
            hostname="backend.test",
            port=account.address[1],
            host_header=f"backend.test:{account.address[1]}",
            connect_hosts=("127.0.0.1",),
        )
        monkeypatch.setattr(
            remote_access,
            "_normalize_pairing_backend_url",
            lambda _url: (target, None),
        )
        monkeypatch.setattr(
            remote_access,
            "_validated_backend_proxy_url",
            lambda _url: f"https://127.0.0.1:{proxy.address[1]}",
        )

        with pytest.raises(RuntimeError):
            transport.request(
                paired_config,
                "GET",
                "browser-channel-key",
            )
        time.sleep(0.05)
        assert proxy.accepted == 0
        assert account.accepted == 0
