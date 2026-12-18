"""Feishu events read by our own dispatcher, held to what ``lark-oapi`` delivered.

The reference is the release the adapter used until it dropped the SDK (1.7.5):
its models defined the shape the adapter has received. What its dispatcher
delivered for each event below was recorded in
``tests/fixtures/feishu_lark_oapi_1_7_5.json`` before it was dropped.

Two contracts:

- the adapter's callbacks receive exactly what they received when the SDK
  parsed the event and the adapter flattened its models: the same fields, the
  same ``None`` for a field Feishu left out, nothing the SDK's model did not
  know, and the same failure for a payload of the wrong shape;
- over a real socket, an event reaches the adapter once and Feishu gets the
  same acknowledgement as before.
"""

from __future__ import annotations

import base64
import json
import threading
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional
from unittest.mock import patch

import pytest

from config.v2_config import LarkConfig
from modules.im.feishu import FeishuBot
from modules.im.feishu_events import FeishuEventDispatcher, FeishuEventError
from tests.feishu_fake import FakeFeishu, card_action_event, message_event, running_adapter

RECORDED = json.loads((Path(__file__).parent / "fixtures" / "feishu_lark_oapi_1_7_5.json").read_text(encoding="utf-8"))


def _through_ours(payload: bytes) -> Dict[str, Any]:
    seen: List[Any] = []
    dispatcher = FeishuEventDispatcher(
        on_message=lambda event_id, event: seen.append(("message", event_id, event)),
        on_card_action=lambda _event_id, event: seen.append(("card", event)),
        on_reaction=lambda event_id, event_type: seen.append(("reaction", event_id, event_type)),
    )
    try:
        result = dispatcher.handle(payload)
    except FeishuEventError:
        return {"seen": seen, "failed": True}
    return {"seen": seen, "failed": False, "answer": None if result is None else json.dumps(result)}


def _reaction_event(kind: str) -> Dict[str, Any]:
    return {
        "schema": "2.0",
        "header": {"event_id": f"evt_{kind}", "event_type": f"im.message.reaction.{kind}_v1", "app_id": "cli_app"},
        "event": {
            "message_id": "om_message",
            "reaction_type": {"emoji_type": "OnIt"},
            "operator_type": "user",
            "user_id": {"open_id": "ou_user"},
            "action_time": "1627641418803",
        },
    }


def _with(event: Dict[str, Any], **changes: Any) -> Dict[str, Any]:
    """``event`` with top-level keys of its ``event`` object replaced (``None`` removes one)."""
    body = json.loads(json.dumps(event))
    for key, value in changes.items():
        if value is None:
            body["event"].pop(key, None)
        else:
            body["event"][key] = value
    return body


MENTION = {
    "key": "@_user_1",
    "id": {"union_id": "on_bot", "user_id": "", "open_id": "ou_bot"},
    "name": "Avibe",
    "tenant_key": "tenant",
    "mentioned_type": "bot",
    "a_field_the_sdk_does_not_know": True,
}

EVENTS: Dict[str, Dict[str, Any]] = {
    "a direct message": message_event(),
    "a group message that mentions the bot": message_event(
        chat_type="group", content='{"text":"@_user_1 hello"}', mentions=[MENTION], user_agent="Mozilla/5.0"
    ),
    "a reply in a thread": message_event(root_id="om_root", parent_id="om_parent", thread_id="omt_thread"),
    "a rich-text post": message_event(
        message_type="post",
        content=json.dumps({"title": "t", "content": [[{"tag": "text", "text": "正文"}, {"tag": "img", "image_key": "k"}]]}),
    ),
    "an image": message_event(message_type="image", content='{"image_key":"img_v3"}'),
    "a file": message_event(message_type="file", content='{"file_key":"file_v3","file_name":"a.pdf"}'),
    "a message with fields the SDK does not know": message_event(update_time="1", brand_new_field={"x": 1}),
    "a message with explicit nulls": message_event(root_id=None, mentions=None, lark_agent_context=None),
    "a message with an agent context": message_event(lark_agent_context={"active_chat_id": "oc_other", "more": 1}),
    "a message with a null mention": message_event(mentions=[None, MENTION]),
    "a message without a sender": _with(message_event(), sender=None),
    "a message with a null sender id": _with(message_event(), sender={"sender_id": None, "sender_type": "user"}),
    "a message event with an empty event": {**message_event(), "event": {}},
    "a message event with a null event": {**message_event(), "event": None},
    "a message event without an event": {key: value for key, value in message_event().items() if key != "event"},
    "a message without an event id": {**message_event(), "header": {"event_type": "im.message.receive_v1"}},
    "a button click": card_action_event(),
    "a form submission": card_action_event(name="submit", form_value={"cwd": "/tmp", "nested": {"a": [1, 2]}}),
    "a select change": card_action_event(tag="select_static", option="claude", value={}),
    "a multi-select change": card_action_event(tag="multi_select_static", options=["a", "b"], checked=True),
    "a click with fields the SDK does not know": card_action_event(input_value="typed", unknown={"x": 1}),
    "a click with a null value": card_action_event(value=None),
    "a click with an empty event": {**card_action_event(), "event": {}},
    "a click with a null event": {**card_action_event(), "event": None},
    "a reaction added": _reaction_event("created"),
    "a reaction removed": _reaction_event("deleted"),
    "a reaction with a null event": {**_reaction_event("created"), "event": None},
    "a reaction without an event": {key: value for key, value in _reaction_event("deleted").items() if key != "event"},
    "a reaction with fields the SDK does not know": _with(_reaction_event("created"), brand_new={"x": 1}),
    "a message whose schema is another version": {**message_event(), "schema": "3.0"},
}

