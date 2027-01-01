"""A bad engine is taken back: the list names the older one from the start. way_back.py WORK SOURCE, with the Python of the installed Avibe.

1 the first list, both engines in it: every Avibe runs the newer one, a chat is answered
LONG seconds: how long the answer takes that is being written when the engine is withdrawn. It ends whole, or says that it was cut.
2 the second list withdraws the newer one: the older one runs by itself, the same chat is answered, also after a restart
"""
import json
import os
import secrets
import sys
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
WORK, SOURCE = sys.argv[1], sys.argv[2]
OLD, NEW = ((HERE / f"engines/{each}.json").read_bytes() for each in ("v8.1.28-4", "v8.1.37-5"))
sys.argv = [sys.argv[0], WORK, SOURCE, str(HERE / "engines/v8.1.37-5.json")]
sys.path[:0] = [str(HERE), str(HERE.parent / "halfb")]
import engine_channel_e2e as e  # noqa: E402
import scene  # noqa: E402

old_tag, new_tag = (json.loads(each)["asset_release_tag"] for each in (OLD, NEW))
LONG = int(os.environ.get("LONG", "60"))
ROUTINE = os.environ.get("ROUTINE") == "1"  # Nobody presses the button. The answer being written is slower by ten, so that it outlasts the next look and the five minutes after it.
WHOLE = "".join(f"Line {n} of a long answer. " for n in range(1, LONG * 13)) + "THE END."
scene.tape.SCRIPT["M-LONG"] = [("text", WHOLE)]  # Nine characters every 0.03 seconds.
signer, server = e.Signer(), ThreadingHTTPServer(("127.0.0.1", 0), e.Index)
threading.Thread(target=server.serve_forever, daemon=True).start()


def listed(name):
    """Word for word the list of avibe-bot/avibe#7422 and the withdrawal that is prepared for it; only the key is a trial's."""
    payload = e.encode(json.loads((HERE / f"lists/{name}.json").read_text())["payload"])
    return e.envelope_bytes(signer, payload, key_id=e.KEY)


e.patch_url(f"http://127.0.0.1:{server.server_port}/index/model-hub-engine.json")
Path(e.client.SHIPPED_TRUST_ROOTS_PATH).write_text(json.dumps({"schema_version": 1, "sequence_floor": 1, "roots": [{"key_id": e.KEY, "public_key": signer.public_key}]}))
e.say("installed", avibe=e.vibe.__version__, own_engine=e.PIN,
      lists={name: __import__("hashlib").sha256((HERE / f"lists/{name}.json").read_bytes()).hexdigest()[:16] for name in ("first", "second")})
