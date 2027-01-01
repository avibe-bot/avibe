"""The list can be read, the engine never comes down whole. again.py WORK SOURCE, with the Python of the installed Avibe.   HOW=cut|stall

He has used this Avibe before. He starts it today, writes a message, and the next as soon as the one before is answered, for MINUTES.
"""
import json
import os
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
WORK, SOURCE = sys.argv[1], sys.argv[2]
HOW, MINUTES = os.environ["MODE"], int(os.environ.get("RATE") or 25)
sys.argv = [sys.argv[0], WORK, SOURCE, str(HERE / "engines/v8.1.37-5.json")]
sys.path[:0] = [str(HERE), str(HERE.parent / "halfb")]
import engine_channel_e2e as e  # noqa: E402
import scene  # noqa: E402

bad, waits = [], []
a = e.Avibe("one", automatic=False)
a.env.update(HTTPS_PROXY=scene.line.open_line(), NO_PROXY="127.0.0.1,localhost")
try:
    a.run("vibe", "runtime", "prepare", check=False, timeout=900)
    a.start()
    service = scene.Service(f"http://127.0.0.1:{e.PORT}")
    a.run_engine()
    chat = scene.prepare(service, WORK)
    a.stop()
    settings = a.data / "config/config.json"
    saved = json.loads(settings.read_text())
    saved["update"]["model_hub_engine_auto_update"] = True
    settings.write_text(json.dumps(saved))
    scene.line.BREAK.update(after=5_000_000, how=HOW)
    began = time.monotonic()
    a.start()
    service = scene.Service(f"http://127.0.0.1:{e.PORT}")
    n, known = 0, set()
    while time.monotonic() - began < MINUTES * 60:
        n += 1
        at = time.monotonic() - began
        try:
            took = scene.answered(service, chat, n, 900)
        except (OSError, RuntimeError) as error:
            took = None
            print(f"    {at:5.0f} s  message {n}: {str(error)[:200]}", flush=True)
        waits.append((round(at), took))
        if took is None or took > 3:
            print(f"    {at:5.0f} s  message {n} waited {took} s", flush=True)
        for r in service.rows(chat):
            if r["id"] not in known:
                known.add(r["id"])
                if r["author"] != "user" and "of the tape" not in (r.get("text") or ""):
                    print(f"    {at:5.0f} s  he reads: {(r.get('text') or '')[:300]!r}", flush=True)
        time.sleep(1)
    long = [(at, took) for at, took in waits if took is None or took > 3]
    blocked = sum(took or 900 for _, took in long)
    e.say(f"the engine never comes down whole: {HOW} after 5 MB", avibe=e.vibe.__version__, minutes=MINUTES, messages=n, those_that_waited=long,
          share_of_the_time=round(blocked / (MINUTES * 60), 2), unanswered=sum(took is None for _, took in waits), **a.facts())
    print("    the connections that broke:", [(each[0], each[3]) for each in scene.line.held], flush=True)
    print("\n".join("    LOG " + line[:230] for line in a.log().splitlines() if "ownload" in line or "lifecycle check" in line)[-5000:], flush=True)
    print("RESULT", HOW, e.vibe.__version__, "waits:", long, flush=True)
except BaseException as error:  # noqa: BLE001
    bad.append(f"{type(error).__name__}: {error}"[:1200])
    print("\n".join(line[:300] for line in a.log().splitlines() if "ngine" in line)[-5000:], flush=True)
finally:
    a.stop()
print("RED " + str(bad) if bad else "DONE", flush=True)
sys.exit(bool(bad))
