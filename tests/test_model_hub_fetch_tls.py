"""WF-LOCAL-004: original SNI and real HTTP/2 on both numeric-pinned paths."""
from collections import deque
from datetime import datetime, timedelta, timezone
import socket
import ssl
import threading
import time

import pytest

from core.web_fetch_worker import transport
from core.web_fetch_worker.policy import CheckedTarget, FetchURL


@pytest.fixture
def h2_server(tmp_path, monkeypatch):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID
    from h2.config import H2Configuration
    from h2.connection import H2Connection
    from h2.events import RequestReceived, StreamEnded

    t0 = time.monotonic()
    timeline: list[tuple[float, str]] = []
    curl_debug: deque[tuple[float, str]] = deque(maxlen=40)
    state = {"failed": False}

    def mark(label: str) -> None:
        timeline.append((time.monotonic() - t0, label))

    def record_curl_text(data: bytes) -> None:
        text = data.decode("latin-1", "replace").rstrip()
        if text:
            curl_debug.append((time.monotonic() - t0, f"curl: {text}"))

    mark("fixture_start")
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "public.example")])
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(days=1))
            .not_valid_after(now + timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName("public.example")]), critical=False)
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True).sign(key, hashes.SHA256()))
    cert_path, key_path = tmp_path / "cert.pem", tmp_path / "key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    mark("cert_written")
    monkeypatch.setattr(transport.certifi, "where", lambda: str(cert_path))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert_path, key_path)
    context.set_alpn_protocols(["h2"])
    sni, requests, errors = [], [], []

    def on_sni(_sock, hostname, _ctx):
        mark(f"server_sni({hostname!r})")
        sni.append(hostname)

    context.set_servername_callback(on_sni)
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    listener.settimeout(5)
    port = listener.getsockname()[1]
    mark(f"server_listening(port={port})")

    def serve():
        mark("server_thread_enter")
        responded = False
        try:
            mark("server_before_accept")
            raw, peer = listener.accept()
            mark(f"server_after_accept(peer={peer})")
            with context.wrap_socket(raw, server_side=True) as connection:
                mark(f"server_after_wrap(alpn={connection.selected_alpn_protocol()!r}, ver={connection.version()!r})")
                connection.settimeout(5)
                assert connection.selected_alpn_protocol() == "h2"
                h2 = H2Connection(config=H2Configuration(client_side=False))
                h2.initiate_connection()
                connection.sendall(h2.data_to_send())
                while data := connection.recv(65536):
                    for event in h2.receive_data(data):
                        if isinstance(event, RequestReceived):
                            mark("server_h2_request")
                            requests.append(dict(event.headers))
                        if isinstance(event, StreamEnded):
                            h2.send_headers(event.stream_id, [(":status", "200"), ("content-type", "text/plain")])
                            h2.send_data(event.stream_id, b"HTTP/2 pinned document", end_stream=True)
                            connection.sendall(h2.data_to_send())
                            responded = True
                            mark("server_h2_responded")
                            # Drain the client's SETTINGS/window updates until
                            # it closes. Closing with unread TLS bytes can reset
                            # the socket and discard the response on Windows.
                    connection.sendall(h2.data_to_send())
        except (ConnectionResetError, ssl.SSLEOFError) as error:
            mark(f"server_eof({error!r}, responded={responded})")
            if not responded:
                errors.append(error)
        except Exception as error:
            mark(f"server_exc({error!r})")
            errors.append(error)
        finally:
            mark("server_thread_exit")

    thread = threading.Thread(target=serve)
    thread.start()
    mark("server_thread_started")
    try:
        yield port, sni, requests, mark, record_curl_text, state
    finally:
        thread.join(6)
        mark(f"fixture_after_join(alive={thread.is_alive()})")
        listener.close()
        if state["failed"] or errors or thread.is_alive():
            combined = sorted((*timeline, *curl_debug), key=lambda item: item[0])
            print("h2_server failure trace:")
            for rel, msg in combined:
                print(f"  +{rel * 1000:8.2f}ms  {msg}")
        assert not thread.is_alive()
        assert not errors


@pytest.mark.parametrize("native", [True, False])
def test_tls_sni_and_http2_preserve_original_host(request, monkeypatch, native):
    if native:
        pytest.importorskip("curl_cffi")
    port, sni, requests, mark, record_curl_text, state = request.getfixturevalue("h2_server")
    if native:
        from curl_cffi import CurlOpt
        import curl_cffi.requests as curl_requests

        real_session = curl_requests.Session

        def traced_session(*args, **kwargs):
            options = kwargs.get("curl_options")
            if isinstance(options, dict) and CurlOpt.DEBUGFUNCTION in options:
                real_debug = options[CurlOpt.DEBUGFUNCTION]
                options = dict(options)

                def wrapped_debug(kind, data):
                    if kind == 0:  # CURLINFO_TEXT only; never log headers or payload bytes.
                        record_curl_text(data)
                    return real_debug(kind, data)

                options[CurlOpt.DEBUGFUNCTION] = wrapped_debug
                kwargs = {**kwargs, "curl_options": options}
            return real_session(*args, **kwargs)

        monkeypatch.setattr(curl_requests, "Session", traced_session)

    address = FetchURL(f"https://public.example:{port}/doc", "public.example", port, "https", False)
    # Only this fixture may create a loopback CheckedTarget.
    target = CheckedTarget(address, ("127.0.0.1",))
    headers = transport.request_headers(degraded=not native, locale="en", previous_origin=None, target=target)
    try:
        mark("client_before_hop")
        # Allow the full 5 s connect/TLS budget plus time for the HTTP/2 exchange.
        result = (transport.curl_hop if native else transport.httpx_hop)(
            target, headers, transport.TransferBudget(), 10, lambda: mark("client_on_sent")
        )
        mark(f"client_after_hop(status={result.status})")
        assert result.body == b"HTTP/2 pinned document"
        assert sni == ["public.example"]
        assert requests[0][b":authority"] == f"public.example:{port}".encode()
    except BaseException as exc:
        state["failed"] = True
        mark(f"client_exc({exc!r})")
        raise
