"""Loopback-only HTTPS fixture for the real share control and iOS isolated reads.

Run a local Vite server, then pass --vite-port, --port, --cert and --key.
Trust the certificate only in a disposable simulator. No real account is used.
"""
import argparse
import http.client
import json
import ssl
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

parser = argparse.ArgumentParser(__doc__)
parser.add_argument("--port", type=int, required=True)
parser.add_argument("--vite-port", type=int, required=True)
parser.add_argument("--cert", required=True)
parser.add_argument("--key", required=True)
args = parser.parse_args()
origin = f"https://127.0.0.1:{args.port}"
page = {"session_id": "home-fixture", "title": "Private Show fixture", "visibility": "private",
        "active_url": origin + "/show/home-fixture/", "public_url": origin + "/show/home-fixture/",
        "share_id": None, "url_available": True, "offline": False}
access = {"can_use": True, "can_manage": False, "can_publish_public": False}

class Handler(BaseHTTPRequestHandler):
    def send(self, status, body, kind="application/json", headers=()):
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path.startswith("/api/show-pages"):
            if "fixture_session=synthetic" not in self.headers.get("Cookie", ""):
                self.send(401, b'{"error":"test login required"}')
                return
            value = access if path.endswith("/access") else page
            if path == "/api/show-pages":
                value = {"pages": [page]}
            self.send(200, json.dumps(value).encode())
        elif path.startswith("/api/"):
            self.send(200, b'{"ok":true,"bots":[],"sessions":[]}')
        elif path == "/show/home-fixture/":
            # Synthetic Safari authentication is deliberately independent of WK.
            # This consumer verifies the selected address and Safari UI, not real SSO.
            self.send(200, b'<!doctype html><html><head><meta name="viewport" content="width=device-width,initial-scale=1"><title>Home fixture</title><link rel="manifest" href="/home.webmanifest"></head><body><h1>CURRENT PRIVATE SHOW home-fixture</h1><p>/show/home-fixture/</p></body></html>', "text/html")
        elif path == "/home.webmanifest":
            self.send(200, json.dumps({"name":"Home fixture", "start_url":"/show/home-fixture/", "display":"standalone"}).encode(), "application/manifest+json")
        else:
            connection = http.client.HTTPConnection("127.0.0.1", args.vite_port, timeout=30)
            connection.request("GET", self.path)
            response = connection.getresponse()
            headers = [("Set-Cookie", "fixture_session=synthetic; HttpOnly; Secure; SameSite=Lax; Path=/")]
            self.send(response.status, response.read(), response.getheader("Content-Type", "text/plain"), headers)
            connection.close()

ThreadingHTTPServer.request_queue_size = 128
server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
context.load_cert_chain(args.cert, args.key)
server.socket = context.wrap_socket(server.socket, server_side=True)
print(f"READY {origin}/e2e/show-home-native/fixture.html", flush=True)
server.serve_forever()