UNREADABLE: Dict[str, bytes] = {
    "not JSON": b"<html>",
    "an event that is a string": json.dumps({**message_event(), "event": "text"}).encode(),
    "a header that is a string": json.dumps({**message_event(), "header": "h"}).encode(),
    "a message that is a list": json.dumps(_with(message_event(), message=["x"])).encode(),
    "mentions that are not a list": json.dumps(message_event(mentions={"key": "@_user_1"})).encode(),
    "a mention that is a string": json.dumps(message_event(mentions=["@_user_1"])).encode(),
    "a sender id that is a string": json.dumps(_with(message_event(), sender={"sender_id": "ou_user"})).encode(),
    "a click value that is a string": json.dumps(card_action_event(value="stop")).encode(),
    "a form value that is a list": json.dumps(card_action_event(form_value=["a"])).encode(),
    "options that are a string": json.dumps(card_action_event(options="a")).encode(),
    "a click context that is a list": json.dumps(_with(card_action_event(), context=[1])).encode(),
    "a reaction event that is a string": json.dumps({**_reaction_event("created"), "event": "text"}).encode(),
    "a reaction type that is a string": json.dumps(_with(_reaction_event("created"), reaction_type="OK")).encode(),
    "a reaction's user that is a string": json.dumps(_with(_reaction_event("deleted"), user_id="ou_user")).encode(),
    "a schema that is a number": json.dumps({**message_event(), "schema": 2}).encode(),
    "a schema that is false": json.dumps({**message_event(), "schema": False}).encode(),
    "a 2.0 event without a header": json.dumps({"schema": "2.0", "event": {}}).encode(),
    "a 1.0 event whose event is null": json.dumps({"uuid": "u", "event": None}).encode(),
    "a uuid that is a number": json.dumps({"uuid": 7, "event": {"type": "p2p_chat_create"}}).encode(),
    "a body that is a list": b"[]",
    "a body that is null": b"null",
}


def test_every_recorded_event_is_checked():
    assert sorted(RECORDED["events"]) == sorted(EVENTS)


@pytest.mark.parametrize("name", list(EVENTS))
def test_the_adapter_receives_what_it_received_through_the_sdk(name: str):
    payload = json.dumps(EVENTS[name], ensure_ascii=False).encode("utf-8")

    ours = _through_ours(payload)

    # Read back as JSON, as it was recorded: tuples become lists.
    assert json.loads(json.dumps(ours, ensure_ascii=False)) == RECORDED["events"][name]


@pytest.mark.parametrize("name", list(UNREADABLE))
def test_a_payload_of_the_wrong_shape_fails_as_it_did_and_reaches_no_callback(name: str):
    """The SDK's dispatcher failed each of these too, before any callback."""
    assert _through_ours(UNREADABLE[name]) == {"seen": [], "failed": True}


@pytest.mark.parametrize(
    "body",
    [
        {"schema": "2.0", "header": {"event_id": "e", "event_type": "im.chat.updated_v1"}, "event": {}},
        {"uuid": "u", "type": "event_callback", "event": {"type": "p2p_chat_create"}},
        {"uuid": "u", "type": "event_callback"},
        {"token": "t"},
    ],
    ids=["a 2.0 event we do not handle", "a 1.0 event", "a 1.0 event with no body", "neither"],
)
def test_an_event_we_do_not_handle_is_acknowledged_and_ignored(body: Dict[str, Any]):
    """The one intended difference: the SDK failed these, and Feishu then sent each four more times."""
    payload = json.dumps(body).encode()

    assert _through_ours(payload) == {"seen": [], "failed": False, "answer": None}


