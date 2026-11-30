"""Bounded, repeatable normal-Agent event workload through the real product pipeline.

Per 2 s cycle (deterministic, seq-numbered, fixed run id):
  - one `vibe show event --type assistant.page.updated` (real CLI -> UI API -> show-event
    store -> show event stream), rotating over the pages;
  - one workbench bus event over the controller dispatch socket (POST /internal/events,
    the path the Harness CLI uses -> controller bus -> /internal/events SSE -> UI bridge ->
    broker -> /api/events): runs.updated (even cycles) / queue.updated (odd cycles);
  - every 5th cycle (10 s) a source edit of one page's src/pages/Home.tsx so Vite HMR
    pushes an update frame over that page's __vite_hmr socket.
Usage: workload.py --cycles 60 [--period 2]
"""
import argparse, http.client, json, os, socket, subprocess, time

PAGES = json.load(open("/home/avibe/rc4probe/pages.json"))["pages"]
SOCK = os.environ.get("VIBE_INTERNAL_DISPATCH_SOCKET", "/tmp/vibe_remote/dispatch.sock")

class UnixConn(http.client.HTTPConnection):
    def __init__(self): super().__init__("localhost", timeout=10)
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX); self.sock.connect(SOCK)

def bus(etype, data):
    c = UnixConn(); c.request("POST", "/internal/events", body=json.dumps({"type": etype, "data": data}), headers={"Content-Type": "application/json"})
    r = c.getresponse(); b = r.read(); c.close(); return r.status

ap = argparse.ArgumentParser(); ap.add_argument("--cycles", type=int, default=60); ap.add_argument("--period", type=float, default=2.0)
ap.add_argument("--run-id", default="rc4run"); ap.add_argument("--no-hmr", action="store_true"); a = ap.parse_args()
res = {"period": a.period, "cycles": a.cycles, "run_id": a.run_id, "late": [], "cli_ms": [], "show_ok": 0, "show_fail": 0, "bus_ok": 0, "bus_fail": 0, "hmr_edits": 0, "sent": []}
t0 = time.time()
for n in range(a.cycles):
    tick = t0 + n * a.period
    wait = tick - time.time()
    if wait > 0: time.sleep(wait)
    res["late"].append(round(max(0.0, time.time() - tick), 3)); tc = time.time()
    sid = PAGES[n % len(PAGES)]
    p = subprocess.run(["/opt/avibe/venv/bin/vibe", "show", "event", "--session-id", sid, "--type", "assistant.page.updated",
                        "--event-json", json.dumps({"summary": f"rc4 update {n}", "seq": n, "run": a.run_id})], capture_output=True, text=True)
    res["cli_ms"].append(round((time.time() - tc) * 1000))
    res["show_ok" if p.returncode == 0 else "show_fail"] += 1
    if p.returncode != 0 and res["show_fail"] <= 2: res["show_err"] = (p.stdout + p.stderr)[:300]
    res["sent"].append({"n": n, "page": sid})
    st = bus("runs.updated" if n % 2 == 0 else "queue.updated",
             {"run_id": f"{a.run_id}-{n}", "status": "running", "session_id": sid} if n % 2 == 0 else {"session_id": sid})
    res["bus_ok" if st == 200 else "bus_fail"] += 1
    if not a.no_hmr and n % 5 == 4:
        f = f"/home/avibe/.avibe/show/{PAGES[(n // 5) % len(PAGES)]}/src/pages/Home.tsx"
        try:
            with open(f, "a") as fh: fh.write(f"\n// rc4 hmr edit {n}\n")
            res["hmr_edits"] += 1
        except Exception as e: res["hmr_err"] = repr(e)
res["t0"] = t0; res["max_late_s"] = max(res["late"]); res["max_cli_ms"] = max(res["cli_ms"])
res.pop("late"); res.pop("cli_ms")
res["wall_s"] = round(time.time() - t0, 1)
print(json.dumps(res))
