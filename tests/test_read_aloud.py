"""A partner's message read aloud: what is said, in which pieces and whose voice, and who may ask for it."""
import asyncio
import json
import time
from types import SimpleNamespace

from aiohttp import web
import pytest

from config import paths
from core import read_aloud, speech_stream
from core.handlers.device_voice import speech_prose
from storage.models import messages
from tests.test_device_voice import audio, site
from tests.test_partner_topic_talk import create, end, start, talk  # noqa: F401
from tests.test_partner_topics import management_http, partner  # noqa: F401
from tests.test_quotes_both_ways import _say, _spoken
from tests.test_rooms import PERSON, here  # noqa: F401
from tests.test_session_delivery_fsm import _activate, _context, _fsm_schema_template, managers  # noqa: F401
from tests.test_vibey_agent import published  # noqa: F401

WORDS = """## 今天

查好了，明天上海有小雨，十二到十七度，出门带把伞。版本 3.2.15 在 22:08 装好了，用 `vibe who` 看得到。

- 开会
- 交合同 ✅

| 城市 | 温度 |
|---|---|
| 上海 | 12 |

```py
print("not said")
```

见 [说明](https://example.com/a)，网址是 https://example.com/b 。

---

后面还有一段。"""


def test_a_message_is_said_from_beginning_to_end_without_tables_code_and_addresses():
    assert "".join("".join(read_aloud.pieces(WORDS)).split()) == (
        "今天。查好了，明天上海有小雨，十二到十七度，出门带把伞。版本3.2.15在22:08装好了，用vibewho看得到。"
        "开会。交合同。见说明，网址是。后面还有一段。")
    # The voice box's own projection is as it was: up to the rule, and without words set as code.
    assert speech_prose("用 `vibe who` 看。\n\n---\n\n后面。") == "用 看。"


@pytest.mark.parametrize("text", [
    WORDS,
    "Done. The build is green, all 5 checks passed, and version 3.2.15 is on your Mac. It took 47 seconds. " * 6,
    "这是一句没有句号的很长的话" * 40,
    "x" * 900,
    "好。" * 80,
])
def test_pieces_fit_the_road_and_lose_nothing(text):
    pieces = read_aloud.pieces(text)
    assert all(0 < len(piece) <= 120 and read_aloud._width(piece) <= 51 for piece in pieces)
    if text is not WORDS:
        assert "".join("".join(pieces).split()).rstrip("。.") == "".join(text.split()).rstrip("。.")
    # The first is waited for, so it is short unless it is one sentence; none is so short that the next could not follow.
    assert all(read_aloud._width(piece) >= 7 for piece in pieces[:-1])


def test_a_hash_or_an_id_is_no_word_and_a_name_with_a_number_is():
    said = lambda text: " ".join(read_aloud.pieces(text))  # noqa: E731
    assert said("两条回信都收到了：run `0453b27da4ed` 和 msg_0065f3c8f8a5，已合入 cbef202c。") == "两条回信都收到了：run 和 ，已合入 。"
    assert said("看 run-0453b27da4ed、sesq3f9rzz5td 和 1b4e28ba-2fa1-11d2-883f-0016d3cca427 吧。") == "看 run-、和 吧。"
    kept = "9am-5pm，24h-48h，10k-20k，Dec1-Dec31，Q1-Q4-2026，v2-beta-1，claude-3-5-sonnet-20241022，iOS18-iOS26，decade1，100ms-200ms，qwen3-235b-a22b，1920x1080px，rc49_after_rc50，1h30m20s，1d12h30m，2h15min30s。"
    assert "".join(said(kept).split()) == kept
    kept = "iPhone18Pro 和 gemini-4-neon-high 都试过，3.3.0rc7 在 2026-12-31 装好，用了 1234567 字，编号 PR7238。"
    assert "".join(said(kept).split()) == "".join(kept.split())
    # Figures and capitals are said one by one, so a piece holds fewer of them.
    assert max(map(len, read_aloud.pieces("0123456789" * 30))) == 50


