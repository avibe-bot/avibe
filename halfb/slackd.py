"""Slack, played on 127.0.0.1: Web API and Socket Mode as far as the service uses them. No Slack is reached. The service's own
client is untouched but for its address, one constant of slack_sdk in this throw-away environment."""
import asyncio
import html
import json
from pathlib import Path
import threading
import time

from aiohttp import web

PORT, TEAM, USER, BOT_USER, CHANNEL = 18973, "T00006972", "U00006972", "U00006973", "D00006972"
CALLS, LIVE = [], {}  # every call, and the messages that stand in the chat now: ts -> payload
_ws, _loop, _n = [None], [None], [0]


def redirect(venv):
    file = next(Path(venv).glob("lib/python3*/site-packages/slack_sdk/web/async_base_client.py"))
    text = file.read_text()
    assert text.count('"https://slack.com/api/"') == 1, "the constant is elsewhere"
    file.write_text(text.replace('"https://slack.com/api/"', f'"http://127.0.0.1:{PORT}/api/"'))


def text_of(payload):
    """What a person reads: the body, and everything beside it."""
    blocks = payload.get("blocks") or []
    blocks = json.loads(blocks) if isinstance(blocks, str) else blocks
    bodies, beside = [], []
    for b in blocks:
        if b["type"] == "markdown":
            bodies.append(b["text"])
        elif b["type"] == "section" and isinstance(b.get("text"), dict):
            bodies.append(b["text"]["text"])
        elif b["type"] == "rich_text":
            bodies.append(json.dumps(b, ensure_ascii=False))
        else:
            beside.append(json.dumps(b, ensure_ascii=False)[:300])
    body = "\n".join(bodies) if bodies else payload.get("text", "")
    return html.unescape(body), beside


async def _api(request):
    method, raw = request.match_info["method"], await request.read()
    if request.content_type == "application/json":
        data = json.loads(raw or b"{}")
    else:
        data = {**dict(request.query), **dict(await request.post())} if raw or request.query else {}
    CALLS.append(dict(t=time.time(), method=method, data={k: v for k, v in data.items() if k != "token"}))
    ok = dict(ok=True)
    if method == "apps.connections.open":
        ok["url"] = f"ws://127.0.0.1:{PORT}/link"
    elif method == "auth.test":
        ok.update(user="made-up-bot", user_id=BOT_USER, team="Made up", team_id=TEAM, bot_id="B00006972", url="https://made-up.invalid/")
    elif method == "users.info":
        ok["user"] = dict(id=data.get("user"), team_id=TEAM, is_bot=data.get("user") == BOT_USER, name="made-up", real_name="Made Up", profile=dict(display_name="Made Up"))
    elif method in ("conversations.info", "conversations.open"):
        ok["channel"] = dict(id=CHANNEL, user=USER, is_im=True, is_channel=False, is_private=True, is_ext_shared=False)
    elif method == "conversations.replies":
        ok["messages"] = []
    elif method == "chat.postMessage":
        _n[0] += 1
        ts = f"{int(time.time())}.{_n[0]:06d}"
        LIVE[ts] = data
        ok.update(channel=CHANNEL, ts=ts, message=dict(ts=ts, text=data.get("text", "")))
    elif method == "chat.update":
        LIVE[data["ts"]] = {**LIVE.get(data["ts"], {}), **data}
        ok.update(channel=CHANNEL, ts=data["ts"], text=data.get("text", ""))
    elif method == "chat.delete":
        LIVE.pop(data["ts"], None)
        ok.update(channel=CHANNEL, ts=data["ts"])
    return web.json_response(ok)


async def _link(request):
    ws = web.WebSocketResponse()
    await ws.prepare(request)
    await ws.send_json(dict(type="hello", num_connections=1, connection_info=dict(app_id="A00006972")))
    _ws[0] = ws
    async for _ in ws:
        pass
    return ws


def serve():
    ready = threading.Event()

    async def run():
        app = web.Application()
        app.router.add_route("*", "/api/{method}", _api)
        app.router.add_get("/link", _link)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", PORT).start()
        _loop[0] = asyncio.get_running_loop()
        ready.set()
        await asyncio.Event().wait()
    threading.Thread(target=lambda: asyncio.run(run()), daemon=True).start()
    ready.wait(20)


def connected():
    return _ws[0] is not None and not _ws[0].closed


def dm(words, thread=None):
    """One direct message of his, or his answer in the thread of an earlier one. -> its ts"""
    _n[0] += 1
    ts = f"{int(time.time())}.{_n[0]:06d}"
    event = dict(type="message", user=USER, channel=CHANNEL, channel_type="im", team=TEAM, ts=ts, event_ts=ts, text=words, **({"thread_ts": thread} if thread else {}))
    payload = dict(type="event_callback", team_id=TEAM, api_app_id="A00006972", event=event, event_id=f"Ev{_n[0]:08d}", event_time=int(time.time()),
                   authorizations=[dict(team_id=TEAM, user_id=BOT_USER, is_bot=True, is_enterprise_install=False)])
    asyncio.run_coroutine_threadsafe(_ws[0].send_json(dict(type="events_api", envelope_id=f"env-{_n[0]}", accepts_response_payload=False, payload=payload)), _loop[0]).result(20)
    return ts
