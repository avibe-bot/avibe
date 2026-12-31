"""When does the real agy have words that were put into its running turn, and what does it say on its own protocol then?
    python3 watch.py AGY        (a throwaway home, a stand-in Gemini on this machine, a dummy key; no account)
Each scene prints one line per thing that happens: requests that reach the model (with or without the second words), session/update
with messageId, toolCallId and status, and the answers to session/prompt."""
import json, os, subprocess, sys, tempfile, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

AGY = sys.argv[1]
A, B = "FIRSTWORDS please", "SECONDWORDS please"
T0, SCENE, COUNT, LOG, LOCK = 0.0, "", 0, [], threading.Lock()


def note(kind, **more):
    row = (round(time.monotonic() - T0, 2), kind, more)
    with LOCK:
        LOG.append(row)
    print(f"  {row[0]:6.2f} {kind:<9} " + " ".join(f"{k}={v}" for k, v in more.items() if v not in (None, "")), flush=True)


def fill(schema, name=""):
    kind = str(schema.get("type", "string")).lower()
    if schema.get("enum"):
        return schema["enum"][0]
    if kind == "object":
        return {k: fill(v, k) for k, v in (schema.get("properties") or {}).items() if k in (schema.get("required") or [])}
    if kind in ("integer", "number"):
        return 20000
    if kind == "boolean":
        return True
    if kind == "array":
        return []
    low = name.lower()
    return "sleep 8; echo FINISHED" if "command" in low and "id" not in low else os.getcwd() if "cwd" in low or "dir" in low else "wait"


