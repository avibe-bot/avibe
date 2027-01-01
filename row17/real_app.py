"""The signed App 3.2.14 of a person takes the real first list by itself. Nothing in the App is changed.

It is started with the automatic update of the engine switched off, so that its own old engine answers first. Then the switch in its settings is
turned on, as the page does it, and nobody touches anything any more.
"""
import json
import time

import scene

NEW, OLD = "model-hub-engine-v8.1.37-5", "model-hub-engine-v8.1.28-4"


def config(path, work):
    text = (scene.Path(__file__).resolve().parent / "config-3214.json").read_text(encoding="utf-8")
    saved = json.loads(text.replace("@WORK@", json.dumps(str(work))[1:-1]))
    saved["update"]["model_hub_engine_auto_update"] = False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(saved), encoding="utf-8")


def row(service):
    try:
        found = next(r for r in service.call("dependencies?id=model-hub-engine")["deps"] if r["id"] == "model-hub-engine")
        return {k: found.get(k) for k in ("active_release", "default_release", "update_state", "update_reason", "auto_update", "last_result")}
    except (OSError, RuntimeError, KeyError, StopIteration) as error:
        return {"active_release": None, "error": str(error)[:120]}


def take(service, chat, must):
    at, n, waits = row(service), 1, []
    print("    at work:", json.dumps(at), flush=True)
    must(at["active_release"] == OLD and at.get("auto_update") is False, f"its own engine is at work: {at['active_release']}")
    took = scene.answered(service, chat, n, 90)
    must(took is not None, f"answered by the old engine after {took} s")
    service.call("dependencies/model-hub-engine/auto-update", {"enabled": True})
    began, last = time.monotonic(), None
    while (at := row(service))["active_release"] != NEW:
        if at != last:
            print(f"    {time.monotonic() - began:5.0f} s  {json.dumps(at)}", flush=True)
            last = at
        if time.monotonic() - began > 26 * 60:
            must(False, "the list was not taken within 26 minutes")
            return
        n += 1
        took = scene.answered(service, chat, n, 100)
        waits.append(took)
        if took is None:
            must(False, f"message {n} was not answered")
        time.sleep(max(0, 30 - (took or 0)))
    must(True, f"it changed by itself {(time.monotonic() - began) / 60:.1f} minutes after the switch was turned on")
    through = []
    for _ in range(3):
        n += 1
        through.append(scene.answered(service, chat, n, 100))
    must(None not in through, f"answered by the new engine after {through} s; the longest wait before: {max([w or 999 for w in waits] or [0])} s in {len(waits)} messages")
    time.sleep(120)
    at = row(service)
    must(at["active_release"] == NEW and scene.health_or_none(service) == "ok", f"two minutes later it still serves: {json.dumps(at)}")
