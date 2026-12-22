"""Exercise the live request boundaries, not just mocked HTTP responses."""

import gc
import threading
import weakref
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest
import requests

from vibe import control_http, permissions, remote_access


def test_worker_exit_closes_both_adapters_without_retaining_session(monkeypatch):
    adapters = []
    closed = []
    refs = []
    original = requests.adapters.HTTPAdapter.close

    def close(adapter):
        closed.append(adapter)
        original(adapter)

    def worker():
        session = control_http._session()
        adapters.extend(session.adapters.values())
        refs.append(weakref.ref(session))

    monkeypatch.setattr(requests.adapters.HTTPAdapter, 'close', close)
    thread = threading.Thread(target=worker)
    thread.start()
    thread.join()
    gc.collect()
    assert refs[0]() is None
    assert len(adapters) == 2
    assert all(closed.count(adapter) == 1 for adapter in adapters)


def test_control_requests_reuse_tcp_not_credentials(monkeypatch):
    monkeypatch.setenv('NO_PROXY', '127.0.0.1')
    monkeypatch.setenv('no_proxy', '127.0.0.1')
    seen = []
    sessions = []
    send = requests.Session.send

    def record(session, request, **kwargs):
        sessions.append(session)
        assert session.trust_env and kwargs['verify'] is not False
        assert not kwargs['allow_redirects']
        response = send(session, request, **kwargs)
        assert not session.cookies
        return response

    class Handler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'

        def do_POST(self):
            self.rfile.read(int(self.headers.get('Content-Length', 0)))
            seen.append((self.client_address, self.headers))
            self.send_response(302 if self.path == '/redirect' else 200)
            self.send_header('Set-Cookie', 'unexpected=secret; Path=/')
            self.send_header('Content-Length', '2')
            self.end_headers()
            self.wfile.write(b'{}')

        do_GET = do_POST
        do_PUT = do_POST

    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        url = f'http://127.0.0.1:{server.server_port}'
        cloud = SimpleNamespace(backend_url=url, instance_id='paired', instance_secret='second',
                                runtime_credentials=lambda: (url, 'paired', 'first'))
        config = SimpleNamespace(remote_access=SimpleNamespace(vibe_cloud=cloud))
        monkeypatch.setattr(requests.Session, 'send', record)
        try:
            permissions._backend_request(config, lambda: config, 'GET', '')
            remote_access._device_json_request(config, 'PUT', 'acl', {})
            remote_access._json_request(url + '/status', {}, headers={'Authorization': 'Bearer fixture'})
            with pytest.raises(remote_access.BackendRequestError):
                remote_access._json_request(url + '/redirect', {})
            assert len({peer for peer, _ in seen}) == 1
            assert [h.get('X-Vibe-Device-Secret') for _, h in seen] == ['first', 'second', None, None]
            assert [h.get('Authorization') for _, h in seen] == [None, None, 'Bearer fixture', None]
            assert not any('Cookie' in h for _, h in seen)
        finally:
            for session in set(sessions):
                session.close()
            server.shutdown()
            thread.join()