class Gemini(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_):
        pass

    def do_GET(self):
        body = json.dumps({"models": [{"name": f"models/{n}", "supportedGenerationMethods": ["generateContent", "streamGenerateContent"]}
                                      for n in ("gemini-4-neon", "gemini-3-pro", "gemini-3-flash")]}).encode()
        self.send_response(200); self.send_header("content-type", "application/json"); self.send_header("content-length", str(len(body))); self.end_headers()
        self.wfile.write(body)

    def part(self, *parts, end=False):
        event = {"candidates": [{"content": {"role": "model", "parts": list(parts)}, "index": 0, **({"finishReason": "STOP"} if end else {})}],
                 "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 5, "totalTokenCount": 15}}
        data = f"data: {json.dumps(event)}\r\n\r\n".encode()
        self.wfile.write(f"{len(data):x}\r\n".encode() + data + b"\r\n"); self.wfile.flush()

    def do_POST(self):
        global COUNT
        raw = self.rfile.read(int(self.headers.get("content-length") or 0)).decode("utf-8", "replace")
        ask = json.loads(raw or "{}")
        if "enerateContent" not in self.path:
            body = b'{"totalTokens": 10}'
            self.send_response(200); self.send_header("content-type", "application/json"); self.send_header("content-length", str(len(body))); self.end_headers()
            return self.wfile.write(body)
        tools = [d for t in ask.get("tools") or [] for d in t.get("functionDeclarations") or t.get("function_declarations") or []]
        main = bool(tools)
        if main:
            COUNT += 1
        mine = COUNT
        note("REQUEST", main=main, n=mine if main else None, has_second="SECONDWORDS" in raw, tool_done="FINISHED" in raw)
        if main and mine == 1 and not os.environ.get("QUIET"):
            shell = next((d for d in tools if "command" in d["name"].lower() and "status" not in d["name"].lower()), None)
            print("    tools:", [d["name"] for d in tools], "\n    shell:", json.dumps(shell)[:900], flush=True)
        self.send_response(200); self.send_header("content-type", "text/event-stream"); self.send_header("transfer-encoding", "chunked"); self.end_headers()
        try:
            if not main:
                self.part({"text": "A title"}, end=True)
            elif mine == 1 and SCENE == "tool":
                shell = next(d for d in tools if "command" in d["name"].lower() and "status" not in d["name"].lower())
                self.part({"functionCall": {"name": shell["name"], "args": fill(shell.get("parameters") or shell.get("parametersJsonSchema") or {})}}, end=True)
            elif mine == 1 and SCENE == "writes":
                for n in range(8):
                    self.part({"text": f"old {n} "}, end=n == 7); time.sleep(1)
            elif mine == 1 and SCENE == "thinks":
                time.sleep(6)
                self.part({"text": "old, late. "}, end=True)
            elif mine == 1 and SCENE == "thinks, then a tool":
                time.sleep(6)
                shell = next(d for d in tools if "command" in d["name"].lower() and "status" not in d["name"].lower())
                self.part({"functionCall": {"name": shell["name"], "args": fill(shell.get("parameters") or shell.get("parametersJsonSchema") or {})}}, end=True)
            else:
                self.part({"text": f"new, request {mine}. "}, end=True)
            self.wfile.write(b"0\r\n\r\n"); self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            note("CUT", n=mine)  # agy gave this request up.


class Peer:
    def __init__(self, home, base):
        env = {"HOME": home, "PATH": os.environ["PATH"], "GEMINI_API_KEY": "dummy", "GOOGLE_GEMINI_BASE_URL": base, "AGY_CLI_DISABLE_AUTO_UPDATE": "true", "LANG": "C.UTF-8"}
        self.p = subprocess.Popen([AGY, "acp", "--dangerously-skip-permissions"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=open(os.path.join(home, "err.log"), "w"), env=env, cwd=os.getcwd(), text=True)
        self.n, self.waits = 0, {}
        threading.Thread(target=self.read, daemon=True).start()

    def write(self, msg):
        self.p.stdin.write(json.dumps({"jsonrpc": "2.0", **msg}) + "\n"); self.p.stdin.flush()

    def ask(self, method, params):
        self.n += 1
        self.waits[self.n] = [threading.Event(), None, method]
        self.write({"id": self.n, "method": method, "params": params})
        return self.n

    def answer(self, n, timeout=60):
        if not self.waits[n][0].wait(timeout):
            raise SystemExit(f"no answer to {self.waits[n][2]}")
        return self.waits[n][1]

    def read(self):
        for line in self.p.stdout:
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if "method" in msg and "id" in msg:
                note("ASKS US", method=msg["method"]); self.write({"id": msg["id"], "error": {"code": -32601, "message": "not here"}})
            elif msg.get("method") == "session/update":
                u = msg["params"]["update"]
                text = (u.get("content") or {}).get("text") if isinstance(u.get("content"), dict) else None
                note("UPDATE", what=u.get("sessionUpdate"), messageId=u.get("messageId"), tool=u.get("toolCallId"), status=u.get("status"), text=repr(text[:40]) if text else None, meta=json.dumps(u["_meta"])[:160] if u.get("_meta") else None)
            elif msg.get("id") in self.waits:
                wait = self.waits[msg["id"]]
                wait[1] = msg.get("result", msg.get("error"))
                if wait[2] == "session/prompt":
                    note("RETURNS", prompt=msg["id"], result=json.dumps(wait[1])[:160])
                wait[0].set()


server = ThreadingHTTPServer(("127.0.0.1", 0), Gemini)
threading.Thread(target=server.serve_forever, daemon=True).start()
os.chdir(tempfile.mkdtemp(prefix="work-"))
for SCENE, second_at in (("tool", 4), ("writes", 3.5), ("thinks", 2), ("thinks, then a tool", 2)):
    COUNT, T0 = 0, time.monotonic()
    home = tempfile.mkdtemp(prefix="home-")
    print(f"== {SCENE}; the second words go in at {second_at} s", flush=True)
    peer = Peer(home, f"http://127.0.0.1:{server.server_port}")
    try:
        info = peer.answer(peer.ask("initialize", {"protocolVersion": 1, "clientCapabilities": {}}))
        print("    agent:", json.dumps(info.get("agentInfo")), flush=True)
        print("    signed in:", json.dumps(peer.answer(peer.ask("authenticate", {"methodId": "gemini-api-key"})))[:200], flush=True)
        made = peer.answer(peer.ask("session/new", {"cwd": os.getcwd(), "mcpServers": []}))
        sid = made.get("sessionId")
        if not sid:
            print("    no session:", json.dumps(made)[:400]); continue
        T0 = time.monotonic()
        first = peer.ask("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": A}]})
        time.sleep(second_at)
        note("SECOND")
        second = peer.ask("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": B}]})
        print("    the second returned:", json.dumps(peer.answer(second, 90))[:200], flush=True)
        time.sleep(1)
    finally:
        peer.p.kill()
        err = open(os.path.join(home, "err.log")).read()
        if err.strip():
            print("    agy's stderr:", err[-600:], flush=True)