def test_the_first_piece_is_heard_soon_and_the_second_is_there_in_time():
    # The first two may end at a comma, no later one.
    assert read_aloud.pieces("可以，不过先说清楚：我对你的了解还很有限，下面只是基于我们互动的印象，不是人格定论。而且还有一句，它也有逗号，而且还相当长，所以不在逗号处断开。") == [
        "可以，不过先说清楚：", "我对你的了解还很有限，", "下面只是基于我们互动的印象，不是人格定论。", "而且还有一句，它也有逗号，而且还相当长，所以不在逗号处断开。"]
    # Half a second of sound would be over long before the next piece is made.
    assert read_aloud.pieces("好的。" + "接下来的这一句要长得多而且里面没有逗号可以断开。" * 2)[0] == "好的。接下来的这一句要长得多而且里面没有逗号可以断开。"
    assert read_aloud.pieces("Yes, 3,000 people came at 1:30 pm, and all of them stayed until the very end, which nobody had expected.") == [
        "Yes, 3,000 people came at 1:30 pm,", "and all of them stayed until the very end,", "which nobody had expected."]
    # So little is not worth two.
    assert read_aloud.pieces("已经替你订好了，靠窗的位子，六点半到。") == ["已经替你订好了，靠窗的位子，六点半到。"]


@pytest.mark.parametrize("text", ["", "| a |\n|---|\n| 1 |", "```\ncode\n```", "……\n\n——\n\n✅"])
def test_where_nothing_can_be_said_there_is_no_piece(text):
    assert read_aloud.pieces(text) == []


def test_nothing_of_a_message_is_lost_but_the_address_itself():
    said = lambda text: " ".join(" ".join(read_aloud.pieces(text)).split())  # noqa: E731
    # Chinese has no space beside an address.
    assert said("请看https://example.com/a，谢谢你。明天见。") == "请看，谢谢你。明天见。"
    assert said("写给alice@example.com就好，或者看docs.example.com/start。") == "写给就好，或者看。"
    assert said("See(https://example.com) for details.") == "See() for details."
    assert said("Visit https://example.com/a,then go on. Look at github.com/avibe-bot/avibe/pull/7186.") == "Visit ,then go on. Look at ."
    assert said("Node.js/Deno, and/or core/read_aloud.py, @types/node: http://127.0.0.1:5123/x?y=1&z=2!") == "Node.js/Deno, and/or core/read_aloud.py, @types/node:"
    # A bare name is the subject of its sentence, not a place to go to.
    assert said("avibe.bot 不保存录音，改在 main.py 里。") == "avibe.bot 不保存录音，改在 main.py 里。"
    assert said("It returns List<String> now.\n\nAnd this goes on.") == "It returns List now. And this goes on."
    assert said("<details>\n<summary>more</summary>\n\nInside.\n\n</details>\n\nAfter.") == "Inside. After."
    assert said("按一下 ` 键，再回车。\n\n好了。") == "按一下 键，再回车。好了。"
    # The voice box leaves such paragraphs out, as it did.
    assert speech_prose("It returns List<String> now.\n\nAnd this goes on.") == ""
    assert speech_prose("按一下 ` 键。") == "按一下"


def test_a_very_long_message_is_cut_in_no_time_and_dashes_are_no_piece():
    began = time.perf_counter()
    words = "这是一句没有句号的很长的话" * 4000
    assert "".join(read_aloud.pieces(words)).rstrip("。") == words and time.perf_counter() - began < 1
    for run in ("a" * 60_000, "a." * 30_000, "a+" * 30_000, "a:/" * 20_000, "x@" * 30_000):
        began = time.perf_counter()
        read_aloud.pieces(f"字{run}")
        assert time.perf_counter() - began < 1, run[:4]
    assert read_aloud.pieces("-" * 150 + "a") == ["-" * 30 + "a."]


def _config(instance_id, joined=True):
    return SimpleNamespace(remote_access=SimpleNamespace(vibe_cloud=SimpleNamespace(instance_id=instance_id, is_runtime_paired=lambda: joined)))


def test_what_avibe_bot_last_said_is_kept_for_this_instance_alone(tmp_path, monkeypatch):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    assert not read_aloud.offers(_config("one"))
    read_aloud.heard("one", True)
    assert read_aloud.offers(_config("one")) and not read_aloud.offers(_config("two")) and not read_aloud.offers(_config(None))
    assert not read_aloud.offers(_config("one", joined=False))
    # The answer to a later report leaves the word out; so does one to another Avibe this home has become since.
    for later in ("one", "two"):
        read_aloud.heard("one", True)
        read_aloud.heard(later, False)
        assert not read_aloud.offers(_config("one"))


