#!/usr/bin/env python3
"""A made-up model for both homes: it says nothing of its own. In a Turn it runs the one command that lies in NEXT, then ends. stub.py PORT NEXT LOG"""
import json, sys, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PORT, NEXT, LOG = int(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3])


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self, *_): pass
    def note(self, text):
        with LOG.open("a") as f: f.write(f"{time.strftime('%H:%M:%S')} {text}\n")

    def answer(self, data, kind="application/json"):
        self.send_response(200); self.send_header("Content-Type", kind); self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data)

    def do_GET(self):
        self.note(f"GET {self.path}")
        self.answer(json.dumps({"object": "list", "data": [{"id": "made-up", "object": "model", "owned_by": "nobody"}]}).encode())

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        messages, tools = body.get("messages") or [], [t.get("function", {}) for t in body.get("tools") or []]
        shell = next((t["name"] for t in tools if "command" in (t.get("parameters", {}).get("properties") or {})), None)
        last = messages[-1].get("role") if messages else None
        command = NEXT.read_text() if NEXT.exists() and shell and last != "tool" else ""
        self.note(f"POST {self.path} stream={body.get('stream')} last={last} tools={[t.get('name') for t in tools][:12]} -> {'runs ' + command[:90] if command else 'ends'}")
        if last == "tool": self.note("  the tool said: " + str(messages[-1].get("content"))[:300])
        if command:
            NEXT.unlink()
            delta = {"role": "assistant", "content": None, "tool_calls": [{"index": 0, "id": f"call_{time.time_ns()}", "type": "function", "function": {"name": shell, "arguments": json.dumps({"command": command})}}]}
            reason = "tool_calls"
        else: delta, reason = {"role": "assistant", "content": "{}"}, "stop"
        head = {"id": f"c{time.time_ns()}", "created": int(time.time()), "model": "made-up"}; usage = {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}
        if not body.get("stream"):
            return self.answer(json.dumps({**head, "object": "chat.completion", "choices": [{"index": 0, "message": delta, "finish_reason": reason}], "usage": usage}).encode())
        rows = [{**head, "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
                {**head, "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": {}, "finish_reason": reason}], "usage": usage}]
        self.answer(b"".join(b"data: " + json.dumps(r).encode() + b"\n\n" for r in rows) + b"data: [DONE]\n\n", "text/event-stream")


ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()
