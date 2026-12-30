"""A machine that never had Avibe: what does a person see while the engine is fetched, and what can he do meanwhile?

new_machine.py WORK VENV KBIT_PER_S|offSECONDS|fast page|api
"""
import json
import os
import sys
import time
from pathlib import Path

sys.path[:0] = ["halfb", "row17"]
import kit  # noqa: E402
import line  # noqa: E402
import tape  # noqa: E402

WORK, VENV, LINE, HOW = Path(sys.argv[1]).resolve(), sys.argv[2], sys.argv[3], sys.argv[4]
OFF = float(LINE[3:]) if LINE.startswith("off") else 0
shots = Path("shots-new"); shots.mkdir(exist_ok=True)
tape.SCRIPT["M-FIRST"] = [("text", "The very first answer.")]
proxy = line.open_line()
s = kit.Service(VENV, WORK)
for folder in (s.work / "home", s.home):
    folder.mkdir(parents=True, exist_ok=True)
tape.serve(kit.PORT, s.work / "replay.jsonl")
plain = kit.Service.env
s.env = lambda: {**plain(s), "HTTPS_PROXY": proxy, "https_proxy": proxy, "NO_PROXY": "127.0.0.1,localhost"}
s.python(kit.SEED.replace("c.setup_completed = True", f"c.setup_completed = {HOW == 'api'}"))
line.RATE[0] = int(LINE) * 125 if LINE.isdigit() else 0
LIMIT_S = OFF + 560
begin = time.monotonic()
line.OFF_UNTIL[0] = begin + OFF
at = lambda: round(time.monotonic() - begin, 1)  # noqa: E731
s.vibe("start")
print("==", s.until(lambda: s.api("version")["current"], 120, "the service answers"), "answers after", at(), "s", flush=True)


def health():
    try:
        return s.api("models/runtime/status")["runtime"]["status"].get("health")
    except Exception as exc:  # noqa: BLE001
        return f"({str(exc)[:60]})"


if HOW == "api":
    s.until(lambda: "vibey" in {each["backend"] for each in s.api("agents")["agents"]}, 60, "the backend is there")
    source = None
    while source is None and at() < 900:
        asked = at()
        try:
            source = s.api("models/sources", dict(kind="api_key", vendor="custom", protocol="openai_responses", display_name="Tape", base_url=f"http://127.0.0.1:{kit.PORT}/v1", key="inert-6972-fixture"))["source"]
            print(f"{asked:7} s  a provider is added, answered after {at() - asked:.1f} s; engine {health()}", flush=True)
        except Exception as exc:  # noqa: BLE001
            print(f"{asked:7} s  a provider is refused after {at() - asked:.1f} s: {str(exc)[:260]}; engine {health()}", flush=True)
            time.sleep(20)
    have = s.api("models/agents/vibey/models")["agent"].get("catalog_models") or []
    if kit.MODEL not in {each.get("id") for each in have}:
        s.api("models/agents/vibey/models", {"baseline": have, "models": [*have, {"id": kit.MODEL, "origin": "manual"}]}, "PUT")
    s.api(f"models/agents/vibey/chain?model={kit.MODEL}", {"hops": [{"source_id": source["id"], "model_id": kit.MODEL}]}, "PUT")
    (WORK / "project").mkdir(exist_ok=True)
    made = s.api("projects", {"folder_path": str(WORK / "project"), "display_name": "New"})
    chat = s.api("sessions", {"project_id": made.get("project", made)["id"], "agent_name": "vibey", "model": kit.MODEL, "title": "New"})["id"]
    sent = at()
    s.say(chat, "CASE-M-FIRST")
    known, shot = 0, []
    from playwright.sync_api import sync_playwright

    window = sync_playwright().start().chromium.launch().new_page(viewport={"width": 1280, "height": 860}, locale="zh-CN")
    s.api("config", {"language": "zh"})
    window.goto(f"{kit.BASE}/chat/{chat}", wait_until="domcontentloaded")
    while at() < sent + LIMIT_S:
        rows = s.page(chat)
        for row in rows[known:]:
            print(f"{at():7} s  [{row['type']} / {row['author']}] {row.get('text')!r}; engine {health()}", flush=True)
        known = len(rows)
        if len(shot) < 1 and at() > sent + 25 or len(shot) == 1 and at() > sent + 100:
            shot.append(at())
            window.screenshot(path=str(shots / f"chat-{LINE}-{int(at()):04}.png"))
            print(f"{at():7} s  THE PAGE SAYS: {' / '.join(x for x in window.evaluate('document.body.innerText').splitlines() if x.strip())[-420:]}", flush=True)
        if any("very first answer" in (r.get("text") or "") for r in rows):
            break
        time.sleep(1)
    time.sleep(3)
    window.screenshot(path=str(shots / f"chat-{LINE}-end.png"))
    if at() >= sent + LIMIT_S:
        for row in s.rows("SELECT id, state, turn_id, error_code, substr(delivery_history_json,1,1500) h FROM message_deliveries ORDER BY rowid" if "error_code" in {c["name"] for c in s.rows("PRAGMA table_info(message_deliveries)")} else "SELECT id, state, turn_id, substr(delivery_history_json,1,1500) h FROM message_deliveries ORDER BY rowid"):
            print("DELIVERY", json.dumps(row)[:1900], flush=True)
        for row in s.rows("SELECT key, substr(value_json,1,400) v FROM state_meta WHERE key LIKE 'harness_outage%'"):
            print("META", json.dumps(row), flush=True)
        for row in s.rows("SELECT id, state, terminal_outcome, substr(terminal_evidence_json,1,900) e FROM session_turns ORDER BY rowid"):
            print("TURN", json.dumps(row)[:1400], flush=True)
        for path in sorted((s.home / "logs").glob("vibe*.log")):
            for each in path.read_text(errors="replace").splitlines():
                if any(w in each for w in ("odel Hub", "outage", "held", "model_hub_engine", "Traceback", "Error")):
                    print("LOG", each[:330], flush=True)
    print("RESULT api", LINE, f"written at {sent} s,", f"answered at {at()} s" if at() < sent + LIMIT_S else f"NOT ANSWERED within {LIMIT_S} s", flush=True)
else:
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        page = p.chromium.launch().new_page(viewport={"width": 1280, "height": 860})
        page.goto(kit.BASE, wait_until="domcontentloaded")
        last, clicked, n = None, set(), 0
        while at() < float(os.environ.get("LIMIT", "700")):
            text = page.evaluate("document.body.innerText")
            buttons = page.evaluate("[...document.querySelectorAll('button')].filter(b => b.offsetParent).map(b => [(b.innerText || b.ariaLabel || '').trim().slice(0, 60), !b.disabled && b.ariaDisabled !== 'true'])")
            state = (text, json.dumps(buttons))
            if state != last:
                last, n = state, n + 1
                page.screenshot(path=str(shots / f"{LINE}-{n:02}-{int(at()):04}.png"))
                print(f"{at():7} s  engine {health()} | " + " / ".join(x for x in text.splitlines() if x.strip())[:700], "\n           buttons:", [b for b, on in buttons if on], "| off:", [b for b, on in buttons if not on], flush=True)
            for name in ("Get started", "Add subscription or API Key"):
                if name not in clicked and [name, True] in buttons:
                    clicked.add(name)
                    page.get_by_role("button", name=name).last.click()
                    print(f"{at():7} s  pressed: {name}", flush=True)
                    break
            time.sleep(2)
    print("RESULT page", LINE, "engine", health(), "at", at(), flush=True)
print("through the line:", json.dumps(line.passed[-8:]), flush=True)
s.stop()
os._exit(0)