def test_the_answer_to_the_regular_report_says_whether_it_is_offered(tmp_path, monkeypatch):
    from tests.test_remote_access_vibe_cloud import _config
    from vibe import remote_access

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    config = _config()
    config.remote_access.vibe_cloud.backend_url = "https://backend.test"
    config.remote_access.vibe_cloud.instance_secret = "synthetic"
    monkeypatch.setattr(remote_access, "runtime_status_payload", lambda *args, **kwargs: {"event": "heartbeat"})

    def report(said):
        def ask(*args, **kwargs):
            if said is None:
                raise OSError("away")
            return {"ok": True, **said}
        monkeypatch.setattr(remote_access, "_post_runtime_status", ask)
        assert remote_access.report_runtime_status(config)["ok"] is (said is not None)
        return read_aloud.offers(config)

    # A report that did not get through takes nothing back; an answer without the word does.
    assert [report(said) for said in ({}, {"read_aloud": True}, None, {"read_aloud": "yes"}, {"read_aloud": True}, {})] == [
        False, True, True, False, True, False]


@pytest.fixture
async def cloud(monkeypatch):
    """avibe.bot, as far as speech goes. ``answers`` are the statuses it gives, the last one again and again; ``sounds`` what it
    sends to whoever asks for a stream, and between them what it waits for."""
    here = SimpleNamespace(asked=[], answers=[200], slow=0, spoken=(audio(), "audio/wav"), accepts=set(),
                           validators=[], sounds=[], left=0)
    asked, answers = here.asked, here.answers

    async def speech(request):
        asked.append((await request.json(), request.headers.get("X-Avibe-Speech-Use")))
        here.validators.append(request.headers.get("X-Avibe-Speech-Config"))
        await asyncio.sleep(here.slow)
        status = answers.pop(0) if len(answers) > 1 else answers[0]
        here.accepts.add(request.headers.get("Accept"))
        body, kind = here.spoken
        if status != 200:
            return web.Response(status=status)
        if here.sounds and request.headers.get("X-Avibe-Speech-Stream") == "1":
            answer = web.StreamResponse(headers={"Content-Type": "text/event-stream; profile=avibe-speech-v1"})
            await answer.prepare(request)
            for each in here.sounds:
                if isinstance(each, bytes):
                    await answer.write(each)
                    continue
                while not each.is_set():
                    await asyncio.sleep(.01)
                    if request.transport is None or request.transport.is_closing():
                        here.left += 1
                        return answer
            return answer
        return web.Response(body=body, content_type=kind, headers={"X-Avibe-Speech-Config": "v1:" + "a" * 64})

    app = web.Application()
    app.router.add_post("/v1/audio/speech", speech)
    runner, port = await site(app)
    monkeypatch.setattr("core.audio_asr.AudioAsrService._runtime_config", lambda _: SimpleNamespace(
        base_url=f"http://127.0.0.1:{port}", instance_id="synthetic", device_secret="synthetic"))
    monkeypatch.setattr("vibe.ui_read_aloud_routes._AGAIN_AFTER_SECONDS", 0)
    monkeypatch.setattr(read_aloud, "_said", lambda _instance: True)
    monkeypatch.setattr("vibe.ui_server._voice_consent_for", lambda _user: "granted")
    yield here
    await runner.cleanup()


async def _aloud(who, room, message_id, piece=0, **more):
    # On a thread: the page's client waits, and the cloud of this test lives on this loop.
    return await asyncio.to_thread(who, "POST", f"/api/sessions/{room}/messages/{message_id}/aloud", payload={"piece": piece, **more})


MP3 = b"ID3" + bytes(1000)
STREAMED = [speech_stream.sound(0, MP3[:600]), speech_stream.sound(1, MP3[600:])]
DONE = speech_stream.event("done", total_bytes=len(MP3))


async def test_the_partner_reads_its_message_in_its_own_voice_piece_by_piece(talk, here, published, cloud):  # noqa: F811
    from core.bots import BotService

    engine, owner, wakes = talk
    said = await _spoken(engine, owner, wakes, here, words=f"{WORDS}\n\n问 @<bot:main> 就好。")
    with BotService() as bots:
        bots.update_bot("main", voice="xunanchuan_v3.1")
    first = await _aloud(owner, here, said["id"])
    assert (first.status_code, first.headers["content-type"], first.content) == (200, "audio/wav", audio())
    count = int(first.headers["X-Aloud-Pieces"])
    for piece in range(1, count):
        assert (await _aloud(owner, here, said["id"], piece)).status_code == 200
    assert (await _aloud(owner, here, said["id"], count)).status_code == 404
    assert len(cloud.asked) == count > 2
    assert {(body["voice"], use) for body, use in cloud.asked} == {("xunanchuan_v3.1", "read-aloud")}
    spoken = "".join(body["text"] for body, _ in cloud.asked)
    assert "明天上海有小雨" in spoken and "后面还有一段" in spoken and "bot:" not in spoken and "@" not in spoken
    assert spoken.replace(" ", "").endswith("就好。") and "问就好" not in spoken.replace(" ", "")


