"""The list stops offering the new engine without taking it back. stop_offering.py WORK SOURCE, with the Python of the installed Avibe.   MODE=has|never

has: this home took the engine from list 1. List 2 no longer names it: it stays, over a restart too. List 3 takes it back: then it goes.
never: the engine never comes down whole here, and messages are held up. After list 2 nobody waits any more, and the old engine stays.
"""
import json
import os
import sys
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
WORK, SOURCE, MODE = sys.argv[1], sys.argv[2], os.environ["MODE"]
OLD, NEW = ((HERE / f"engines/{each}.json").read_bytes() for each in ("v8.1.28-4", "v8.1.37-5"))
sys.argv = [sys.argv[0], WORK, SOURCE, str(HERE / "engines/v8.1.37-5.json")]
sys.path[:0] = [str(HERE), str(HERE.parent / "halfb")]
import engine_channel_e2e as e  # noqa: E402
import scene  # noqa: E402

signer, server = e.Signer(), ThreadingHTTPServer(("127.0.0.1", 0), e.Index)
threading.Thread(target=server.serve_forever, daemon=True).start()
e.patch_url(f"http://127.0.0.1:{server.server_port}/index/model-hub-engine.json")
Path(e.client.SHIPPED_TRUST_ROOTS_PATH).write_text(json.dumps({"schema_version": 1, "sequence_floor": 1, "roots": [{"key_id": e.KEY, "public_key": signer.public_key}]}))
bad, n = [], [0]


def listed(name):
    return e.envelope_bytes(signer, e.encode(json.loads((HERE / f"lists/{name}.json").read_text())["payload"]), key_id=e.KEY)


def must(ok, what):
    print(("ok  " if ok else "BAD ") + what, flush=True)
    if not ok:
        bad.append(what)


def write(seconds=900):
    n[0] += 1
    return scene.answered(service, chat, n[0], seconds)


def check():
    a.api("/api/dependencies/model-hub-engine/check", {})
    time.sleep(8)


a = e.Avibe("one", automatic=MODE == "has")
a.env.update(HTTPS_PROXY=scene.line.open_line(), NO_PROXY="127.0.0.1,localhost")
try:
    a.run("vibe", "runtime", "prepare", check=False, timeout=900)
    if MODE == "has":
        e.served = listed("first")
    a.start()
    service = scene.Service(f"http://127.0.0.1:{e.PORT}")
    a.run_engine()
    if MODE == "has":
        e.until(lambda: a.engine() == e.binary(NEW), "the new engine from list 1", 1500)
        chat = scene.prepare(service, WORK)
        e.served = listed("fewer")
        check()
        e.say("list 2 no longer names it", **a.facts())
        time.sleep(60)
        must(a.engine() == e.binary(NEW) and write(60) is not None, "who has the new engine keeps it, and it answers")
        a.stop(); a.start()
        service = scene.Service(f"http://127.0.0.1:{e.PORT}")
        a.run_engine()
        e.until(lambda: a.engine(), "an engine after the restart", 240)
        time.sleep(60)
        must(a.engine() == e.binary(NEW) and write(60) is not None, "after a restart too")
        e.say("after a restart", **a.facts())
        e.served = listed("withdrawn3")
        check()
        e.until(lambda: a.engine() == e.binary(OLD), "the older engine after list 3", 600)
        must(write(120) is not None, "list 3 takes it back all the same, and the older one answers")
        e.say("list 3", **a.facts())
    else:
        chat = scene.prepare(service, WORK)
        e.served = listed("first")
        a.stop()
        settings = a.data / "config/config.json"
        saved = json.loads(settings.read_text())
        saved["update"]["model_hub_engine_auto_update"] = True
        settings.write_text(json.dumps(saved))
        scene.line.BREAK.update(after=5_000_000, how="stall")
        a.start()
        service, began = scene.Service(f"http://127.0.0.1:{e.PORT}"), time.monotonic()
        before = []
        while time.monotonic() - began < 60 or not any(took is None or took > 3 for took in before):
            before.append(write())
            if time.monotonic() - began > 900:
                break
        e.say("with list 1", waits=before, **a.facts())
        must(any(took is None or took > 3 for took in before), "the scene is there: a message was held up by the download")
        e.served = listed("fewer")
        reads, began, after = len(e.requests), time.monotonic(), []
        while len(e.requests) == reads and time.monotonic() - began < 1500:  # It looks by itself.
            after.append((round(time.monotonic() - began), write()))
            time.sleep(2)
        seen = round(time.monotonic() - began)
        calm = []
        while time.monotonic() - began < seen + 1200:
            calm.append(write())
            time.sleep(5)
        e.say("list 2", seen_after=seen, waits_until_then=[each for each in after if each[1] is None or each[1] > 3], messages_since=len(calm), longest_wait_since=max(w or 900 for w in calm), reads=len(e.requests) - reads, **a.facts())
        must(max(w or 900 for w in calm) < 4, "after list 2 nobody waits for twenty minutes")
        must(a.engine() == e.binary(OLD), "the old engine goes on serving")
        scene.line.BREAK.clear()
        e.served = listed("withdrawn3")
        check()
        must(a.engine() == e.binary(OLD) and write(60) is not None, "and list 3 changes nothing here")
except BaseException as error:  # noqa: BLE001
    bad.append(f"{type(error).__name__}: {error}"[:1500])
    print("\n".join(line[:300] for line in a.log().splitlines() if "ngine" in line)[-6000:], flush=True)
finally:
    a.stop()
print(f"RESULT the list stops offering, {MODE}, Avibe {e.vibe.__version__}: " + ("GREEN" if not bad else f"RED {bad}"), flush=True)
sys.exit(1 if bad else 0)
