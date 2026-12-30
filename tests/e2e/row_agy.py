"""The real agy (Antigravity), signed in by a made-up key to a loopback Gemini vendor. No Google account."""

import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from tests.e2e.test_model_hub_refused_key import PROGRAMS, _Chat, _ok


class Gemini(BaseHTTPRequestHandler):
    """A loopback Gemini vendor for the real agy, which signs in to it by a made-up key."""

    protocol_version = "HTTP/1.1"
    asked: list = []
    job: dict = {"text": "", "calls": 0}  # The scene sets its own. Not "command": the base class writes that name.

    def log_message(self, *_args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        self.asked.append({"path": self.path, "body": {"messages": body.get("contents")}})
        raw = json.dumps(body.get("contents") or [])
        part = {"text": "mock response"}
        if "run-it" in raw and "functionResponse" not in raw and body.get("tools"):
            self.job["calls"] += 1
            part = {"functionCall": {"name": "run_command", "args": {
                "CommandLine": self.job["text"], "toolSummary": "Run it", "WaitMsBeforeAsync": 10000}}}
        if "write-long" in raw and body.get("tools") and not self.job["calls"]:
            self.job["calls"] += 1
            with open(self.job["effects"], "a") as effects:
                effects.write("start\n")
            time.sleep(25)  # agy waits for its answer; its first words are not seen here.
        out = json.dumps({"candidates": [{"content": {"role": "model", "parts": [part]}, "finishReason": "STOP", "index": 0}],
                          "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 5, "totalTokenCount": 15}}).encode()
        stream = "stream" in self.path.lower()
        out = b"data: " + out + b"\n\n" if stream else out
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream" if stream else "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)


class AgyChat(_Chat):
    def __init__(self, app, url, gateway_log):
        self.client, self.log, self.program = app.client, gateway_log, PROGRAMS["vibey"]
        _ok(self.client.post("/api/config", {"agents": {"antigravity": {"enabled": True, "cli_path": os.environ["AGY_BIN"]}}}))
        saved = self.client.post("/api/backend/antigravity/auth", {"auth_mode": "gemini-api-key", "api_key": "made-up-key", "base_url": url})
        print("MID antigravity sign-in", saved.status, json.dumps(saved.json())[:300], flush=True)
        _ok(self.client.post("/api/agents", {"name": "agy-e2e", "backend": "antigravity", "model": "gemini-4-neon", "system_prompt": "Reply."}))
        project = _ok(self.client.post("/api/projects", {"folder_path": str(app.runtime_root), "display_name": "Agy E2E"}), 201)
        self.id = _ok(self.client.post("/api/sessions", {
            "project_id": project["id"], "agent_name": "agy-e2e", "model": "gemini-4-neon"}), 201)["id"]


def vendor_url(command=None):
    Gemini.asked.clear()
    Gemini.job = command or {"text": "", "calls": 0}
    server = ThreadingHTTPServer(("127.0.0.1", 0), Gemini)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{server.server_port}"
