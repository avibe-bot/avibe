"""Loopback-only scripted Source. Vibey, not the fixture, executes each tool call.

An external CLI backend doesn't resume its Turn on service replacement. Keep
one real Vibey Turn busy, responding only with a fixed read or a final answer.
"""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import secrets
import shlex
import threading
import time
from urllib.parse import urlsplit
import uuid

MODEL = "ipc-row-local"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, data, code=200):
        raw = json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def matches(self):
        return self.headers.get("x-api-key") == self.server.dummy or (
            self.headers.get("Authorization") == "Bearer " + self.server.dummy
        )

    def do_GET(self):
        # Source setup also probes the listing without the fixture marker.
        if self.path != "/v1/models" or not self.matches():
            return self.reply({}, 403)
        self.reply(dict(data=[dict(id=MODEL, display_name=MODEL, type="model", created_at="2026-01-01T00:00:00Z")],
                        has_more=False))

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        if not self.matches() or not 0 < length <= 16 * 1024**2:
            return self.reply({}, 403)
        data = json.loads(self.rfile.read(length))
        # The engine adds ?beta=true to both message endpoints.
        path = urlsplit(self.path).path
        if path == "/v1/messages/count_tokens":
            return self.reply(dict(input_tokens=128))
        if path != "/v1/messages" or data == {"max_tokens": 0, "messages": []}:
            return self.reply(dict(type="error", error=dict(type="invalid_request_error", message="model is required")), 400)
        if data.get("model") != MODEL or not data.get("stream") or self.server.marker not in json.dumps(data["messages"]):
            return self.reply({}, 400)
        time.sleep(2)
        done = self.server.done.is_set()
        if done:
            block = dict(type="text", text="")
            delta = dict(type="text_delta", text="ipc-row complete")
        else:
            block = dict(type="tool_use", id="toolu_" + uuid.uuid4().hex, name="bash", input={})
            delta = dict(type="input_json_delta", partial_json=json.dumps({"command": self.server.command}))
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()

        def send(type, **fields):
            self.wfile.write(f"event: {type}\ndata: {json.dumps(dict(type=type, **fields))}\n\n".encode())

        send("message_start", message=dict(type="message", id="msg_" + uuid.uuid4().hex, role="assistant",
             model=MODEL, content=[], stop_reason=None, stop_sequence=None, usage=dict(input_tokens=128, output_tokens=1)))
        send("content_block_start", index=0, content_block=block)
        send("content_block_delta", index=0, delta=delta)
        send("content_block_stop", index=0)
        send("message_delta", delta=dict(stop_reason="end_turn" if done else "tool_use", stop_sequence=None),
             usage=dict(output_tokens=32))
        send("message_stop")


class Source(ThreadingHTTPServer):
    def __init__(self, root):
        super().__init__(("127.0.0.1", 0), Handler)
        self.marker = "ipc-row-" + uuid.uuid4().hex
        self.dummy = secrets.token_hex(32)  # fresh fixture value, no provider credential
        self.command = shlex.join([str(root / "old/bin/python"), "-IB", str(root / "probe.py"), "agent"])
        self.done = threading.Event()
        self.thread = threading.Thread(target=self.serve_forever, daemon=True)
        self.thread.start()

    def handle_error(self, request, client_address):
        # The retiring controller can disconnect in the middle of a stream.
        # Never print request diagnostics. Missing tool receipts fail the row.
        pass

    def close(self):
        self.done.set()
        self.shutdown()
        self.server_close()
        self.thread.join(timeout=3)

    def configure(self, api):
        sources = "/api/models/sources"
        models = "/api/models/agents/vibey/models"
        routes = "/api/models/agents/vibey/sources"
        if api("GET", sources)["sources"]:
            raise ValueError("expected_blank_home")
        api("POST", sources, dict(kind="api_key", vendor="anthropic", protocol="anthropic", display_name="IPC row",
            base_url=f"http://127.0.0.1:{self.server_port}", key=self.dummy))
        (source,) = api("GET", sources)["sources"]
        order = [source["id"]]
        if api("GET", routes)["agent"]["sources"]["order"] != order:
            api("PUT", routes, dict(order=order))
        catalog = api("GET", models)["agent"]["catalog_models"]
        if not any(item["id"] == MODEL for item in catalog):
            candidates = api("GET", models + "/candidates")["candidates"]["providers"]
            (candidate,) = [item for item in candidates if item["id"] == MODEL]
            (supplier,) = candidate["suppliers"]
            fields = ("id display_name origin models_dev_id context_window max_output_tokens input_modalities "
                      "output_modalities supports_tools supports_reasoning reasoning_efforts").split()

            def draft(item):
                return {key: item[key] for key in fields if key in item}

            base = list(map(draft, catalog))
            expected = {MODEL: [dict(source_id=source["id"], model_id=supplier["model_id"])]}
            api("PUT", models, dict(baseline=base, models=base + [draft(candidate)], expected_suppliers=expected))
