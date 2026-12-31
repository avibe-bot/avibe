"""An Avibe that has been running with its old engine when the first list appears. steady.py WORK SOURCE, with the Python of the installed Avibe.

Nobody touches anything: no restart, no button, no question for an update. A person writes once a minute. The list is word for word that of
avibe-bot/avibe#7422; when the new engine has served for a while, the withdrawal that is prepared for it appears in the same way.
"""
import json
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

signer, server = e.Signer(), ThreadingHTTPServer(("127.0.0.1", 0), e.Index)
threading.Thread(target=server.serve_forever, daemon=True).start()
e.patch_url(f"http://127.0.0.1:{server.server_port}/index/model-hub-engine.json")
Path(e.client.SHIPPED_TRUST_ROOTS_PATH).write_text(json.dumps({"schema_version": 1, "sequence_floor": 1, "roots": [{"key_id": e.KEY, "public_key": signer.public_key}]}))
bad, n = [], [0]


def listed(name):
    return e.envelope_bytes(signer, e.encode(json.loads((HERE / f"lists/{name}.json").read_text())["payload"]), key_id=e.KEY)


def appears(name, want, service, chat):
    """The list is there from now on. Waits until the engine it asks for serves, one message a minute meanwhile."""
    e.served, began, waits, reads = listed(name), time.monotonic(), [], len(e.requests)
    while a.engine() != want:
        n[0] += 1
        took = scene.answered(service, chat, n[0], 100)
        waits.append(took)
        if took is None:
            bad.append(f"message {n[0]} was not answered while the {name} list was taken")
        if time.monotonic() - began > 25 * 60:
            bad.append(f"the {name} list was not taken within 25 minutes")
            print(json.dumps(a.facts()), len(e.requests) - reads, "reads", flush=True)
            return
        time.sleep(max(0, 60 - (took or 0)))
    n[0] += 1
    after = scene.answered(service, chat, n[0], 100)
    e.say(f"the {name} list", taken_after_minutes=round((time.monotonic() - began) / 60, 1), answered_through_it=after, longest_wait=max([w or 999 for w in waits] or [0]), messages=len(waits), **a.facts())
    if after is None:
        bad.append(f"no answer through the engine of the {name} list")


a = e.Avibe("one", automatic=True)
try:
    a.run("vibe", "runtime", "prepare", check=False, timeout=900)
    a.start()
    service = scene.Service(f"http://127.0.0.1:{e.PORT}")
    a.run_engine()
    chat = scene.prepare(service, WORK)
    own = a.engine()
    e.say("installed and at work, no list anywhere", avibe=e.vibe.__version__, own_engine=e.PIN, already_new=own == e.binary(NEW), **a.facts())
    if own in (None, e.binary(NEW)):
        raise SystemExit("this is not the scene: the old engine must be at work")
    time.sleep(120)
    appears("first", e.binary(NEW), service, chat)
    if not bad:
        time.sleep(180)
        if a.engine() != e.binary(NEW):
            bad.append("the new engine did not stay")
        appears("second", e.binary(OLD), service, chat)
except BaseException as error:  # noqa: BLE001
    bad.append(f"{type(error).__name__}: {error}"[:1200])
    print("\n".join(line[:300] for line in a.log().splitlines() if "ngine" in line)[-5000:], flush=True)
finally:
    a.stop()
print(f"RESULT an Avibe that was running, {e.vibe.__version__}: " + ("GREEN" if not bad else f"RED {bad}"), flush=True)
sys.exit(1 if bad else 0)