# --- over a socket ------------------------------------------------------------


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeFeishu]:
    # The endpoint is fetched with ``requests``, which reads proxy settings from the environment.
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.setenv(name, "127.0.0.1,localhost")
    # Reconnect at once and try again quickly; a real server says 30 and 120 seconds.
    server = FakeFeishu(
        client_config={"PingInterval": 120, "ReconnectCount": -1, "ReconnectInterval": 0.05, "ReconnectNonce": 0}
    ).start()
    yield server
    server.close()


def _answer(acknowledgement: Any) -> Optional[Any]:
    data = acknowledgement.json().get("data")
    return None if data is None else json.loads(base64.b64decode(data))


def test_a_message_reaches_the_adapter_once_and_is_acknowledged(fake: FakeFeishu):
    with running_adapter(fake) as adapter:
        first = fake.push_event(message_event(event_id="evt_1", text="one"))
        again = fake.push_event(message_event(event_id="evt_1", text="one"))  # Feishu sending it again
        other = fake.push_event(message_event(event_id="evt_2", text="two"))
        acknowledged = [fake.wait_acknowledged(message_id) for message_id in (first, again, other)]

    assert [json.loads(message["message"]["content"])["text"] for message in adapter.messages] == ["one", "two"]
    assert [frame.json() for frame in acknowledged] == [{"code": 200}] * 3
    assert fake.endpoint_requests[0]["body"] == {"AppID": "cli_app", "AppSecret": "socket-secret"}


def test_an_event_delivered_in_pieces_is_joined(fake: FakeFeishu):
    long_text = "长" * 5000
    with running_adapter(fake) as adapter:
        message_id = fake.push_event(message_event(text=long_text), pieces=4)
        acknowledged = fake.wait_acknowledged(message_id)

    assert json.loads(adapter.messages[0]["message"]["content"])["text"] == long_text
    assert acknowledged.json() == {"code": 200}
    # One acknowledgement for the whole event, sent on its last piece.
    assert [frame.headers["seq"] for frame in fake.acknowledgements(message_id)] == ["3"]


def test_a_card_click_is_answered_with_an_empty_object(fake: FakeFeishu):
    with running_adapter(fake) as adapter:
        acknowledged = fake.wait_acknowledged(fake.push_event(card_action_event()))

    assert adapter.clicks[0]["action"]["value"] == {"key": "stop", "thread_id": ""}
    assert acknowledged.json()["code"] == 200
    assert _answer(acknowledged) == {}


def test_an_unreadable_event_is_answered_as_failed_and_an_unknown_one_as_handled(fake: FakeFeishu):
    unknown = {"schema": "2.0", "header": {"event_id": "e", "event_type": "im.chat.updated_v1"}, "event": {}}
    with running_adapter(fake) as adapter:
        failed = fake.wait_acknowledged(fake.push_event({**message_event(), "event": "text"}))
        ignored = fake.wait_acknowledged(fake.push_event(unknown))

    assert failed.json() == {"code": 500}
    assert ignored.json() == {"code": 200}
    assert adapter.messages == []


def test_a_stopped_adapter_does_not_come_back_when_the_next_one_starts(fake: FakeFeishu):
    with running_adapter(fake, "cli_first"):
        pass
    with running_adapter(fake, "cli_second") as second:
        acknowledged = fake.wait_acknowledged(fake.push_event(message_event()))
        threading.Event().wait(0.5)  # ten of the fake's retry intervals

        assert [request["body"]["AppID"] for request in fake.endpoint_requests] == ["cli_first", "cli_second"]
        assert fake.connections_opened == 2
        assert acknowledged.json() == {"code": 200}
        assert len(second.messages) == 1


def test_an_adapter_stopped_while_it_waits_to_reconnect_does_not_come_back_either(fake: FakeFeishu):
    """A connection that decided to reconnect then only sleeps and retries; stopping must end that too."""
    fake.client_config["ReconnectInterval"] = 2
    with running_adapter(fake, "cli_first") as first:
        fake.endpoint_replies = [{"code": 1, "msg": "system busy"}]
        fake.drop_connection()
        fake.wait_until(lambda: len(fake.endpoint_requests) == 2, what="the failed reconnect")
        # Stopped here, two seconds before its next attempt.
    fake.client_config["ReconnectInterval"] = 0.05
    with running_adapter(fake, "cli_second") as second:
        threading.Event().wait(2.5)  # past the moment the first one would have tried again
        acknowledged = fake.wait_acknowledged(fake.push_event(message_event()))

        assert [request["body"]["AppID"] for request in fake.endpoint_requests] == [
            "cli_first",
            "cli_first",
            "cli_second",
        ]
        assert acknowledged.json() == {"code": 200}
        assert (len(first.messages), len(second.messages)) == (0, 1)


