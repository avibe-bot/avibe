"""Protocol-level simulated browser tabs for the isolated guest (NOT real browsers).

Each tab = what an open Show Page holds against the Avibe UI server over the (simulated)
remote origin: GET /api/session, GET /show/<sid>/ (HTML), the workbench event WebSocket
(/api/events), the page's show-event WebSocket (/show/<sid>/__show/events) and the Vite
HMR WebSocket (/show/<sid>/__vite_hmr, subprotocol vite-hmr, 30 s ping). Requests go to
loopback with Host = the test public host and a product-signed session cookie, so the
UI server's remote-session path is exercised without any tunnel. Writes a result JSON
(frames per type, event ids, show-event session ids) for delivery/isolation checks.
Usage: viewers.py --tabs owner_a1:0,owner_a1:1,owner_a2:2 --duration 0 (0 = until SIGTERM)
"""
import argparse, asyncio, json, signal, socket, sys, time
import websockets

C = json.load(open("/home/avibe/rc4probe/cookies.json"))
PAGES = json.load(open("/home/avibe/rc4probe/pages.json"))["pages"]
HOST = C["public_host"]; ORIGIN = f"https://{HOST}"
PORT = 5123

def hdrs(who):
    return {"Cookie": f'{C["cookie_name"]}={C["cookies"][who]}', "Origin": ORIGIN}

async def http_get(path, who, accept="application/json"):
    r, w = await asyncio.open_connection("127.0.0.1", PORT)
    h = f"GET {path} HTTP/1.1\r\nHost: {HOST}\r\nAccept: {accept}\r\nCookie: {C['cookie_name']}={C['cookies'][who]}\r\nConnection: close\r\n\r\n"
    w.write(h.encode()); await w.drain()
    data = await r.read(-1); w.close()
    head, _, body = data.partition(b"\r\n\r\n")
    return int(head.split()[1]), body

async def ws_open(path, who, subprotocols=None):
    s = socket.create_connection(("127.0.0.1", PORT)); s.setblocking(False)
    return await websockets.connect(f"ws://{HOST}{path}", sock=s, additional_headers={"Cookie": hdrs(who)["Cookie"]},
                                    origin=ORIGIN, subprotocols=subprotocols, max_size=None, ping_interval=None)

class Tab:
    def __init__(self, who, page_idx):
        self.wb_only = page_idx == "wb"
        self.who, self.sid = who, (None if self.wb_only else PAGES[int(page_idx)])
        self.res = {"who": who, "page": self.sid, "wb_types": {}, "show_events": [], "show_frames": 0, "hmr_frames": 0,
                    "wb_connected": False, "show_connected": False, "hmr_open": False, "closes": {}, "errors": []}
    def frame_types(self, chunk, into):
        for block in chunk.replace("\r\n", "\n").split("\n\n"):
            t, data = "message", []
            for line in block.split("\n"):
                if line.startswith("event:"): t = line[6:].strip()
                elif line.startswith("data:"): data.append(line[5:].lstrip())
            if data or t != "message":
                yield t, "\n".join(data)
    async def workbench(self):
        try:
            ws = await ws_open("/api/events", self.who); self.res["wb_connected"] = True
            async for m in ws:
                for t, d in self.frame_types(m, None):
                    self.res["wb_types"][t] = self.res["wb_types"].get(t, 0) + 1
        except Exception as e:
            self.res["closes"]["wb"] = repr(e)[:160]
    async def show(self):
        try:
            ws = await ws_open(f"/show/{self.sid}/__show/events?stream=1", self.who); self.res["show_connected"] = True
            async for m in ws:
                self.res["show_frames"] += 1
                for t, d in self.frame_types(m, None):
                    if t.startswith("assistant") or t.startswith("human") or t.startswith("show"):
                        try: j = json.loads(d)
                        except Exception: j = {}
                        self.res["show_events"].append({"t": t, "sid": j.get("session_id") or j.get("sessionId"), "id": j.get("id"), "seq": (j.get("payload") or j.get("data") or {}).get("seq") if isinstance(j, dict) else None, "run": (j.get("payload") or j.get("data") or {}).get("run") if isinstance(j, dict) else None})
        except Exception as e:
            self.res["closes"]["show"] = repr(e)[:160]
    async def hmr(self):
        try:
            ws = await ws_open(f"/show/{self.sid}/__vite_hmr", self.who, subprotocols=["vite-hmr"]); self.res["hmr_open"] = True
            async def ping():
                while True:
                    await asyncio.sleep(30); await ws.send(json.dumps({"type": "ping"}))
            pt = asyncio.create_task(ping())
            try:
                async for m in ws:
                    self.res["hmr_frames"] += 1
                    try: self.res.setdefault("hmr_types", {}); k = json.loads(m).get("type", "?"); self.res["hmr_types"][k] = self.res["hmr_types"].get(k, 0) + 1
                    except Exception: pass
            finally: pt.cancel()
        except Exception as e:
            self.res["closes"]["hmr"] = repr(e)[:160]
    async def run(self):
        st, body = await http_get("/api/session", self.who); self.res["session_status"] = st
        try: self.res["transport"] = json.loads(body).get("event_stream_transport")
        except Exception: pass
        if self.wb_only:
            await self.workbench(); return
        st, body = await http_get(f"/show/{self.sid}/", self.who, accept="text/html"); self.res["html_status"] = st; self.res["html_bytes"] = len(body)
        await asyncio.gather(self.workbench(), self.show(), self.hmr())

async def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--tabs", required=True); ap.add_argument("--duration", type=float, default=0)
    ap.add_argument("--out", default="/home/avibe/rc4probe/viewers_result.json"); a = ap.parse_args()
    tabs = [Tab(t.split(":")[0], t.split(":")[1]) for t in a.tabs.split(",")]
    tasks = [asyncio.create_task(t.run()) for t in tabs]
    stop = asyncio.Event(); loop = asyncio.get_running_loop()
    loop.add_signal_handler(signal.SIGTERM, stop.set); loop.add_signal_handler(signal.SIGINT, stop.set)
    print("viewers up", len(tabs), flush=True)
    try: await asyncio.wait_for(stop.wait(), a.duration or None)
    except asyncio.TimeoutError: pass
    for t in tasks: t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    json.dump({"ended": time.time(), "tabs": [t.res for t in tabs]}, open(a.out, "w"), indent=1)
    print("wrote", a.out, flush=True)
asyncio.run(main())
