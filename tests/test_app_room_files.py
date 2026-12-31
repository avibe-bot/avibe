"""What a partner sends into a room of a chat app, by each app's own adapter: the words, a picture as a picture, a file as a file."""
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from modules.im import MessageContext
from modules.im.base import SendRejected
from tests.test_app_rooms import bind, bot, heard, send  # noqa: F401
from tests.test_vibey_agent import engine, published, session  # noqa: F401

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 32


@pytest.fixture
def files(tmp_path):
    (tmp_path / "plot.png").write_bytes(PNG)
    (tmp_path / "notes.pdf").write_bytes(b"%PDF-1.4")
    return "Both at once.\n" + f"![plot](file://{tmp_path}/plot.png)\n[notes](file://{tmp_path}/notes.pdf)"


quoted = []  # What each of Telegram's own messages answers.
read = []  # What he can read there: words, captions, names of files.


def telegram(monkeypatch, breaks):
    from config.v2_config import TelegramConfig
    from modules.im.telegram import TelegramBot, telegram_api

    seen = []
    quoted.clear()

    async def call_api(_token, method, payload=None, **_):
        seen.append(("text", payload.get("message_thread_id")))
        read.append(payload.get("text") or payload.get("rich_message"))
        quoted.append(payload.get("reply_parameters"))
        return {"result": {"message_id": len(seen)}}

    async def multipart(_token, method, payload, path, field, **_):
        breaks(field)
        seen.append((field, payload.get("message_thread_id")))
        read.append(payload.get("caption"))
        quoted.append(payload.get("reply_parameters"))
        return {"result": {"message_id": len(seen)}}

    monkeypatch.setattr(telegram_api, "call_api", call_api)
    monkeypatch.setattr(telegram_api, "send_multipart_file", multipart)
    return TelegramBot(TelegramConfig(bot_token="123456:test-token")), seen


def discord(monkeypatch, breaks):
    import modules.im.discord as adapter
    from tests.test_discord_indicator_target import _bot, _TextChannel, _Thread

    seen, above = [], _TextChannel("100")
    thread = _Thread("7", parent=above)

    async def post(content=None, file=None, **_):
        breaks("photo" if file and file.filename.endswith("png") else "document" if file else "text")
        seen.append(("document" if file else "text", 7))
        read.append(file.filename if file else content)
        return SimpleNamespace(id=len(seen))

    thread.send, thread.guild, above.send = post, SimpleNamespace(id=1), AsyncMock(side_effect=AssertionError("the channel above it"))
    monkeypatch.setattr(adapter.discord, "Thread", _Thread)
    client = _bot({"100": above, "7": thread})
    client.settings_manager, client._is_allowed_guild = None, lambda _: True
    return client, seen


def slack(monkeypatch, breaks):
    from config.v2_config import SlackConfig
    from modules.im.slack import SlackBot

    seen = []

    async def upload(**kwargs):
        breaks("photo" if kwargs["filename"].endswith("png") else "document")
        seen.append(("document", kwargs["thread_ts"]))
        read.append(kwargs["title"])
        return {"file": {"id": "F1"}}

    async def post(**kwargs):
        seen.append(("text", kwargs["thread_ts"]))
        read.append(kwargs)
        return {"ts": "9"}

    client = SlackBot(SlackConfig(bot_token="xoxb-test"))
    client._ensure_clients = lambda: None
    client.web_client = SimpleNamespace(chat_postMessage=post, files_upload_v2=upload)
    return client, seen


def lark(monkeypatch, breaks):
    import modules.im.feishu as adapter
    from config.v2_config import LarkConfig

    seen = []

    async def reply(parent, kind, content, **_):
        read.append(content if kind == "interactive" else None)
        seen.append(({"interactive": "text", "image": "photo", "file": "document"}[kind], parent))
        return SimpleNamespace(success=lambda: True, data={"message_id": str(len(seen))})

    class Uploads:
        @asynccontextmanager
        async def post(self, url, data=None, **_):
            breaks("photo" if url.endswith("/images") else "document")
            read.extend(value for options, _, value in data._fields if options["name"] == "file_name")
            yield SimpleNamespace(json=AsyncMock(return_value={"code": 0, "data": {"image_key": "i", "file_key": "f"}}))

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

    monkeypatch.setattr(adapter.aiohttp, "ClientSession", Uploads)
    client = adapter.FeishuBot(LarkConfig(app_id="app-id", app_secret="app-secret"))
    client._get_tenant_token = AsyncMock(return_value="token")
    client._api = SimpleNamespace(reply_message=reply)
    return client, seen


