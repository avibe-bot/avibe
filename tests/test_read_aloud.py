"""A partner's message read aloud: what is said, in which pieces and whose voice, and who may ask for it."""
import asyncio
from types import SimpleNamespace

from aiohttp import web
import pytest

from core import read_aloud
from core.handlers.device_voice import speech_prose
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


@pytest.mark.parametrize("text", ["", "| a |\n|---|\n| 1 |", "```\ncode\n```", "……\n\n——\n\n✅"])
def test_where_nothing_can_be_said_there_is_no_piece(text):
    assert read_aloud.pieces(text) == []


def _config(instance_id, voice=True):
    return SimpleNamespace(audio_asr=SimpleNamespace(enabled=voice), remote_access=SimpleNamespace(vibe_cloud=SimpleNamespace(instance_id=instance_id)))


def test_what_avibe_bot_last_said_is_kept_for_this_instance_alone(tmp_path, monkeypatch):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    assert not read_aloud.offers(_config("one"))
    read_aloud.heard("one", True)
    assert read_aloud.offers(_config("one")) and not read_aloud.offers(_config("two")) and not read_aloud.offers(_config(None))
    # The answer to a later report leaves the word out.
    read_aloud.heard("one", False)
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
    """avibe.bot, as far as speech goes. ``answers`` are the statuses it gives, the last one again and again."""
    asked, answers = [], [200]

    async def speech(request):
        asked.append((await request.json(), request.headers.get("X-Avibe-Speech-Use")))
        status = answers.pop(0) if len(answers) > 1 else answers[0]
        return web.Response(body=audio(), content_type="audio/wav") if status == 200 else web.Response(status=status)

    app = web.Application()
    app.router.add_post("/v1/audio/speech", speech)
    runner, port = await site(app)
    monkeypatch.setattr("core.audio_asr.AudioAsrService._runtime_config", lambda _: SimpleNamespace(
        base_url=f"http://127.0.0.1:{port}", instance_id="synthetic", device_secret="synthetic"))
    monkeypatch.setattr("vibe.ui_read_aloud_routes._AGAIN_AFTER_SECONDS", 0)
    monkeypatch.setattr(read_aloud, "_said", lambda _instance: True)
    monkeypatch.setattr("vibe.ui_server._voice_consent_for", lambda _user, about="voice": "granted" if about == "read_aloud" else None)
    yield SimpleNamespace(asked=asked, answers=answers)
    await runner.cleanup()


async def _aloud(who, room, message_id, piece=0):
    # On a thread: the page's client waits, and the cloud of this test lives on this loop.
    return await asyncio.to_thread(who, "POST", f"/api/sessions/{room}/messages/{message_id}/aloud", payload={"piece": piece})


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


async def test_nothing_is_read_where_it_is_not_offered_or_not_allowed(talk, here, published, cloud, monkeypatch):  # noqa: F811
    engine, owner, wakes = talk
    said = await _spoken(engine, owner, wakes, here)
    for answer in (None, "declined"):
        monkeypatch.setattr("vibe.ui_server._voice_consent_for", lambda _user, about="voice", answer=answer: answer if about == "read_aloud" else "granted")
        refused = await _aloud(owner, here, said["id"])
        assert (refused.status_code, refused.get_json()["code"]) == (403, "read_aloud_consent_required")
    monkeypatch.setattr(read_aloud, "_said", lambda _instance: False)
    refused = await _aloud(owner, here, said["id"])
    assert (refused.status_code, refused.get_json()["code"]) == (503, "voice_unavailable")
    assert cloud.asked == []


async def test_voice_switched_off_by_the_owner_ends_the_reading_too(talk, here, published, cloud):  # noqa: F811
    from core.services import settings

    engine, owner, wakes = talk
    said = await _spoken(engine, owner, wakes, here)

    def switch(on):
        config = settings.load_config()
        config.audio_asr.enabled = on
        config.save()
        return "read_aloud" in owner("GET", "/api/asr/status").get_json()

    assert switch(True) and (await _aloud(owner, here, said["id"])).status_code == 200
    # Also in the middle of a message: every piece asks again.
    assert not switch(False)
    refused = await _aloud(owner, here, said["id"], 1)
    assert (refused.status_code, refused.get_json()["code"]) == (503, "voice_unavailable")
    assert len(cloud.asked) == 1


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


async def test_one_question_asks_about_both_and_an_old_answer_says_nothing_of_the_reading(talk, monkeypatch):  # noqa: F811
    _, owner, _ = talk

    def answer(**more):
        assert owner("PUT", "/api/asr/consent", payload=more).status_code == 200

    def stands():
        status = owner("GET", "/api/asr/status").get_json()
        return status["consent"], status.get("read_aloud")

    answer(choice="granted")  # As a page or an App from before the reading sends it.
    assert stands() == ("granted", None)  # avibe.bot has not said that this Avibe offers it.
    monkeypatch.setattr(read_aloud, "_said", lambda _instance: True)
    assert stands() == ("granted", {"consent": None})
    answer(choice="declined", about="read_aloud")
    assert stands() == ("granted", {"consent": "declined"})
    answer(choice="granted", about="both")
    assert stands() == ("granted", {"consent": "granted"})
    answer(choice="declined", about="both")
    assert stands() == ("declined", {"consent": "declined"})
    assert owner("PUT", "/api/asr/consent", payload={"choice": "granted", "about": "everything"}).status_code == 400
