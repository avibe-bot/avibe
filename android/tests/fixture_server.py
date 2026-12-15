#!/usr/bin/env python3
"""Serve the loopback-only Android shell acceptance fixture."""

import json
from html import escape
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread
from urllib.parse import parse_qs, urlencode, urlsplit

HOST = "127.0.0.1"
INSTANCE = 48651
AUTH = 48652
EXTERNAL = 48653
BROWSER_MODE = 48654
INSTANCE_PORTS = {INSTANCE, BROWSER_MODE}
FIXTURE_CODE = "123456"
BRIDGE_FIXTURE_PATH = Path(__file__).resolve().parents[2] / "tests/fixtures/native_bridge_v1.json"
BRIDGE_FIXTURE = json.loads(BRIDGE_FIXTURE_PATH.read_text(encoding="utf-8"))

STYLE = """
:root { color-scheme: light dark; font: 100% system-ui; }
body { margin: 2rem auto; max-width: 32rem; padding: 0 1.25rem; }
h1 { margin-top: 1.5rem; }
a, button { display: block; width: fit-content; margin: 1rem 0; padding: .5rem 0; }
button { padding: .5rem 1rem; }
input { font: inherit; display: block; margin-top: .4rem; }
iframe { height: 0; width: 0; border: 0; }
"""


def origin(port: int) -> str:
    return f"http://{HOST}:{port}"


def document(title: str, body: str, script: str = "") -> str:
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{escape(title)}</title><style>{STYLE}</style>
<script>window.bridgeAtDocumentStart = window.avibeNative;</script>
{f"<script>{script}</script>" if script else ""}
</head><body><main><h1>{escape(title)}</h1>{body}</main></body></html>"""


CHAT_SCRIPT = f"const bridgeFixture = {json.dumps(BRIDGE_FIXTURE)};\n" + """
async function rejectsWithCode(native, { request, errorCode }) {
  try {
    await native.call(request.method, request.params);
    return false;
  } catch (error) {
    return error.code === errorCode && typeof error.message === 'string' && error.message.length > 0;
  }
}

window.addEventListener('message', ({ source, origin, data }) => {
  const frame = document.querySelector('iframe');
  if (source !== frame.contentWindow || origin !== location.origin) return;
  document.querySelector('#frame').textContent = data;
});
window.addEventListener('DOMContentLoaded', async () => {
  const native = window.bridgeAtDocumentStart;
  const status = document.querySelector('#bridge');
  if (!native) return;
  try {
    const { request, result } = bridgeFixture.appInfo;
    const info = await native.call(request.method, request.params);
    const metadataMatches = info.platform === 'android' && info.contract === result.contract
      && JSON.stringify(info.capabilities) === JSON.stringify(result.capabilities);
    if (!metadataMatches) {
      status.textContent = 'Unexpected bridge metadata';
      return;
    }
    const checks = await Promise.all([
      rejectsWithCode(native, bridgeFixture.invalidExternal),
      rejectsWithCode(native, bridgeFixture.unknownMethod),
    ]);
    status.textContent = checks.every(Boolean) ? 'Native bridge ready' : 'Unexpected bridge response';
  } catch (error) {
    status.textContent = 'Native bridge failed: ' + error.code;
  }
});
"""

FRAME_SCRIPT = """
if (window.bridgeAtDocumentStart) {
  parent.postMessage('Frame unexpectedly has the bridge', location.origin);
} else if (window.avibeNativePort) {
  window.avibeNativePort.onmessage = ({ data }) => {
    const response = JSON.parse(data);
    const denied = response.error && response.error.code === 'forbidden';
    parent.postMessage(denied ? 'Frame transport denied' : 'Frame transport unexpectedly allowed', location.origin);
  };
  window.avibeNativePort.postMessage(JSON.stringify({ id: 'frame', method: 'app.info', params: {} }));
} else {
  parent.postMessage('Frame has no native transport', location.origin);
}
"""


class FixtureHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        port = self.server.server_port
        url = urlsplit(self.path)
        if port == AUTH and url.path == "/login":
            instance = self.instance_parameter(url.query)
            if instance is None:
                self.send_error(HTTPStatus.BAD_REQUEST)
                return
            self.html(document("Fixture sign-in", f"""
