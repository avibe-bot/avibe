"""A person writes while the new version still fetches its engine. The kit, the provider and the model are the prober's.

write_while_loading.py WORK OLD_VENV NEW_VENV KBIT_PER_S. rc1 has a chat; then the new version starts for the first time.
"""
import json
import os
import socket
import socketserver
import sys
import threading
import time

sys.path.insert(0, "halfb")
import kit  # noqa: E402
import tape  # noqa: E402

OFF = float(sys.argv[4][3:]) if sys.argv[4].startswith("off") else 0  # seconds without a net, then the full speed
BLOCKED = {"nogithub": ("github.com", "githubusercontent.com"), "nomirror": ("dl.avibe.bot",)}.get(sys.argv[4], ())
RATE = int(sys.argv[4]) * 125 if sys.argv[4].isdigit() else 0
LIMIT = float(os.environ.get("LIMIT", "330"))
passed = []
BEGIN = [float("inf")]


class Slow(socketserver.BaseRequestHandler):
    def handle(self):
        if time.monotonic() - BEGIN[0] < OFF:
            return
        head = b""
        while b"\r\n\r\n" not in head:
            head += self.request.recv(4096)
        host, port = head.split()[1].decode().rsplit(":", 1)
        if host.endswith(BLOCKED) and BEGIN[0] != float("inf"):
            passed.append((host, "refused"))
            return
        total, opened = 0, time.monotonic()
        with socket.create_connection((host, int(port)), 30) as far:
            self.request.sendall(b"HTTP/1.1 200 OK\r\n\r\n")

            def up():
                try:
                    while data := self.request.recv(65536):
                        far.sendall(data)
                except OSError:
                    pass

            threading.Thread(target=up, daemon=True).start()
            while data := far.recv(16384):
                self.request.sendall(data)
                total += len(data)
                if RATE:
                    time.sleep(len(data) / RATE)
            passed.append((host, total, round(time.monotonic() - opened, 1)))


class Server(socketserver.ThreadingTCPServer):
    daemon_threads = allow_reuse_address = True

    def handle_error(self, *_):
        pass


slow = Server(("127.0.0.1", 0), Slow)
threading.Thread(target=slow.serve_forever, daemon=True).start()
s = kit.start(sys.argv[2], sys.argv[1])
s.vibe("bot", "speaking", "+every", "on")
chat = s.new_chat("Loading")


def script(name, words):
    tape.SCRIPT[name] = [("call", f"vibe send @TO@ <<'MSG_END'\n{words}\nMSG_END"), ("text", "Done.")]


script("M-BEFORE", "Before the update.")
script("M-DURING", "Written while it loaded.")
script("M-AFTER", "And after it.")
s.say(chat, "CASE-M-BEFORE")
s.until(lambda: any("Before the update." in (r.get("text") or "") and r["author"] != "user" for r in s.page(chat)), 120, "rc1 answers")
s.idle(chat)
s.stop()
old_env = s.env
s.venv = str(sys.argv[3])
proxy = f"http://127.0.0.1:{slow.server_address[1]}"
s.env = lambda: {**old_env(), "HTTPS_PROXY": proxy, "https_proxy": proxy, "NO_PROXY": "127.0.0.1,localhost"}
begin = BEGIN[0] = time.monotonic()
s.vibe("start")
s.until(lambda: s.api("version")["current"], 90, "the new version answers")
at = lambda: round(time.monotonic() - begin, 1)  # noqa: E731
print("the page answers after", at(), "s", flush=True)
sent, last, shown = False, None, set()
s.say(chat, "CASE-M-DURING")
print("written after", at(), "s", flush=True)
answered = None
while time.monotonic() - begin < LIMIT:
    try:
        rows = s.page(chat)
        for r in rows:
            key = (r.get("id"), r.get("text"))
            if key not in shown:
                shown.add(key)
                print(f"  {at():6} s  [{r.get('type')} / {r['author']}] {str(r.get('text'))[:420]!r}", flush=True)
        state = s.api(f"sessions/{chat}/turn-state")
        engine = s.api("models/runtime/status")["runtime"]["status"].get("health")
        now = {"engine": engine, **{k: state.get(k) for k in ("foreground", "in_flight", "pending_input_count")}}
        recovery = {k: v for k, v in state.items() if "recover" in k or "wait" in k or "notice" in k}
        if (now, str(recovery)) != last:
            last = (now, str(recovery))
            print(f"  {at():6} s  {json.dumps(now)} {str(recovery)[:300]}", flush=True)
        if any("Written while it loaded." in (r.get("text") or "") and r["author"] != "user" for r in rows):
            answered = at()
            break
    except (OSError, RuntimeError, KeyError) as e:
        print(f"  {at():6} s  {str(e)[:200]}", flush=True)
    time.sleep(1)
print("through the line:", json.dumps(passed[-14:]), flush=True)
print("RESULT", sys.argv[4], "the message written while it loaded:", f"answered after {answered} s" if answered else "NEVER ANSWERED", flush=True)
if not answered:
    s.say(chat, "CASE-M-AFTER")
    try:
        s.until(lambda: any("And after it." in (r.get("text") or "") and r["author"] != "user" for r in s.page(chat)), 60, "the next message")
        print("RESULT the next message is answered", flush=True)
    finally:
        for r in s.page(chat):
            print("  END", r.get("type"), r["author"], str(r.get("text"))[:300], flush=True)
s.stop()
os._exit(0)