@pytest.mark.parametrize("body, kind, answered", [
    (b"ID3" + bytes(400), "audio/mpeg", (200, "audio/mpeg")),
    (b"\xff\xf3\xc4\x00" + bytes(400), "audio/mpeg", (200, "audio/mpeg")),
    (audio(), "audio/wav", (200, "audio/wav")),  # An older cloud, or a model without MP3.
    (b"<html>", "audio/mpeg", (502, "application/json")),
    (b"ID3", "text/html", (502, "application/json")),
])
async def test_a_piece_comes_as_mp3_where_the_cloud_can_give_it(talk, here, published, cloud, body, kind, answered):  # noqa: F811
    engine, owner, wakes = talk
    said = await _spoken(engine, owner, wakes, here)
    cloud.spoken = (body, kind)
    piece = await _aloud(owner, here, said["id"])
    assert (piece.status_code, piece.headers["content-type"].split(";")[0]) == answered
    if answered[0] == 200:
        assert piece.content == body
    assert cloud.accepts == {"audio/mpeg"}
    assert cloud.validators == [None]
    assert not (paths.get_state_dir() / "device-prompt-cache").exists()


async def test_a_mark_without_a_name_is_not_said_and_the_voice_box_asks_as_before(talk, cloud):  # noqa: F811
    from core.handlers.device_voice import cloud_audio

    engine, _, _ = talk
    with engine.connect() as conn:
        words = read_aloud.words_of(conn, "问@<mail:alice@example.com>就好，见 #<sesmissing99> 和 @<agent:nobodysuch>。")
    spoken = "".join(read_aloud.pieces(words))
    assert spoken.startswith("问就好，见") and not any(sign in spoken for sign in ("@", "#", "alice", "missing", "<"))
    await cloud_audio(SimpleNamespace(), "speech", "好。")
    assert cloud.asked == [({"text": "好。"}, None)] and "audio/mpeg" not in cloud.accepts
    # The voice box knows WAV alone: an MP3 it did not ask for is no answer.
    cloud.spoken = (b"ID3" + bytes(400), "audio/mpeg")
    with pytest.raises(ValueError, match="invalid_audio"):
        await cloud_audio(SimpleNamespace(), "speech", "好。")


async def test_only_who_may_write_here_may_have_a_partners_words_read(talk, here, published, cloud, management_http):  # noqa: F811
    engine, owner, wakes = talk
    said = await _spoken(engine, owner, wakes, here)
    mine = next(row for row in owner("GET", f"/api/sessions/{here}/messages").get_json()["messages"] if row["author"] == "user")
    assert (await _aloud(management_http("viewer"), here, said["id"])).status_code in (403, 404)
    # His own words, a message of another chat, one that does not exist, and words of the page's own.
    other = create(owner, "main")
    for room, message in ((here, mine["id"]), (other, said["id"]), (here, "nothing")):
        assert (await _aloud(owner, room, message)).status_code == 404
    route = f"/api/sessions/{here}/messages/{said['id']}/aloud"
    for payload in ({}, {"piece": -1}, {"piece": "0"}, {"piece": True}, {"text": "Other words"}):
        assert owner("POST", route, payload=payload).status_code == 400
    assert cloud.asked == []
    # Words of the page's own beside a number are not looked at.
    assert (await asyncio.to_thread(owner, "POST", route, payload={"piece": 0, "text": "Other words"})).status_code == 200
    assert [body["text"] for body, _ in cloud.asked] == read_aloud.pieces(said["text"])[:1]
    with engine.begin() as conn:
        conn.execute(messages.update().where(messages.c.id == said["id"]).values(content_json=json.dumps({"kind": "result", "withdrawn": True, "text": ""})))
    assert (await _aloud(owner, here, said["id"])).status_code == 404 and len(cloud.asked) == 1