<p id="bridge">No native bridge on sign-in</p>
<form action="/login" method="post">
<input type="hidden" name="instance" value="{instance}">
<label>Test code <input name="code" inputmode="numeric" value="{FIXTURE_CODE}" readonly></label>
<button>Continue to chat</button>
</form>
<script>
if (window.bridgeAtDocumentStart || window.avibeNativePort) {{
  document.querySelector('#bridge').textContent = 'Sign-in unexpectedly has native access';
}}
</script>"""))
        elif port == EXTERNAL and url.path == "/":
            self.html(document("Fixture external page", "<p>Opened outside the Avibe app.</p>"))
        elif port in INSTANCE_PORTS:
            self.instance_get(port, url.path, url.query)
        else:
            self.send_error(HTTPStatus.NOT_FOUND)

    def do_POST(self):
        if self.server.server_port != AUTH or self.path != "/login":
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        length = int(self.headers.get("Content-Length", "0"))
        if not 0 < length <= 128:
            self.send_error(HTTPStatus.BAD_REQUEST)
            return
        form = self.rfile.read(length).decode("ascii", errors="replace")
        instance = self.instance_parameter(form)
        if instance is None or parse_qs(form).get("code") != [FIXTURE_CODE]:
            self.send_error(HTTPStatus.UNAUTHORIZED)
            return
        self.redirect(f"{origin(instance)}/callback?code=fixture", HTTPStatus.SEE_OTHER)

    def instance_get(self, port: int, path: str, query: str):
        cookies = SimpleCookie(self.headers.get("Cookie"))
        if path == "/callback" and parse_qs(query).get("code") == ["fixture"]:
            self.redirect("/chat", cookie=f"fixture_{port}=signed-in; HttpOnly; SameSite=Lax; Path=/")
        elif path == "/" and f"fixture_{port}" not in cookies:
            self.redirect(f"{origin(AUTH)}/login?{urlencode({'instance': port})}")
        elif path == "/":
            self.redirect("/chat")
        elif path in {"/chat", "/chat/session"} and f"fixture_{port}" in cookies:
            title = "Fixture chat" if path == "/chat" else "Fixture session"
            self.html(document(title, f"""
<p id="bridge">No native bridge on this page</p>
<p id="frame">Waiting for frame check</p>
<iframe src="/frame" title="Native frame check"></iframe>
<a href="/chat/session">Open session</a>
<a href="{origin(EXTERNAL)}" target="_blank" rel="noopener">Open external page</a>
<a href="{origin(AUTH)}/login?instance={port}">Open sign-in again</a>
""", CHAT_SCRIPT))
        elif path == "/frame":
            self.html(document("Fixture frame", "", FRAME_SCRIPT))
        else:
            self.send_error(HTTPStatus.NOT_FOUND)

    @staticmethod
    def instance_parameter(query: str) -> int | None:
        value = parse_qs(query).get("instance")
        for port in INSTANCE_PORTS:
            if value == [str(port)]:
                return port
        return None

    def html(self, content: str):
        body = content.encode("utf-8")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def redirect(self, location: str, status=HTTPStatus.FOUND, cookie: str | None = None):
        self.send_response(status)
        self.send_header("Location", location)
        self.send_header("Cache-Control", "no-store")
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()

    def log_message(self, _format, *_args):
        pass


def main():
    servers = [ThreadingHTTPServer((HOST, port), FixtureHandler) for port in (INSTANCE, AUTH, EXTERNAL, BROWSER_MODE)]
    for server in servers:
        Thread(target=server.serve_forever, daemon=True).start()
    print(f"Android fixture ready on {HOST}:{INSTANCE}–{BROWSER_MODE}", flush=True)
    try:
        Event().wait()
    except KeyboardInterrupt:
        pass
    finally:
        for server in servers:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    main()