def wechat(monkeypatch, breaks):
    import modules.im.wechat as adapter
    from config.v2_config import WeChatConfig

    seen, meta = [], {"encrypt_query_param": "p", "aes_key": "k", "file_size": 3, "file_size_ciphertext": 16}

    async def send_message(_url, _token, _user, _context, items, **_):
        seen.append(({1: "text", 2: "photo", 4: "document"}[items[0]["type"]], None))
        read.append({1: items[0].get("text_item"), 4: (items[0].get("file_item") or {}).get("file_name")}.get(items[0]["type"]))
        return {}

    def uploads(kind):
        async def upload(*_, **__):
            breaks(kind)
            return meta
        return upload

    monkeypatch.setattr(adapter.wechat_api, "send_message", send_message)
    monkeypatch.setattr(adapter.wechat_cdn, "upload_image_to_cdn", uploads("photo"))
    monkeypatch.setattr(adapter.wechat_cdn, "upload_file_to_cdn", uploads("document"))
    return adapter.WeChatBot(WeChatConfig(bot_token="token", base_url="https://ilinkai.weixin.qq.com")), seen


#: Each app: where it was asked, and where that is by the app's own names. Discord and Slack show a file that is a picture as one.
APPS = {
    telegram: ("telegram::channel::C", "7", "photo", 7), discord: ("discord::channel::100", "7", "document", 7),
    slack: ("slack::channel::C", "17.1", "document", "17.1"), lark: ("lark::channel::C", "om_1", "photo", "om_1"),
    wechat: ("wechat::user::A", None, "photo", None),
}


@pytest.fixture(params=APPS, ids=lambda app: app.__name__)
def app(request, send, engine, monkeypatch):  # noqa: F811
    invoke, _, controller = send
    scope, thread, picture, place = APPS[request.param]
    broken = {}

    def breaks(kind):
        if kind in broken:
            raise broken[kind]

    client, seen = request.param(monkeypatch, breaks)
    name = request.param.__name__
    controller.im_clients[name] = client
    channel = scope.rpartition("::")[2]
    bind(engine, scope, chat=channel)
    number = heard(engine, invoke.sid, MessageContext("A", channel, name, thread, "172", {"is_dm": name == "wechat"}))
    room = scope + (f"::thread::{thread}" if thread else "")
    return SimpleNamespace(say=lambda words: invoke(room, words, number=number), seen=seen, broken=broken, name=name, picture=picture, place=place)


async def test_words_a_picture_and_a_file_go_where_he_asked(app, files):
    said = await app.say(files)
    assert said["ok"] and not {"lost_files", "unconfirmed", "unsent"} & said.keys()
    assert app.seen == [("text", app.place), (app.picture, app.place), ("document", app.place)]
    assert app.name != "telegram" or quoted == [{"message_id": 172}, None, None]


async def test_a_picture_without_a_name_goes_alone(app, tmp_path):
    (tmp_path / "plot.png").write_bytes(PNG)
    assert (await app.say(f"![](file://{tmp_path}/plot.png)"))["ok"]
    assert app.seen == [(app.picture, app.place)] and (app.name != "telegram" or quoted == [{"message_id": 172}])


async def test_a_file_is_not_named_above_itself(app, tmp_path):
    """The owner's first try in Slack, 2026-12-29: under the words the names stood once more, and then came the files."""
    (tmp_path / "notes.pdf").write_bytes(b"%PDF-1.4")
    read.clear()
    assert (await app.say(f"Here.\n\n[notes.pdf](file://{tmp_path}/notes.pdf)\n"))["ok"]
    assert str(read).count("notes.pdf") == (2 if app.name == "discord" else 1), read


async def test_what_the_app_does_not_name_keeps_its_name_in_the_words(app, tmp_path):
    """Two pictures without a word say nothing of which is which, and Discord shows the name on the disk."""
    (tmp_path / "x1.png").write_bytes(PNG)
    (tmp_path / "x2.pdf").write_bytes(b"%PDF-1.4")
    read.clear()
    assert (await app.say(f"Here.\n\n![Before](file://{tmp_path}/x1.png)\n\n[Contract Miller](file://{tmp_path}/x2.pdf)"))["ok"]
    said = str(read)
    assert said.count("Before") == 1 and said.count("Contract Miller") == 1, read


@pytest.fixture
def unheard(app, monkeypatch):
    """What the system shows for a model that did not send it: no command waits for what became of it."""
    from core import speech

    whole = speech.send_to_room
    monkeypatch.setattr(speech, "send_to_room", lambda *args, **more: whole(*args, **more, heard=False))
    read.clear()
    return app


def _says_lost(app, words, name):
    return (f"not deliver {name}" if app.name == "wechat" else f"not sent: {name}") in str(words)