async def test_nothing_is_read_where_it_is_not_offered_or_not_allowed(talk, here, published, cloud, monkeypatch):  # noqa: F811
    engine, owner, wakes = talk
    said = await _spoken(engine, owner, wakes, here)
    for answer in (None, "declined"):
        monkeypatch.setattr("vibe.ui_server._voice_consent_for", lambda _user, answer=answer: answer)
        refused = await _aloud(owner, here, said["id"])
        assert (refused.status_code, refused.get_json()["code"]) == (403, "voice_consent_required")
    monkeypatch.setattr(read_aloud, "_said", lambda _instance: False)
    refused = await _aloud(owner, here, said["id"])
    assert (refused.status_code, refused.get_json()["code"]) == (503, "voice_unavailable")
    assert cloud.asked == []


async def test_turning_off_the_transcription_of_voice_messages_leaves_it_alone(talk, here, published, cloud):  # noqa: F811
    from core.services import settings

    engine, owner, wakes = talk
    said = await _spoken(engine, owner, wakes, here)
    config = settings.load_config()
    config.audio_asr.enabled = False
    config.save()
    status = owner("GET", "/api/asr/status").get_json()
    assert (status["available"], status["read_aloud"]) == (False, True)
    assert (await _aloud(owner, here, said["id"])).status_code == 200


async def test_the_one_answer_to_voice_is_about_both_ways(talk, here, published, cloud, monkeypatch):  # noqa: F811
    from core.voice_consent import get_voice_consent

    engine, owner, wakes = talk
    said = await _spoken(engine, owner, wakes, here)
    monkeypatch.setattr("vibe.ui_server._voice_consent_for", get_voice_consent)
    assert (await _aloud(owner, here, said["id"])).status_code == 403  # Not asked yet.
    # Given at the microphone, by an installed App or long ago: nobody is asked twice.
    for answer, status in (("granted", 200), ("declined", 403)):
        assert owner("PUT", "/api/asr/consent", payload={"choice": answer}).status_code == 200
        assert (await _aloud(owner, here, said["id"])).status_code == status
    assert len(cloud.asked) == 1


@pytest.mark.parametrize("answer, asked", [(200, 1), (502, 1)])
async def test_a_page_that_hung_up_pays_for_nothing_more(talk, here, published, cloud, monkeypatch, answer, asked):  # noqa: F811
    from vibe import ui_read_aloud_routes, ui_server

    engine, owner, wakes = talk
    said = await _spoken(engine, owner, wakes, here)
    gone, inside = asyncio.Event(), ui_server.app.middleware_stack

    async def from_outside(scope, receive, send):
        # Around every middleware of the page's server, for one of them hides this from ``Request.is_disconnected``.
        bodies = iter([receive])

        async def hearing():
            for body in bodies:
                return await body()
            while not gone.is_set():
                await asyncio.sleep(.01)
            return {"type": "http.disconnect"}

        await inside(scope, hearing, send)

    monkeypatch.setattr(ui_server.app, "middleware_stack", from_outside)
    monkeypatch.setattr(ui_read_aloud_routes, "_AGAIN_AFTER_SECONDS", 5)
    cloud.answers[:] = [answer]
    # A piece still being made, and the second before the other try: stopped there and then.
    cloud.slow = 5 if answer == 200 else 0
    began = time.monotonic()
    reading = asyncio.create_task(_aloud(owner, here, said["id"]))
    while not cloud.asked:
        await asyncio.sleep(.01)
    await asyncio.sleep(.05)
    gone.set()
    assert (await reading).status_code == 499 and time.monotonic() - began < 3
    # And when he was gone before anything was asked for.
    assert (await _aloud(owner, here, said["id"])).status_code == 499
    assert len(cloud.asked) == asked


@pytest.mark.parametrize("language, words", [("zh", "这个月念完了。"), ("en", "Reading aloud is used up for this month.")])
async def test_a_refusal_speaks_his_language(talk, here, published, cloud, monkeypatch, language, words):  # noqa: F811
    engine, owner, wakes = talk
    said = await _spoken(engine, owner, wakes, here)
    cloud.answers[:] = [429]
    monkeypatch.setattr("vibe.ui_server._request_ui_language", lambda: language)
    assert (await _aloud(owner, here, said["id"])).get_json()["message"] == words


@pytest.mark.parametrize("answers, status, code, asked", [
    ([502, 200], 200, None, 2),  # Too many at once: a moment later it goes.
    ([502], 502, "voice_failed", 2),
    ([429], 429, "voice_used_up", 1),
    ([503], 502, "voice_failed", 1),
])
async def test_a_refusal_is_tried_again_once_and_a_used_up_month_never(talk, here, published, cloud, answers, status, code, asked):  # noqa: F811
    engine, owner, wakes = talk
    said = await _spoken(engine, owner, wakes, here)
    cloud.answers[:] = answers
    answer = await _aloud(owner, here, said["id"])
    assert (answer.status_code, len(cloud.asked)) == (status, asked)
    if code:
        assert answer.get_json()["code"] == code
    if status == 429:
        assert answer.get_json()["again_on"].endswith("-01")


