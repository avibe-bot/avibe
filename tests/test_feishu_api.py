"""Feishu message calls over plain HTTPS, held to what ``lark-oapi`` sent and read.

``FeishuApi`` replaced the SDK's request classes for five IM v1 endpoints. The
contract is that Feishu cannot tell the difference and neither can the adapter:
for the same call, the same method, path, query, JSON body and authorisation,
and the same reading of the same reply. What lark-oapi 1.7.5 sent and read
against the loopback stub below was recorded in
``tests/fixtures/feishu_lark_oapi_1_7_5.json`` before the adapter dropped it.

The adapter-level tests cover what moved with the calls: the tenant token the
adapter now supplies itself, and how long an event id is remembered.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Awaitable, Callable, Optional
from unittest.mock import AsyncMock, Mock, patch
from urllib.parse import parse_qsl, urlsplit

import pytest

from config.v2_config import LarkConfig
from modules.im import MessageContext
from modules.im.feishu import FeishuBot
from modules.im.feishu_api import FeishuApi, FeishuApiResponse

RECORDED = json.loads(
    (Path(__file__).parent / "fixtures" / "feishu_lark_oapi_1_7_5.json").read_text(encoding="utf-8")
)["message_calls"]
TOKEN_PATH = "/open-apis/auth/v3/tenant_access_token/internal"
CARD = json.dumps({"schema": "2.0", "body": {"elements": [{"tag": "markdown", "content": '你好 "quoted" \\ é'}]}})


class _StubFeishu:
    """A loopback HTTP server that records each call and answers from a script."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.token_requests: list[dict[str, Any]] = []
        self.token_reply: Any = {"code": 0, "msg": "ok", "tenant_access_token": "t-stub", "expire": 7200}
        self.token_replies: list[Any] = []  # answered in order, before ``token_reply``
        self.token_content_type = "application/json"
        self.token_status = 200
        self.token_headers: dict[str, str] = {}
        self.token_delay = 0.0
        self.reply_status = 200
        self.reply_body: bytes = b"{}"
        self.reply_headers: dict[str, str] = {}
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args: Any) -> None:
                pass

            def _serve(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                url = urlsplit(self.path)
                headers = {"Content-Type": "application/json"}
                if url.path == TOKEN_PATH:
                    stub.token_requests.append(json.loads(raw))
                    if stub.token_delay:
                        threading.Event().wait(stub.token_delay)
                    reply = stub.token_replies.pop(0) if stub.token_replies else stub.token_reply
                    status, body = stub.token_status, reply if isinstance(reply, bytes) else json.dumps(reply).encode()
                    headers["Content-Type"] = stub.token_content_type
                    headers.update(stub.token_headers)
                else:
                    stub.calls.append(
                        {
                            "method": self.command,
                            "path": url.path,
                            "query": sorted(parse_qsl(url.query)),
                            "body": json.loads(raw) if raw else None,
                            "authorization": self.headers.get("Authorization"),
                            "json_content_type": (self.headers.get("Content-Type") or "").startswith(
                                "application/json"
                            ),
                        }
                    )
                    status, body = stub.reply_status, stub.reply_body
                    headers.update(stub.reply_headers)
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_POST = do_PATCH = do_DELETE = do_GET = _serve

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        self._thread = threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        self._thread.start()

    def answer(self, status: int, body: Any, headers: Optional[dict[str, str]] = None) -> None:
        self.reply_status = status
        self.reply_body = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.reply_headers = headers or {}

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


@pytest.fixture
def feishu(monkeypatch: pytest.MonkeyPatch):
    # HTTP clients read proxy settings from the environment; loopback must not go through one.
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.setenv(name, "127.0.0.1,localhost")
    stub = _StubFeishu()
    yield stub
    stub.close()


# --- the calls, and what the SDK sent and read for each ------------------------


def _own_calls(api: FeishuApi) -> dict[str, Callable[[], Awaitable[FeishuApiResponse]]]:
    return {
        "create in a chat": lambda: api.create_message("chat_id", "oc_chat", "interactive", CARD),
        "create for a user": lambda: api.create_message("open_id", "ou_user", "interactive", CARD),
        "create a file message": lambda: api.create_message("chat_id", "oc_chat", "file", '{"file_key": "file_v3_1"}'),
        "create without a chat id": lambda: api.create_message("chat_id", None, "interactive", CARD),  # type: ignore[arg-type]
        "reply in a thread": lambda: api.reply_message("om_parent", "interactive", CARD, reply_in_thread=True),
        "reply with an image": lambda: api.reply_message(
            "om_parent", "image", '{"image_key": "img_v3_1"}', reply_in_thread=True
        ),
        "patch a card": lambda: api.patch_message("om_card", CARD),
        "delete a message": lambda: api.delete_message("om_gone"),
        "add a reaction": lambda: api.add_reaction("om_seen", "OnIt"),
        "an id that is not a plain segment": lambda: api.patch_message("om/1?x=1#y z", CARD),
    }


CALL_NAMES = [
    "create in a chat",
    "create for a user",
    "create a file message",
    "create without a chat id",
    "reply in a thread",
    "reply with an image",
    "patch a card",
    "delete a message",
    "add a reaction",
    "an id that is not a plain segment",
]

# name -> (HTTP status, body, extra headers)
REPLIES: dict[str, tuple[int, Any, dict[str, str]]] = {
    "success": (200, {"code": 0, "msg": "success", "data": {"message_id": "om_new", "chat_id": "oc_chat"}}, {}),
    "refused by Feishu": (400, {"code": 230002, "msg": "Bot/User can NOT be out of the chat.", "data": {}}, {}),
    "rate limited": (429, {"code": 99991400, "msg": "request trigger frequency limit"}, {}),
    "refused without data": (200, {"code": 230001, "msg": "Your request contains an invalid request parameter."}, {}),
    "success with an empty data object": (200, {"code": 0, "msg": "success", "data": {}}, {}),
    "success without data": (200, {"code": 0, "msg": "success"}, {}),
    "success with null data": (200, {"code": 0, "msg": "success", "data": None}, {}),
    "success with data that is a list": (200, {"code": 0, "msg": "success", "data": ["om_new"]}, {}),
    "a null envelope": (200, b"null", {}),
    "an envelope that is a list": (200, b"[]", {}),
    "an envelope that is a string": (200, b'"ok"', {}),
    "a redirect": (307, {"code": 123, "msg": "moved"}, {"Location": "/open-apis/elsewhere"}),
}


async def _as_the_adapter_reads(call: Callable[[], Awaitable[Any]], sends_a_message: bool, read_message_id) -> tuple:
    """What a call site ends up with: the envelope, the new message id after a send, or a failure.

    The message id is read the way the call sites read it, only after a
    success, so a reply that made them fail before makes them fail now.
    """
    try:
        reply = await call()
        envelope = (reply.success(), reply.code, reply.msg)
        if sends_a_message and reply.success():
            return ("reply", envelope, read_message_id(reply))
        return ("reply", envelope)
    except Exception as exc:
        return ("raised", json.JSONDecodeError) if isinstance(exc, json.JSONDecodeError) else ("raised",)


async def _token() -> str:
    return "t-stub"


async def _ours(feishu: _StubFeishu, call_name: str) -> list:
    """What our call ends up with, written down as the recording writes it."""
    reading = await _as_the_adapter_reads(
        _own_calls(FeishuApi(feishu.url, _token))[call_name],
        call_name.startswith(("create", "reply")),
        lambda reply: reply.data.get("message_id"),
    )
    return json.loads(json.dumps(["JSONDecodeError" if part is json.JSONDecodeError else part for part in reading]))


def test_every_recorded_call_and_reply_is_checked():
    assert sorted(RECORDED["requests"]) == sorted(CALL_NAMES)
    assert all(sorted(RECORDED["readings"][name]) == sorted(REPLIES) for name in CALL_NAMES)


@pytest.mark.parametrize("reply_name", list(REPLIES))
@pytest.mark.parametrize("call_name", CALL_NAMES)
async def test_request_and_reading_match_the_sdk(feishu: _StubFeishu, call_name: str, reply_name: str):
    feishu.answer(*REPLIES[reply_name])

    ours = await _ours(feishu, call_name)

    # One request, the SDK's: it did not follow the redirect either.
    (request,) = feishu.calls
    assert json.loads(json.dumps(request)) == RECORDED["requests"][call_name]
    assert ours == RECORDED["readings"][call_name][reply_name]


@pytest.mark.parametrize(
    "call_name, data",
    [
        ("create in a chat", {"message_id": "om_new", "body": "text"}),
        ("reply in a thread", {"message_id": "om_new", "mentions": {}}),
        ("add a reaction", {"reaction_type": "OK"}),
    ],
)
async def test_a_malformed_field_the_adapter_does_not_read_no_longer_fails_the_call(
    feishu: _StubFeishu, call_name: str, data: dict[str, Any]
):
    """Known by design: the SDK parsed the whole reply into models and raised on these; we read ``message_id``."""
    feishu.answer(200, {"code": 0, "msg": "success", "data": data})

    ours = await _ours(feishu, call_name)

    assert ours[:2] == ["reply", [True, 0, "success"]]


@pytest.mark.parametrize(
    "status, body",
    [(502, b"<html>Bad Gateway</html>"), (200, b""), (500, b"upstream connect error")],
    ids=["gateway page", "empty body", "plain text"],
)
async def test_a_reply_that_is_not_json_fails_as_it_did_with_the_sdk(feishu: _StubFeishu, status: int, body: bytes):
    feishu.answer(status, body)

    assert await _ours(feishu, "create in a chat") == ["raised", "JSONDecodeError"]


async def test_a_call_without_a_token_is_never_sent(feishu: _StubFeishu):
    async def refused() -> str:
        raise RuntimeError("obtain self tenant access token failed, code: 10014, msg: app secret invalid")

    with pytest.raises(RuntimeError, match="obtain self tenant access token failed"):
        await FeishuApi(feishu.url, refused).create_message("chat_id", "oc_chat", "interactive", CARD)

    assert feishu.calls == []


# --- the adapter: token and send path ----------------------------------------


@pytest.fixture
def bot(feishu: _StubFeishu):
    with patch.object(LarkConfig, "api_base_url", property(lambda _self: feishu.url)):
        yield FeishuBot(LarkConfig(app_id="cli_adapter", app_secret="adapter-secret"))


CONTEXT = MessageContext(user_id="ou_user", channel_id="oc_chat", platform="lark")
SENT = {"code": 0, "msg": "success", "data": {"message_id": "om_sent"}}


async def test_two_sends_use_one_token_asked_for_with_the_app_s_credentials(feishu: _StubFeishu, bot: FeishuBot):
    feishu.answer(200, SENT)

    sent = [await bot.send_message(CONTEXT, "hello"), await bot.send_message(CONTEXT, "again")]

    assert sent == ["om_sent", "om_sent"]
    assert feishu.token_requests == [{"app_id": "cli_adapter", "app_secret": "adapter-secret"}]
    assert [call["authorization"] for call in feishu.calls] == ["Bearer t-stub", "Bearer t-stub"]
    assert feishu.calls[0]["query"] == [("receive_id_type", "chat_id")]
    assert feishu.calls[0]["body"]["receive_id"] == "oc_chat"


async def test_sends_that_start_together_share_one_token_request(feishu: _StubFeishu, bot: FeishuBot):
    feishu.answer(200, SENT)
    feishu.token_delay = 0.2

    sent = await asyncio.gather(*(bot.send_message(CONTEXT, f"message {index}") for index in range(3)))

    assert sent == ["om_sent"] * 3
    assert len(feishu.token_requests) == 1


@pytest.mark.parametrize("content_type", ["application/json", "text/plain"])
async def test_feishu_refusing_the_token_fails_the_send_with_its_reason(
    feishu: _StubFeishu, bot: FeishuBot, content_type: str, caplog: pytest.LogCaptureFixture
):
    # The reply quotes the secret back: the worst a refusal could do.
    feishu.token_reply = {"code": 10014, "msg": "app secret invalid: adapter-secret"}
    feishu.token_content_type = content_type

    with caplog.at_level(logging.ERROR, logger="modules.im.feishu"):
        with pytest.raises(RuntimeError) as failure:
            await bot.send_message(CONTEXT, "hello")
        quiet = await bot._get_tenant_token()

    # The SDK's wording for the same refusal, and nothing of the secret, in the error or in the log.
    assert str(failure.value) == "obtain self tenant access token failed, code: 10014, msg: app secret invalid: ***"
    assert quiet is None
    assert "adapter-secret" not in caplog.text
    assert "code: 10014" in caplog.text
    assert feishu.calls == []


async def test_a_null_token_reply_is_a_refusal_in_the_sdk_s_words(feishu: _StubFeishu, bot: FeishuBot):
    feishu.token_reply = b"null"

    with pytest.raises(RuntimeError) as failure:
        await bot.send_message(CONTEXT, "hello")

    assert str(failure.value) == "obtain self tenant access token failed, code: None, msg: None"


async def test_the_app_secret_does_not_follow_a_redirect(feishu: _StubFeishu, bot: FeishuBot):
    """Known by design: the SDK's token request followed redirects, taking the secret along."""
    feishu.token_status = 307
    feishu.token_headers = {"Location": "/open-apis/elsewhere"}
    feishu.token_reply = {"code": 0, "msg": "ok"}

    with pytest.raises(RuntimeError, match="obtain self tenant access token failed"):
        await bot.send_message(CONTEXT, "hello")

    assert len(feishu.token_requests) == 1
    assert feishu.calls == []


async def test_tokens_fetched_on_two_loops_never_mix_one_token_with_the_other_s_lifetime(
    feishu: _StubFeishu, bot: FeishuBot, clock: "_Clock"
):
    """The adapter is called on its own loop and on the controller's; both publish the token they fetched.

    The first fetch is held at the moment it works out when its token stops
    being used; the second fetches and publishes a short-lived token meanwhile.
    """
    feishu.token_replies = [
        {"code": 0, "msg": "ok", "tenant_access_token": "t-long", "expire": 7200},
        {"code": 0, "msg": "ok", "tenant_access_token": "t-short", "expire": 630},  # usable for 30 s
    ]
    held: dict[str, Any] = {"thread": None}
    first_is_publishing = threading.Event()
    second_has_published = threading.Event()

    def time_that_holds_the_first_fetch() -> float:
        if threading.current_thread() is held["thread"] and sys._getframe(1).f_code.co_name == "_fetch_tenant_token":
            held["thread"] = None
            first_is_publishing.set()
            second_has_published.wait(5)
        return clock.now

    def first_loop() -> str:
        held["thread"] = threading.current_thread()
        return asyncio.run(bot._tenant_token())

    with patch("modules.im.feishu.time.time", time_that_holds_the_first_fetch):
        first = asyncio.create_task(asyncio.to_thread(first_loop))
        assert await asyncio.to_thread(first_is_publishing.wait, 5)
        assert await asyncio.to_thread(asyncio.run, bot._tenant_token()) == "t-short"
        second_has_published.set()
        assert await first == "t-long"

    clock.now += 31  # the short token is past its use; the long one is not

    assert await bot._tenant_token() == "t-long"
    assert len(feishu.token_requests) == 2


async def test_a_direct_message_remembers_its_chat_as_a_dm(feishu: _StubFeishu, bot: FeishuBot):
    feishu.answer(200, {"code": 0, "msg": "success", "data": {"message_id": "om_dm", "chat_id": "oc_dm"}})
    assert await bot.send_dm("ou_user", "hello") == "om_dm"

    # A field the SDK's model never carried does not mark a chat as a DM.
    feishu.answer(200, {"code": 0, "msg": "success", "data": {"message_id": "om_dm2", "open_chat_id": "oc_other"}})
    assert await bot.send_dm("ou_user", "again") == "om_dm2"

    assert bot._dm_chat_ids == {"oc_dm"}
    assert feishu.calls[0]["query"] == [("receive_id_type", "open_id")]


async def test_a_token_reply_that_is_not_json_is_a_decoding_failure(feishu: _StubFeishu, bot: FeishuBot):
    feishu.token_reply = b"<html>Bad Gateway</html>"

    with pytest.raises(json.JSONDecodeError):
        await bot.send_message(CONTEXT, "hello")

    assert await bot._get_tenant_token() is None
    assert feishu.calls == []


@pytest.mark.parametrize(
    "expire, seconds_later, token_requests",
    [(7200, 6599, 1), (7200, 6601, 2), (30, 31, 2), (None, 1, 2)],
    ids=["within the lifetime", "ten minutes before expiry", "a lifetime shorter than the margin", "no lifetime given"],
)
async def test_a_token_is_reused_only_while_feishu_says_it_is_valid(
    feishu: _StubFeishu, bot: FeishuBot, clock: "_Clock", expire: Optional[int], seconds_later: int, token_requests: int
):
    feishu.answer(200, SENT)
    feishu.token_reply = {"code": 0, "msg": "ok", "tenant_access_token": "t-stub"}
    if expire is not None:
        feishu.token_reply["expire"] = expire

    await bot.send_message(CONTEXT, "first")
    clock.now += seconds_later
    await bot.send_message(CONTEXT, "second")

    assert len(feishu.token_requests) == token_requests


# --- the adapter: how long an event is remembered ----------------------------


class _Clock:
    def __init__(self) -> None:
        self.now = 1_800_000_000.0

    def time(self) -> float:
        return self.now


@pytest.fixture
def clock():
    clock = _Clock()
    with patch("modules.im.feishu.time.time", clock.time):
        yield clock


@pytest.mark.parametrize("delay", [15, 5 * 60, 60 * 60, 6 * 60 * 60], ids=["15 s", "5 min", "1 h", "6 h"])
def test_an_event_feishu_sends_again_is_dropped_at_each_of_its_retries(clock: _Clock, delay: int):
    bot = FeishuBot(LarkConfig(app_id="cli_adapter", app_secret="adapter-secret"))
    assert bot._is_duplicate_event("evt_1") is False

    clock.now += delay

    assert bot._is_duplicate_event("evt_1") is True
    assert bot._is_duplicate_event("evt_2") is False


def test_event_ids_are_forgotten_after_the_last_retry(clock: _Clock):
    bot = FeishuBot(LarkConfig(app_id="cli_adapter", app_secret="adapter-secret"))
    for index in range(50):
        bot._is_duplicate_event(f"evt_{index}")

    clock.now += 7 * 60 * 60 + 61
    assert bot._is_duplicate_event("evt_later") is False

    assert list(bot._recent_event_ids) == ["evt_later"]
    assert bot._is_duplicate_event("evt_0") is False


def test_a_key_renewed_while_another_thread_sweeps_is_not_lost(clock: _Clock):
    """The long connection's thread and the adapter's loop share the table."""
    bot = FeishuBot(LarkConfig(app_id="cli_adapter", app_secret="adapter-secret"))
    bot._is_duplicate_event("card:click", 30)
    clock.now += 61  # expired, and a sweep is due

    sweeping = threading.Event()
    renewed = threading.Event()

    class _PausingTable(dict):
        """Stops the sweeping thread after it has read the expired entry, before it deletes it."""

        def items(self):
            snapshot = list(super().items())
            if threading.current_thread().name == "sweeper":
                sweeping.set()
                renewed.wait(0.5)
            return snapshot

    bot._recent_event_ids = _PausingTable(bot._recent_event_ids)
    sweeper = threading.Thread(target=bot._is_duplicate_event, args=("evt_other",), name="sweeper")
    sweeper.start()
    assert sweeping.wait(5)

    # The other thread accepts a new click on the same key while the sweep is under way...
    accepted_as_new = bot._is_duplicate_event("card:click", 30)
    renewed.set()
    sweeper.join(5)

    # ...and the same click straight after is still recognised.
    assert accepted_as_new is False
    assert bot._is_duplicate_event("card:click", 30) is True


def _card_click() -> dict[str, Any]:
    return {
        "operator": {"open_id": "ou_user"},
        "action": {"tag": "button", "value": {"key": "stop"}},
        "context": {"open_message_id": "om_card", "open_chat_id": "oc_chat"},
    }


async def test_the_same_card_click_goes_through_again_after_half_a_minute(clock: _Clock):
    bot = FeishuBot(LarkConfig(app_id="cli_adapter", app_secret="adapter-secret"))
    # The step after deduplication is the authorisation check: count the clicks that reach it.
    bot.check_authorization = Mock(return_value=SimpleNamespace(allowed=False, denial="not_admin"))  # type: ignore[method-assign]
    bot._send_auth_denial = AsyncMock()  # type: ignore[method-assign]

    await bot._async_handle_card_action(_card_click())  # accepted at 0 s
    clock.now += 10
    await bot._async_handle_card_action(_card_click())  # a duplicate, which must not extend the memory
    clock.now += 19
    await bot._async_handle_card_action(_card_click())  # 29 s after the accepted click
    assert bot.check_authorization.call_count == 1

    clock.now += 2
    await bot._async_handle_card_action(_card_click())  # 31 s after it
    assert bot.check_authorization.call_count == 2