def test_stopping_leaves_no_thread_and_reports_no_error(fake: FakeFeishu, caplog: pytest.LogCaptureFixture):
    with caplog.at_level("WARNING"):
        with running_adapter(fake) as adapter:
            fake.wait_acknowledged(fake.push_event(message_event()))
        connection = adapter.bot._connection

    assert connection.is_alive() is False
    assert fake.wait_until(lambda: fake.close_codes, what="the close") == [1000]
    # Not "Event loop stopped before Future completed", not "Task exception was never retrieved".
    assert [record.getMessage() for record in caplog.records] == []


def test_connected_account_follows_verified_lark_bot_info(fake: FakeFeishu):
    fake.app_name = "First"
    with running_adapter(fake) as adapter:
        bot = adapter.bot
        first = fake.wait_until(lambda: bot.connected_account)
        assert first["bot_name"] == "First" and first["bot_id"] == "ou_bot"
        fake.app_name = None
        fake.bot_open_id = "ou_2"
        fake.drop_connection()
        fake.wait_until(lambda: bot._bot_open_id == "ou_2")
        assert bot.connected_account is None
        fake.app_name = "Second"
        fake.drop_connection()
        assert fake.wait_until(lambda: bot.connected_account)["bot_name"] == "Second"
    assert bot.connected_account is None


def test_failed_bot_info_does_not_block_lark_socket(fake: FakeFeishu, monkeypatch):
    lookup = threading.Event()

    async def failed_info(self):
        lookup.set()
        raise TimeoutError

    monkeypatch.setattr(FeishuBot, "_fetch_bot_info", failed_info)
    with running_adapter(fake) as adapter:
        assert lookup.wait(2)
        fake.wait_acknowledged(fake.push_event(message_event()))
        assert adapter.bot.connected_account is None


def test_an_adapter_stopped_before_its_connection_exists_never_connects(fake: FakeFeishu):
    """A stop during a slow start (loading DM chats) finds no connection to stop; none may follow."""
    reached, release = threading.Event(), threading.Event()

    def slow_dm_load() -> None:
        reached.set()
        release.wait(5)

    with patch.object(LarkConfig, "api_base_url", property(lambda _self: fake.url)):
        bot = FeishuBot(LarkConfig(app_id="cli_app", app_secret="socket-secret"))
        bot._populate_dm_chat_ids = slow_dm_load  # type: ignore[method-assign]
        thread = threading.Thread(target=bot.run, daemon=True)
        thread.start()
        assert reached.wait(5)

        bot.stop()
        release.set()
        thread.join(timeout=5)
        threading.Event().wait(0.5)

    assert not thread.is_alive()
    assert bot.verify_stopped() is True
    assert (fake.connections_opened, fake.endpoint_requests) == (0, [])


def test_the_setup_wizard_s_temporary_connection_refuses_events(fake: FakeFeishu, monkeypatch: pytest.MonkeyPatch):
    """Feishu gives an event to one connection of the app; one that lands here must be sent again, not swallowed."""
    from vibe import api

    monkeypatch.setattr(api, "_lark_api_base", lambda _domain="feishu": fake.url)
    try:
        assert api.lark_temp_ws_start("cli_wizard", "wizard-secret", "feishu")["ok"] is True
        connection = api._temp_ws_connection
        fake.wait_connected()
        refused = fake.wait_acknowledged(fake.push_event(message_event()))
    finally:
        assert api.lark_temp_ws_stop() == {"ok": True}

    assert refused.json() == {"code": 500}
    assert fake.endpoint_requests[0]["body"] == {"AppID": "cli_wizard", "AppSecret": "wizard-secret"}
    # Stopping it ends its thread; it used to stay in the SDK's loop for good.
    assert connection.is_alive() is False
    assert api._temp_ws_connection is None


def test_a_wizard_connection_that_has_not_stopped_is_kept_and_said_so(monkeypatch: pytest.MonkeyPatch):
    from vibe import api

    class _Stuck:
        def stop(self, timeout: float = 5.0) -> bool:
            return False

    stuck = _Stuck()
    monkeypatch.setattr(api, "_temp_ws_connection", stuck)

    assert api.lark_temp_ws_stop()["ok"] is False
    assert api.lark_temp_ws_start("cli_wizard", "wizard-secret", "feishu")["ok"] is False
    assert api._temp_ws_connection is stuck
