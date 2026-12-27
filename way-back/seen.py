"""What he sees of an answer when an ordinary Session gives it with its final message, and when it gives it with `vibe send`.

    python seen.py VENV VENV WORKDIR

One service, two chats of one Project, the same question and the same answer, once with the internal key off and once on. The chat, the
Inbox, the list, the search and every notification are read as the page reads them and laid side by side.
"""
import base64
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import time
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).parent))
import talk  # noqa: E402
from talk import HOME, MODEL, NEW, WORK, api, env, must, page, until, up, vibe  # noqa: E402

BROWSER = "https://fcm.googleapis.com/fcm/send/made-up"
PICTURE = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")
FILES = WORK / "made"
ANSWER = (f"**Two** things are left:\n\n1. the *quote*\n2. the train\n\nThe [report](file://{FILES}/report.txt) and a picture:\n\n"
          f"![the hall](file://{FILES}/hall.png)\n\n---\n[Go on] | [Stop here]")
seen, bad_ends = set(), []


def answer(messages):
    """The same words, once as the final message and once by command, which is what the header of the question makes it do."""
    said = "\n".join(text for message in messages if message["role"] == "user" for text in talk.texts(message))
    asked = re.findall(r"QUESTION-(\w+)", said)
    if not asked:
        return None
    name = asked[-1]
    if name in seen:
        return {"final": ""} if name.startswith("send") else {"final": "Done."}
    seen.add(name)
    if name.startswith("final"):
        return {"final": ANSWER}
    head = re.findall(r"\[Topic (ses\w+)/(\d+)", said)
    if not head:
        bad_ends.append(f"no address in the header of {name}")
        return None
    return f"vibe send {head[-1][0]}/{head[-1][1]} <<'M'\n{ANSWER}\nM"


def key(on):
    subprocess.run([f"{NEW}/bin/python", "-c", "from storage.db import get_cached_sqlite_engine as e; from storage import turn_speech as t\n"
                    f"with e().begin() as c: t.set_every_session(c, {on})"], env=env(NEW), cwd=WORK, check=True, timeout=60)


def pushes(message):
    path = WORK / "pushes.jsonl"
    return [each["data"] for each in map(json.loads, path.read_text().splitlines() if path.exists() else ()) if "badge" not in each
            and each["data"].get("message_id") == message["id"]]


#: Of one row or notification alone: who it is, when it came, in which chat. Everything else is compared.
OWN = {"id", "message_id", "session_id", "created_at", "updated_at", "delivered_at", "read_at", "turn_id", "url", "tag", "last_active_at", "at",
       "native_message_id", "token", "latest_message_id", "last_message_at", "latest_at", "activity_at", "title", "timestamp", "sort_at",
       "client_message_id", "seen_at", "last_activity_at", "preview_at", "preview_message_id", "started_at", "ended_at", "duration_ms",
       "anchor_message_id", "elapsed_ms", "completed_at", "response_id", "runtime_key", "native_session_id", "session_anchor"}
#: What is meant to differ, each with its reason. Whatever else differs is a finding.
MEANT = {
    "number": "every message has a number, for him and for the Session: the address it is answered by",
    "quote": "the answer names the question; the page shows that only where the question is not right above it",
    "answer_to": "the same, as it is stored",
    "author_agent_id": "nobody's name: the Session has no Agent of its own here",
    "detached": "how the final message was handed over", "hosted_render_epoch": "the same", "native_search_recovery": "the same",
    "presentation": "the same", "tool_projection": "the same",
}


def plain(value, chat):
    if isinstance(value, dict):
        return {key: plain(item, chat) for key, item in value.items() if key not in OWN}
    if isinstance(value, list):
        return [plain(item, chat) for item in value]
    if isinstance(value, str):
        return re.sub(r"(media|tok|att)[_-][A-Za-z0-9_-]{8,}|/api/[^\s)\"]+|QUESTION-\w+", "…", value.replace(chat, "CHAT"))
    return value


def differ(old, new, where=""):
    if type(old) is not type(new):
        return [f"{where}: {json.dumps(old)[:120]} | {json.dumps(new)[:120]}"]
    if isinstance(old, dict):
        return [line for key in sorted((old.keys() | new.keys()) - MEANT.keys()) for line in (
            differ(old[key], new[key], f"{where}.{key}") if key in old and key in new else [f"{where}.{key} only on the {'old' if key in old else 'new'} road: {json.dumps(old.get(key, new.get(key)))[:160]}"])]
    if isinstance(old, list):
        return [f"{where}: {len(old)} | {len(new)}"] if len(old) != len(new) else [line for n, pair in enumerate(zip(old, new)) for line in differ(*pair, f"{where}[{n}]")]
    return [] if old == new else [f"{where}: {json.dumps(old, ensure_ascii=False)[:160]} | {json.dumps(new, ensure_ascii=False)[:160]}"]


