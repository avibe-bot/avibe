"""What this computer asks of its own listeners never goes through a proxy that is set for the network."""

from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import threading
from types import SimpleNamespace

import pytest

from vibe import cloudflare_network, remote_access, runtime, tunnel_quality


@pytest.fixture
def listener(monkeypatch):
    """A real listener on this computer, beside a proxy for the network that nobody answers at."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = json.dumps({"connections": [{"edgeAddress": "198.41.192.47", "isConnected": True}]}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()
    thread.join()


def test_a_local_listener_is_asked_without_the_proxy(listener):
    assert tunnel_quality.local_get(f"{listener}/ready", timeout=2).ok


def test_the_page_of_this_computer_counts_as_healthy_behind_a_proxy(listener, monkeypatch):
    monkeypatch.setattr(remote_access, "origin_service_for_pairing", lambda config: listener)
    assert remote_access._local_ui_healthy(SimpleNamespace()) is True


def test_the_connector_names_its_edges_behind_a_proxy(listener):
    cloudflare_network._DIAG_CACHE.clear()
    assert cloudflare_network.tunnel_edge_ips(listener) == ["198.41.192.47"]


@pytest.mark.parametrize("gone", [True, False])
def test_an_avibe_that_does_not_answer_is_waited_for_only_while_it_starts(listener, monkeypatch, gone):
    asked = []

    def address(_config):
        asked.append(1)
        return listener if len(asked) > 2 else "http://127.0.0.1:9"

    monkeypatch.setattr(remote_access, "origin_service_for_pairing", address)
    monkeypatch.setattr(runtime, "recorded_ui_is_gone", lambda: gone)

    assert remote_access.avibe_answers() is not gone
    assert len(asked) == (1 if gone else 3)


def test_an_avibe_that_never_answers_is_not_waited_for_without_end(monkeypatch):
    monkeypatch.setattr(remote_access, "origin_service_for_pairing", lambda _config: "http://127.0.0.1:9")
    monkeypatch.setattr(runtime, "recorded_ui_is_gone", lambda: False)

    assert remote_access.avibe_answers(within=0.6) is False