bad = []
a = e.Avibe("one", automatic=True)
try:
    a.run("vibe", "runtime", "prepare", check=False, timeout=900)
    e.served = listed("first")
    a.start()
    service = scene.Service(f"http://127.0.0.1:{e.PORT}")
    a.run_engine()
    seen, began, helped = None, time.monotonic(), []
    while a.engine() != e.binary(NEW):  # The regular check comes every 12 to 18 minutes.
        now = {**a.facts(), "list_reads": len(e.requests), "recorded": bool(list(a.data.rglob("channel/state.json")))}
        if now != seen:
            print(f"    {time.monotonic() - began:5.0f} s  {json.dumps(now)}", flush=True)
            seen = now
        if e.vibe.__version__ == "3.2.10" and time.monotonic() - began > 90 and not helped:
            look = ("from vibe.model_hub_runtime.installer import EngineRuntimeManager; from vibe.model_hub_runtime.engine_channel import EngineChannel; "
                    "from vibe import api; print('avault:', api._resolve_avault_cli_path(), '| the list:', EngineChannel(EngineRuntimeManager()).refresh())")
            helped.append(1)
            print("    without the program of the Vault:", a.run(sys.executable, "-c", look, check=False).stdout.strip()[-400:], flush=True)
            got = a.run(sys.executable, "-c", "from vibe import api; r = api.ensure_avault_installed(); print(r.get('ok'), r.get('version'), str(r.get('message'))[:120])", check=False)
            print("    now installed, as the Vault's page does:", got.stdout.strip()[-300:], got.stderr.strip()[-300:], flush=True)
            a.api("/api/dependencies/model-hub-engine/check", {})
        if time.monotonic() - began > 25 * 60:
            raise SystemExit("the newer engine does not run after 25 minutes")
        time.sleep(3)
    print(f"    the newer engine runs after {time.monotonic() - began:.0f} s, nobody touched anything", flush=True)
    chat = scene.prepare(service, WORK)
    e.say("the first list", runs="the newer engine", chat_answered_after=scene.answered(service, chat, 1, 90), **a.facts())

    (Path(WORK) / "long").mkdir(exist_ok=True)
    made = service.call("projects", {"folder_path": str(Path(WORK) / "long"), "display_name": "Long"})
    other = service.call("sessions", {"project_id": (made.get("project") or made)["id"], "agent_name": "vibey", "model": scene.tape.MODEL, "title": "Long"})["id"]
    scene.tape.PACE[0] = 0.3 if ROUTINE else 0.03
    service.call(f"sessions/{other}/messages", {"text": "CASE-M-LONG", "metadata": {"client_message_id": secrets.token_hex(8)}})
    e.until(lambda: service.call(f"sessions/{other}/turn-state")["foreground"] == "running" and any(x["case"] == "M-LONG" for x in scene.tape.SEEN), "the long answer is being written", 60)
    scene.tape.SCRIPT["M-LONG"] = [("text", "And this is the rest, from the engine that serves now. THE END.")]  # Whoever asks again.
    time.sleep(10)
    e.served, began = listed("second"), time.monotonic()
    if ROUTINE and os.environ.get("PRESS") == "1":
        a.api("/api/dependencies/model-hub-engine/check", {})
    if ROUTINE:
        e.until(lambda: a.row().get("update_state") not in ("applied", "up_to_date"), "the next look finds the withdrawal", 20 * 60)
        print(f"    found after {time.monotonic() - began:.0f} s, by itself: {json.dumps(a.facts())}", flush=True)
        scene.tape.SCRIPT["M-N7"] = [("text", "Answer 7 of the tape.")]
    else:
        a.api("/api/dependencies/model-hub-engine/check", {})
    time.sleep(5)
    # He writes somewhere else while the long answer keeps the engine.
    known, wrote = {x["id"] for x in service.rows(chat)}, time.monotonic()
    service.say(chat, 7)
    said, over, told, shots = [], False, None, [20, 90, 240]
    while time.monotonic() - wrote < 900 and not over:
        for x in service.rows(chat):
            if x["id"] not in known:
                known.add(x["id"])
                said.append((round(time.monotonic() - wrote, 1), x.get("type"), x["author"], (x.get("text") or "")[:200]))
                print(f"    the other chat after {said[-1][0]} s: {said[-1][1:]}", flush=True)
        state = service.call(f"sessions/{chat}/turn-state")
        now = {k: state.get(k) for k in ("foreground", "in_flight", "pending_input_count", "model_recovery")}
        if json.dumps(now) != told:
            told = json.dumps(now)
            print(f"    what the page of the other chat is told after {time.monotonic() - wrote:.0f} s: {told[:700]}", flush=True)
        if shots and time.monotonic() - wrote > shots[0]:
            __import__("subprocess").run([sys.executable, str(HERE / "shot_chat.py"), f"http://127.0.0.1:{e.PORT}/chat/{chat}", str(e.OUT / f"other-{shots.pop(0)}.png")], timeout=180)
        over = state["foreground"] == "idle" and any(who != "user" for _, _, who, _ in said)
        time.sleep(0.5)
    print(f"    the engine then: {'older' if a.engine() == e.binary(OLD) else 'newer'}", flush=True)
    answered = any("Answer 7 of" in text for *_, text in said)
    e.say("he wrote in another chat meanwhile", answered=answered, after=said[-1][0] if said else None, reads=[text for _, _, who, text in said if who != "user"])
    if not answered:
        bad.append("a message written during the withdrawal was turned away")
    e.until(lambda: a.engine() == e.binary(OLD), "the older engine runs", 900)
    moved = round(time.monotonic() - began)
    scene.tape.PACE[0] = 0.03
    first = scene.answered(service, chat, 2, 90)
    e.until(lambda: a.row().get("active_release") == old_tag, "the page names it", 60)
    e.say("withdrawn", runs="the older engine", seconds=moved, chat_answered_after=first, **a.facts())
    a.shot("way-back.png")
    try:
        e.until(lambda: service.call(f"sessions/{other}/turn-state")["foreground"] == "idle", "the long answer has ended", 300)
    except AssertionError as error:
        bad.append(str(error)[:200])
    for x in scene.tape.SEEN:
        if x["case"] == "M-LONG":
            print(f"    the provider was asked: {x['step']}, to go on: {x['asked_to_go_on']}, {x['t'] - scene.tape.SEEN[0]['t']:.0f} s after the first request", flush=True)
    time.sleep(3)
    rows = [(x.get("type"), x["author"], x.get("text") or "") for x in service.rows(other) if x["author"] != "user"]
    asked = sum(x["case"] == "M-LONG" for x in scene.tape.SEEN)
    e.say("the answer that was being written", would_take=LONG, length=len(WHOLE), asked_the_provider=asked,
          rows=[(kind, who, len(text), text[:60], text[-160:]) for kind, who, text in rows])
    if not any(text.rstrip().endswith("THE END.") for _, _, text in rows):
        said = [text for _, _, text in rows if not text.startswith("Line 1 ")]
        bad.append(f"the long answer is not whole; what he reads instead: {said}") if not said else e.say("it was cut, and says so", words=said)
    a.stop()
    a.start()
    a.run_engine()
    e.until(lambda: a.engine() == e.binary(OLD), "the older engine after a restart", 240)
    time.sleep(60)  # The packaged one must not come back.
    again = scene.answered(scene.Service(f"http://127.0.0.1:{e.PORT}"), chat, 3, 90)
    e.say("after a restart", still_older=a.engine() == e.binary(OLD), chat_answered_after=again, **a.facts())
    if None in (first, again) or a.engine() != e.binary(OLD):
        bad.append("not answered, or the withdrawn engine is back")
except BaseException as error:  # noqa: BLE001
    bad.append(f"{type(error).__name__}: {error}"[:1500])
    print("\n".join(line[:300] for line in a.log().splitlines() if "ngine" in line)[-6000:], flush=True)
finally:
    a.stop()
print(f"RESULT the way back, Avibe {e.vibe.__version__}: " + ("GREEN" if not bad else f"RED {bad}"), flush=True)
sys.exit(1 if bad else 0)