@pytest.mark.parametrize("now, first", [("2026-12-30T23:59", "2027-01-01"), ("2027-01-01T00:00", "2027-02-01"), ("2027-11-05T10:00", "2027-12-01")])
def test_the_month_begins_anew_on_its_first_in_utc(now, first):
    from datetime import datetime

    from vibe.ui_read_aloud_routes import _next_month

    assert _next_month(datetime.fromisoformat(now)) == first


def test_a_page_that_plays_while_it_is_made_gets_whole_sentences():
    long = "今天下午的会改到四点，地点还是三楼的小会议室，请你把合同带上。" * 4
    whole, soon = read_aloud.pieces(long, streamed=True), read_aloud.pieces(long)
    assert "".join(whole) == "".join(soon) == long
    assert len(whole) < len(soon) and all(piece.endswith("。") for piece in whole)
    assert max(map(read_aloud._width, whole)) <= 50 and not soon[0].endswith("。")


async def test_a_piece_goes_on_to_the_page_as_it_comes(talk, here, published, cloud):  # noqa: F811
    engine, owner, wakes = talk
    said = await _spoken(engine, owner, wakes, here, words=WORDS)
    cloud.sounds[:] = [*STREAMED, DONE]
    piece = await _aloud(owner, here, said["id"], stream=True)
    assert piece.status_code == 200 and piece.headers["content-type"].startswith("text/event-stream; profile=avibe-speech-v1")
    assert piece.headers["cache-control"] == "no-store" and "content-length" not in piece.headers
    assert int(piece.headers["X-Aloud-Pieces"]) == len(read_aloud.pieces(said["text"], streamed=True))
    assert piece.content == b"".join([*STREAMED, DONE])
    assert [body["text"] for body, _ in cloud.asked] == read_aloud.pieces(said["text"], streamed=True)[:1]
    # A page that does not say so gets it in one piece, cut as ever.
    cloud.spoken = (MP3, "audio/mpeg")
    for more in ({}, {"stream": "yes"}, {"stream": 1}):
        plain = await _aloud(owner, here, said["id"], **more)
        assert (plain.headers["content-type"].split(";")[0], plain.content) == ("audio/mpeg", MP3)
        assert cloud.asked[-1][0]["text"] == read_aloud.pieces(said["text"])[0]


@pytest.mark.parametrize("body, kind", [(MP3, "audio/mpeg"), (audio(), "audio/wav")])
async def test_where_the_cloud_does_not_stream_the_answers_type_says_so(talk, here, published, cloud, body, kind):  # noqa: F811
    engine, owner, wakes = talk
    said = await _spoken(engine, owner, wakes, here)
    cloud.spoken = (body, kind)
    piece = await _aloud(owner, here, said["id"], stream=True)
    assert (piece.status_code, piece.headers["content-type"], piece.content) == (200, kind, body)


@pytest.mark.parametrize("sounds", [
    STREAMED,  # It just ends.
    [*STREAMED, speech_stream.event("abort", code="revoked")],
    [*STREAMED, speech_stream.event("done", total_bytes=1002)],
    [*STREAMED, speech_stream.sound(1, MP3)],  # Twice the same number,
    [*STREAMED, speech_stream.sound(3, MP3)],  # or one that is missing.
    [*STREAMED, speech_stream.sound(2, bytes(9_601))],
    [*STREAMED, b"event: audio\ndata: {\"seq\":2,\"mp3_b64\":\"%\"}\n\n"],
    [*STREAMED, b"event: audio\ndata: [2]\n\n"],
    [*STREAMED, b"event: audio\ndata: " + b"x" * 200_000],
])
async def test_a_stream_that_breaks_never_ends_well_and_is_not_asked_for_again(talk, here, published, cloud, sounds):  # noqa: F811
    engine, owner, wakes = talk
    said = await _spoken(engine, owner, wakes, here)
    cloud.sounds[:] = sounds
    piece = await _aloud(owner, here, said["id"], stream=True)
    assert piece.content == b"".join([*STREAMED, speech_stream.event("abort", code="upstream_error")])
    assert len(cloud.asked) == 1


