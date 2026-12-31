"""A provider that Codex takes for OpenAI: it follows the steps written in the last message of the user, one for each request.

    STEPS
    draw            Codex' own image tool
    run: COMMAND    a command in its shell; LINK becomes a Markdown link to the picture, from the path Codex told the model
    say: TEXT       its last message
"""
import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import re
import struct
import threading
import time
import zlib

seen, errors, pictures = [], [], []


def png(red=200):
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    raw = b"".join(b"\0" + bytes((red, 20, 20)) * 64 for _ in range(64))
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 64, 64, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


def words(item):
    content = item.get("content") or []
    return content if isinstance(content, str) else "\n".join(each.get("text") or "" for each in content)


def plan(body):
    items = body["input"]
    last = max((n for n, item in enumerate(items) if item.get("role") == "user" and "STEPS" in words(item)), default=None)
    behind = max((n for n, item in enumerate(items) if item.get("role") == "user"), default=0)
    if last is None or behind > last:
        return ("say", "{}")  # The line of the net, or nothing for us.
    steps = [line.strip() for line in words(items[last]).split("STEPS", 1)[1].splitlines() if re.match(r"\s*(draw|run:|say:)", line)]
    done = [item for item in items[last:] if item.get("type") in ("function_call_output", "custom_tool_call_output")]
    kind, _, rest = (steps[len(done)] if len(done) < len(steps) else "say: {}").partition(":")
    path = re.search(r"(/\S+\.png)", json.dumps(done))
    return kind, rest.strip().replace("LINK", f"![cat](file://{path[1]})" if path else "NO PATH")


class Provider(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, body, kind="application/json"):
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.reply(b'{"models": [], "data": []}')

    def do_POST(self):
        raw = self.rfile.read(int(self.headers["Content-Length"]))
        try:
            self.answer(json.loads(raw))
        except Exception as error:
            errors.append(f"{self.path}: {error!r}")
            print(f"BAD the stand-in itself: {self.path} {error!r}", flush=True)
            self.reply(b"{}")

    def answer(self, body):
        if "/images/" in self.path:
            pictures.append(self.path)
            return self.reply(json.dumps({"created": 1, "data": [{"b64_json": base64.b64encode(png()).decode()}]}).encode())
        if not self.path.endswith("/responses"):
            return self.reply(b"{}")
        tools = {(tool.get("name") or tool.get("type")): [each.get("name") for each in tool.get("tools") or ()] for tool in body.get("tools") or ()}
        kind, rest = plan(body)
        seen.append((kind, rest, tools))
        print(f"      model: {kind} {rest[:150]}", flush=True)
        n = len(seen)
        if kind == "draw":
            item = {"type": "function_call", "id": f"fc_{n}", "call_id": f"call_{n}", "namespace": "image_gen", "name": "imagegen", "arguments": json.dumps({"prompt": "a red square"})}
        elif kind == "run":
            name = next((each for each in ("exec_command", "shell_command", "shell") if each in tools), "exec_command")
            item = {"type": "function_call", "id": f"fc_{n}", "call_id": f"call_{n}", "name": name,
                    "arguments": json.dumps({"cmd": rest} if name == "exec_command" else {"command": rest if name == "shell_command" else ["bash", "-lc", rest]})}
        else:
            item = {"type": "message", "id": f"msg_{n}", "role": "assistant", "status": "completed", "content": [{"type": "output_text", "text": rest, "annotations": []}]}
        head = {"id": f"resp_{n}", "object": "response", "model": body.get("model"), "output": []}
        events = [{"type": "response.created", "response": {**head, "status": "in_progress"}}, {"type": "response.output_item.added", "output_index": 0, "item": item},
                  {"type": "response.output_item.done", "output_index": 0, "item": item},
                  {"type": "response.completed", "response": {**head, "status": "completed", "output": [item], "usage": {"input_tokens": 9, "output_tokens": 9, "total_tokens": 18}}}]
        self.reply("".join(f"event: {each['type']}\ndata: {json.dumps(each)}\n\n" for each in events).encode(), "text/event-stream")


def serve(port):
    server = ThreadingHTTPServer(("127.0.0.1", port), Provider)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def _token(**claims):
    """A made-up sign-in: Codex reads what it says and does not ask who signed it. It is sent to the stand-in alone."""
    part = lambda value: base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b"=").decode()  # noqa: E731
    return ".".join((part({"alg": "none", "typ": "JWT"}), part({"exp": int(time.time()) + 864000, **claims}), "x"))


def sign_in(home, port):
    """Codex draws by itself only with a ChatGPT sign-in, never with a key (``image_generation_available`` in its source)."""
    home.mkdir(parents=True, exist_ok=True)
    who = {"chatgpt_plan_type": "pro", "chatgpt_account_id": "acc-stand-in", "chatgpt_user_id": "user-stand-in", "user_id": "user-stand-in"}
    token = _token(email="somebody@example.test", **{"https://api.openai.com/auth": who})
    (home / "auth.json").write_text(json.dumps({"auth_mode": "chatgpt", "OPENAI_API_KEY": None, "last_refresh": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                                                "tokens": {"id_token": token, "access_token": token, "refresh_token": "stand-in", "account_id": "acc-stand-in"}}))
    (home / "config.toml").write_text(f'''model = "gpt-5.5"
model_provider = "standin"
cli_auth_credentials_store = "file"
chatgpt_base_url = "http://127.0.0.1:{port}/backend-api"
[analytics]
enabled = false
[model_providers.standin]
name = "Stand-in"
base_url = "http://127.0.0.1:{port}/v1"
wire_api = "responses"
requires_openai_auth = true
supports_websockets = false
''')