@pytest.mark.parametrize("silent", [False, True])
async def test_a_lost_file_nobody_hears_of_leaves_its_name_and_is_said(unheard, tmp_path, silent):
    (tmp_path / "notes.pdf").write_bytes(b"%PDF-1.4")
    unheard.broken["document"] = TimeoutError() if silent else SendRejected("too large")
    said = await unheard.say(f"Here.\n\n[notes.pdf](file://{tmp_path}/notes.pdf)")
    assert said["ok"] and ("unconfirmed" if silent else "lost_files") in said
    assert "notes.pdf" in str(read[0]) and len(unheard.seen) == 2 and _says_lost(unheard, read[1], "notes.pdf"), read


@pytest.mark.parametrize("silent", [False, True])
async def test_the_line_about_a_file_is_not_the_word(unheard, send, engine, tmp_path, monkeypatch, silent):  # noqa: F811
    """Nothing of the word is there, so it was not said, whatever became of the line."""
    (tmp_path / "notes.pdf").write_bytes(b"%PDF-1.4")
    unheard.broken["document"] = SendRejected("too big")
    if silent:
        monkeypatch.setattr(send[2].im_clients[unheard.name], "send_message", AsyncMock(side_effect=TimeoutError("no answer")))
    said = await unheard.say(f"[](file://{tmp_path}/notes.pdf)")
    assert (said["code"], said["reason"]) == ("room_refused", "too big") and len(unheard.seen) == (0 if silent else 1)
    with engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT json_extract(metadata_json,'$.carried_ids') FROM messages WHERE json_type(metadata_json,'$.carried_ids') IS NOT NULL").scalars().all() == ["[]"]


async def test_behind_a_time_out_the_other_files_are_said_too(unheard, tmp_path):
    for name in ("a.pdf", "b.pdf"):
        (tmp_path / name).write_bytes(b"%PDF-1.4")
    unheard.broken["document"] = TimeoutError()
    await unheard.say(f"Here.\n\n[a.pdf](file://{tmp_path}/a.pdf) [b.pdf](file://{tmp_path}/b.pdf)")
    assert "document" not in dict(unheard.seen)
    assert _says_lost(unheard, read[1:], "a.pdf") and "b.pdf" in str(read[1:]), read


async def test_a_number_of_ours_is_no_message_of_telegram(monkeypatch, tmp_path):
    """An ordinary Session gets an answer to its message 50414, and sends a picture then: ``answers`` in its context is our number."""
    (tmp_path / "plot.png").write_bytes(PNG)
    client, seen = telegram(monkeypatch, lambda _: None)
    context = MessageContext("A", "C", "telegram", None, None, {"answers": 50414, "message_number": 50415})
    assert await client.upload_image_from_path(context, str(tmp_path / "plot.png")) and await client.upload_file_from_path(context, str(tmp_path / "plot.png"))
    assert [kind for kind, _ in seen] == ["photo", "document"] and quoted == [None, None]


@pytest.mark.parametrize("silent", [False, True])
async def test_a_file_alone_that_did_not_get_there_was_not_sent(app, tmp_path, silent):
    (tmp_path / "notes.pdf").write_bytes(b"%PDF-1.4")
    app.broken["document"] = TimeoutError("no answer") if silent else SendRejected("too big")
    said = await app.say(f"[](file://{tmp_path}/notes.pdf)")
    assert (said["code"], said.get("reason")) == (("room_not_confirmed", None) if silent else ("room_refused", "too big")) and app.seen == []


async def test_what_the_app_refuses_is_named_with_its_reason_and_the_rest_arrives(app, files):
    app.broken["document" if app.picture == "photo" else "photo"] = SendRejected("too big")
    said = await app.say(files)
    lost = "notes" if app.picture == "photo" else "plot"
    assert said["ok"] and said["app"] == app.name and not {"unconfirmed", "unsent"} & said.keys()
    assert said["lost_files"] == [f"{lost} (too big)"]
    assert len(app.seen) == 2 and app.seen[0][0] == "text"


async def test_a_picture_the_app_refuses_as_one_goes_as_a_file(app, files):
    if app.picture != "photo":
        pytest.skip("this app has one way for both")
    app.broken["photo"] = SendRejected("not this size")
    assert (await app.say(files))["ok"]
    assert [kind for kind, _ in app.seen] == ["text", "document", "document"]


async def test_where_the_app_is_silent_nothing_is_sent_a_second_time(app, files):
    """It may have the picture already: neither as a file, nor what stands behind it."""
    app.broken["photo"] = TimeoutError("no answer")
    said = await app.say(files)
    assert said["ok"] and said["unconfirmed"] == ["plot"] and said["unsent"] == ["notes"] and "lost_files" not in said
    assert [kind for kind, _ in app.seen] == ["text"]


async def test_a_live_database_goes_nowhere(app, tmp_path):
    from config import paths

    said = await app.say(f"Here [state](file://{paths.get_sqlite_state_path()})")
    assert not said["ok"] or said["lost_files"] == ["state (a live database of Avibe is not sent)"]
    assert "document" not in [kind for kind, _ in app.seen]