@pytest.mark.parametrize("sounds, asked", [
    ([speech_stream.sound(0, b"<html>")], 1),
    ([speech_stream.event("done", total_bytes=0)], 1),
    ([speech_stream.event("abort", code="upstream_error")], 1),
    ([b"event: audio\ndata: " + b"x" * 200_000], 1),
    ([b"event: audio\ndata: " + b"x" * 1_200_000], 1),  # Longer than aiohttp reads a line.
    ([STREAMED[0].partition(b"\n")[2]], 1),  # A sound that does not say it is one.
])
async def test_what_breaks_before_the_first_sound_is_a_plain_refusal(talk, here, published, cloud, sounds, asked):  # noqa: F811
    engine, owner, wakes = talk
    said = await _spoken(engine, owner, wakes, here)
    cloud.sounds[:] = sounds
    piece = await _aloud(owner, here, said["id"], stream=True)
    assert (piece.status_code, piece.get_json()["code"], len(cloud.asked)) == (502, "voice_failed", asked)
    # Too many at once is tried again, a used-up month never, streamed or not.
    cloud.sounds[:] = [*STREAMED, DONE]
    for answers, status, times in (([502, 200], 200, 2), ([429], 429, 1)):
        cloud.asked.clear()
        cloud.answers[:] = answers
        assert (await _aloud(owner, here, said["id"], stream=True)).status_code == status
        assert len(cloud.asked) == times


async def test_on_a_real_server_it_goes_out_as_it_comes_and_a_page_that_hangs_up_ends_it(talk, here, published, cloud, monkeypatch):  # noqa: F811
    import aiohttp
    import uvicorn

    from vibe import ui_server

    engine, owner, wakes = talk
    said = await _spoken(engine, owner, wakes, here)
    seen, inside = {}, ui_server.app.middleware_stack

    async def look(scope, receive, send):
        seen.update(scope)
        await inside(scope, receive, send)

    monkeypatch.setattr(ui_server.app, "middleware_stack", look)
    assert (await _aloud(owner, here, said["id"], stream=True)).status_code == 200
    monkeypatch.setattr(ui_server.app, "middleware_stack", inside)
    # Around every middleware, and as the same page: only the wire is another.
    server = uvicorn.Server(uvicorn.Config(ui_server.app, port=0, lifespan="off", log_config=None, timeout_graceful_shutdown=1))
    serving = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    headers = {key.decode(): value.decode() for key, value in seen["headers"] if key != b"content-length"}
    headers["x-vibe-test-remote-addr"] = "127.0.0.1"
    later = asyncio.Event()
    cloud.sounds[:] = [STREAMED[0], later, STREAMED[1], DONE]
    ask = {"url": f"http://127.0.0.1:{port}{seen['path']}", "json": {"piece": 0, "stream": True}, "headers": headers}
    try:
        async with asyncio.timeout(10), aiohttp.ClientSession() as page:
            async with page.post(**ask) as answer:
                assert answer.status == 200
                assert await answer.content.readexactly(len(STREAMED[0])) == STREAMED[0]
                assert not later.is_set()
                later.set()
                assert await answer.read() == STREAMED[1] + DONE
            later.clear()
            answer = await page.post(**ask)
            await answer.content.readexactly(len(STREAMED[0]))
            assert cloud.left == 0
            answer.close()
            while not cloud.left:
                await asyncio.sleep(.01)
    finally:
        later.set()
        server.should_exit = True
        await serving
    assert cloud.left == 1


async def test_a_page_that_hangs_up_while_a_sound_is_on_its_way_to_it_ends_the_call_too(talk, here, published, cloud, monkeypatch):  # noqa: F811
    from vibe import ui_server

    engine, owner, wakes = talk
    said = await _spoken(engine, owner, wakes, here)
    inside, stuck, never = ui_server.app.middleware_stack, asyncio.Event(), asyncio.Event()

    async def slow_wire(scope, receive, send):
        bodies = iter([receive])

        async def hearing():
            for body in bodies:
                return await body()
            await stuck.wait()
            return {"type": "http.disconnect"}

        async def sending(message):
            if message["type"] == "http.response.body":
                # It does not leave before the call has ended, or this test has given up.
                stuck.set()
                while not cloud.left and not never.is_set():
                    await asyncio.sleep(.01)
            await send(message)

        await inside(scope, hearing, sending)

    monkeypatch.setattr(ui_server.app, "middleware_stack", slow_wire)
    # Enough that the next one already waits behind the one that cannot leave.
    cloud.sounds[:] = [*STREAMED, never]
    reading = asyncio.create_task(_aloud(owner, here, said["id"], stream=True))
    try:
        async with asyncio.timeout(5):
            while not cloud.left:
                await asyncio.sleep(.01)
    finally:
        never.set()
        await asyncio.gather(reading, return_exceptions=True)
    assert cloud.left == 1


