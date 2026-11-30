"""Compare the published workload with what each simulated tab received. Exit 1 on mismatch.
Usage: verify_delivery.py <workload.json> <viewers.json> [--max-late 1.0]"""
import json, sys
wl = json.load(open(sys.argv[1])); vw = json.load(open(sys.argv[2]))
N = wl["cycles"]; run = wl["run_id"]; bad = []
def chk(c, msg):
    print(("ok   " if c else "FAIL ") + msg)
    if not c: bad.append(msg)
chk(wl["show_ok"] == N and wl["show_fail"] == 0 and wl["bus_ok"] == N and wl["bus_fail"] == 0, f"published {N} show events + {N} bus events, 0 failures")
chk(wl["max_late_s"] <= 1.0, f"fixed schedule held: max lateness {wl['max_late_s']}s, max CLI wall {wl['max_cli_ms']}ms, period {wl['period']}s")
per_page = {}
for p in wl["sent"]: per_page[p["page"]] = per_page.get(p["page"], 0) + 1
for t in vw["tabs"]:
    wb = t["wb_types"]
    chk(wb.get("show.event", 0) >= N and wb.get("session.activity", 0) >= N, f"{t['page'] or 'wb-only'} workbench show.event/session.activity >= {N} (got {wb.get('show.event',0)}/{wb.get('session.activity',0)})")
    chk(wb.get("runs.updated", 0) >= (N + 1) // 2 and wb.get("queue.updated", 0) >= N // 2, f"workbench runs/queue.updated >= {(N+1)//2}/{N//2} (got {wb.get('runs.updated',0)}/{wb.get('queue.updated',0)})")
    if t.get("page"):
        mine = {e["id"] for e in t["show_events"] if e.get("run") == run}
        chk(len(mine) == per_page.get(t["page"], 0), f"page {t['page']}: unique show events of run {run} = {len(mine)} expected {per_page.get(t['page'],0)}")
        chk(all(e["sid"] == t["page"] for e in t["show_events"]), f"page {t['page']}: no cross-page event")
        chk(not t["closes"], f"page {t['page']}: no socket closed unexpectedly {t['closes']}")
sys.exit(1 if bad else 0)