def everything(project, name, on):
    key(on)
    chat = api("sessions", {"agent_backend": "vibey", "project_id": project, "model": MODEL})["id"]
    api(f"sessions/{chat}", {"model": MODEL}, "PATCH")
    talk.say(chat, f"What is left? QUESTION-{name}")
    found = until(lambda: next((row for row in page(chat) if row["author"] == "agent" and "things are left" in (row["text"] or "")), None), 90, f"the answer of {name}")
    until(lambda: api(f"sessions/{chat}/turn-state")["foreground"] == "idle", 60, "the Turn has ended")
    time.sleep(8)
    out = {
        "the chat": [row for row in page(chat)],
        "its unread count": api(f"sessions/{chat}/bootstrap")["unread_count"],
        "the Inbox": [row for row in json.loads(json.dumps(api("inbox")).replace("\\u0000", "")).get("sessions", []) if row.get("session_id", row.get("id")) == chat],
        "the search": [row for row in api(f"search/messages?limit=50&q={quote('things are left')}").get("sessions", []) if row.get("session_id", row.get("id")) == chat],
        "the notifications": pushes(found),
        "the steps of the Turn": api(f"sessions/{chat}/activity"),
        "the list of chats": [row for row in api(f"sessions?project_id={project}").get("sessions", []) if row["id"] == chat],
    }
    print(f"    {name}: {len(out['the chat'])} rows, {out['its unread count']} unread, {len(out['the Inbox'])} in the Inbox, {len(out['the search'])} found, "
          f"{len(out['the notifications'])} notifications", flush=True)
    api(f"sessions/{chat}/mark-read", {})
    return chat, {name_: plain(value, chat) for name_, value in out.items()}, found


def main():
    for folder in (WORK / "home", HOME, FILES, WORK / "project"):
        folder.mkdir(parents=True)
    (FILES / "report.txt").write_text("the report")
    (FILES / "hall.png").write_bytes(PICTURE)
    (site,) = Path(NEW).glob("lib/python*/site-packages")
    shutil.copy(Path(__file__).parent / "receiver.py", site / "sitecustomize.py")
    talk.answer = answer
    threading.Thread(target=talk.ThreadingHTTPServer(("127.0.0.1", talk.PORT), talk.Handler).serve_forever, daemon=True).start()
    subprocess.run([f"{NEW}/bin/python", "-c", talk.SEED], env=env(NEW), cwd=WORK, check=True, timeout=60)
    up(NEW, "the service")
    until(lambda: talk.model_source() or True, 240, "the stand-in is a source")
    api("settings/experimental/topic-list", {"enabled": True}, "PUT")
    public = subprocess.run([f"{NEW}/bin/python", "-c", "import base64;from cryptography.hazmat.primitives.asymmetric import ec;"
                             "from cryptography.hazmat.primitives import serialization as s;print(base64.urlsafe_b64encode(ec.generate_private_key(ec.SECP256R1())"
                             ".public_key().public_bytes(s.Encoding.X962,s.PublicFormat.UncompressedPoint)).decode().rstrip('='))"],
                            capture_output=True, text=True, check=True, env={"PATH": "/usr/bin:/bin"}).stdout.strip()
    must(api("web-push/subscriptions", {"subscription": {"endpoint": BROWSER, "keys": {"p256dh": public, "auth": "A" * 22}}, "explicit_enable": True})["accepted"], "a browser is registered")
    project = api("projects", {"folder_path": str(WORK / "project")})
    project = project.get("project", project)["id"]
    _, old, _ = everything(project, "final1", False)
    chat, new, found = everything(project, "send1", True)
    must(not bad_ends, f"the header gave the address {bad_ends}")
    must((old["its unread count"], len(old["the notifications"]), len(old["the Inbox"]), len(old["the search"])) == (1, 1, 1, 1), "old road: one unread, one notification, one row in the Inbox, found once")
    print("    meant to differ: " + "; ".join(f"{key} ({why})" for key, why in MEANT.items()), flush=True)
    for name in old:
        lines = differ(old[name], new[name])
        must(not lines, f"{name}: the same on both roads" + "".join(f"\n        {line}" for line in lines[:12]))
    # He goes on in it: a tap on a button of the answer, and a quote of it.
    talk.say(chat, "Go on")
    quoted = talk.say(chat, "This one? QUESTION-send2", {"message_id": found["id"], "text": "the train"})
    must(bool(quoted), "he can quote the answer")
    until(lambda: sum("things are left" in (row["text"] or "") for row in page(chat) if row["author"] == "agent") == 2, 90, "it answers again")
    vibe(NEW, "stop")
    print("ALL OK" if not talk.bad else f"FAILED: {len(talk.bad)}", flush=True)
    return 1 if talk.bad else 0


try:
    code = main()
except SystemExit as stop:
    print(f"BAD {stop}", flush=True)
    code = 1
finally:
    subprocess.run([f"{NEW}/bin/vibe", "stop"], env=env(NEW), capture_output=True, timeout=120)
raise SystemExit(code)