@pytest.fixture
async def lines():
    """avibe.bot as a wire: every line that is opened to it, and what came over which."""
    seen = SimpleNamespace(opened=0, asked=[], url="", stop=None)

    async def answer(request):
        seen.asked.append((request.method, request.path, id(request.transport), dict(request.headers)))
        return web.Response(text="ok")

    class Counted(web.Server):
        def connection_made(self, handler, transport):
            seen.opened += 1
            super().connection_made(handler, transport)

    server = await asyncio.get_running_loop().create_server(Counted(answer), "127.0.0.1", 0)
    seen.url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
    yield seen
    server.close()


async def _call(line, url):
    import aiohttp

    async with line.use() as connector, aiohttp.ClientSession(connector=connector, connector_owner=False) as client:
        async with client.post(url) as answer:
            await answer.read()


async def test_the_line_opened_beforehand_is_the_one_the_press_takes(lines, monkeypatch):
    from core import cloud_line

    line, now = cloud_line.CloudLine(), time.time()
    monkeypatch.setattr(cloud_line.time, "time", lambda: now)
    await _call(line, lines.url)
    await line.close()
    assert lines.opened == 1
    await line.open(lines.url + "/")
    await _call(line, lines.url)
    assert lines.opened == 2 and lines.asked[1][2] == lines.asked[2][2]
    assert lines.asked[1][:2] == ("GET", "/robots.txt") and not any("vibe" in name.lower() for name in lines.asked[1][3])
    # Unused for too long, or while the computer slept, or its clock was set back: a new one, never one that may be dead.
    for later in (61, -5):
        now += later
        await _call(line, lines.url)
    assert lines.opened == 4
    # What another call is using is not taken from it.
    async with line.use():
        now += 61
        await _call(line, lines.url)
    assert lines.opened == 4
    await line.close()


async def test_no_line_beforehand_is_no_failure():
    from core.cloud_line import CloudLine

    await CloudLine().open("http://127.0.0.1:1")


async def test_soon_opens_the_line_and_sends_nothing_over_it(talk, here, published, cloud, monkeypatch):  # noqa: F811
    from vibe import ui_server

    engine, owner, wakes = talk
    said = await _spoken(engine, owner, wakes, here)
    opened = []

    async def note(url):
        opened.append(url)

    monkeypatch.setattr(ui_server.app.cloud_line, "open", note)
    route = f"/api/sessions/{here}/messages/{said['id']}/aloud"
    assert (await asyncio.to_thread(owner, "POST", route, payload={"soon": True})).status_code == 204
    assert len(opened) == 1 and cloud.asked == []
    # Who may not have it read, or has not allowed voice, opens nothing either.
    monkeypatch.setattr("vibe.ui_server._voice_consent_for", lambda _user: None)
    assert (await asyncio.to_thread(owner, "POST", route, payload={"soon": True})).status_code == 403
    assert len(opened) == 1


async def test_a_way_out_that_is_dead_is_said_soon_and_the_next_press_goes_another(talk, here, published, cloud, monkeypatch):  # noqa: F811
    from vibe import ui_read_aloud_routes as routes

    engine, owner, wakes = talk
    said = await _spoken(engine, owner, wakes, here, words=WORDS)
    monkeypatch.setattr(routes, "_FIRST_SOUND_SECONDS", .3)
    cloud.slow = 3
    began = time.monotonic()
    refused = await _aloud(owner, here, said["id"], stream=True)
    assert (refused.status_code, refused.get_json()["code"]) == (502, "voice_failed")
    assert time.monotonic() - began < 2 and len(cloud.asked) == 1
    # The way is back. A later piece is waited for: what has sounded goes on.
    cloud.slow = 0
    assert (await _aloud(owner, here, said["id"], stream=True)).status_code == 200
    cloud.slow = .6
    assert (await _aloud(owner, here, said["id"], 1, stream=True)).status_code == 200


async def test_after_a_call_without_an_answer_no_open_line_is_trusted(lines):
    from core.cloud_line import CloudLine

    line = CloudLine()
    await line.open(lines.url)
    await _call(line, lines.url)
    assert lines.opened == 1
    line.distrust()
    await _call(line, lines.url)
    assert lines.opened == 2
    await line.close()
