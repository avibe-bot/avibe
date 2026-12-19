"""Our own Feishu long connection.

Feishu does not document the wire protocol. The reference is ``lark-oapi``
1.7.5, the SDK the adapter used until this client replaced it: what it wrote
and read was recorded in ``tests/fixtures/feishu_lark_oapi_1_7_5.json`` before
it was dropped. Three layers:

- the frame codec against the bytes that SDK's generated protobuf class wrote
  and the fields it read;
- the adapter through one fixed script against a fake Feishu: what the adapter
  received and what Feishu received must be what they were with the SDK;
- what a connection does when it is dropped, refused or stopped.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import random
import socket
import threading
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional
from unittest.mock import patch

import pytest

from modules.im import feishu_ws
from modules.im.feishu_ws import (
    ConnectionRefused,
    EventPieces,
    FeishuLongConnection,
    FrameError,
    answer_frame,
    decode_frame,
    encode_frame,
    ping_frame,
)
from tests.feishu_fake import FakeFeishu, _Frame, card_action_event, message_event, running_adapter, supervised_adapter

RECORDED = json.loads((Path(__file__).parent / "fixtures" / "feishu_lark_oapi_1_7_5.json").read_text(encoding="utf-8"))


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


# --- the codec, against what the SDK's protobuf class wrote and read --------------------


def _random_frames(count: int) -> List[Dict[str, Any]]:
    """The frames the SDK serialised for the recording: the same seed, the same draws, in the same order."""
    rnd = random.Random(20261120)
    frames = []
    for _ in range(count):
        fields: Dict[str, Any] = {
            "SeqID": rnd.getrandbits(rnd.choice([1, 20, 63, 64])),
            "LogID": rnd.getrandbits(rnd.choice([1, 40, 64])),
            "service": rnd.choice([0, 1, 33554678, 2**31 - 1, -1, -(2**31)]),
            "method": rnd.choice([0, 1]),
            "headers": [
                ("type", rnd.choice(["event", "card", "pong"])),
                ("message_id", f"{rnd.getrandbits(64):x}"),
                ("sum", str(rnd.randint(1, 4))),
                ("seq", "0"),
                ("trace_id", "链路-" + f"{rnd.getrandbits(32):x}"),
            ][: rnd.randint(0, 5)],
        }
        if rnd.random() < 0.5:
            fields["payload_encoding"] = "gzip"
        if rnd.random() < 0.5:
            fields["payload_type"] = "json"
        if rnd.random() < 0.9:
            fields["payload"] = rnd.randbytes(rnd.choice([0, 1, 200, 70000]))
        if rnd.random() < 0.5:
            fields["LogIDNew"] = f"{rnd.getrandbits(48):x}"
        frames.append(fields)
    return frames


def _wire(fields: Dict[str, Any]) -> bytes:
    """A frame written by the test's own few lines of protobuf, not by the codec under test."""
    return _Frame(
        seq_id=fields["SeqID"],
        log_id=fields["LogID"],
        service=fields["service"],
        method=fields["method"],
        headers=[list(header) for header in fields["headers"]],
        payload_encoding=fields.get("payload_encoding"),
        payload_type=fields.get("payload_type"),
        payload=fields.get("payload"),
        log_id_new=fields.get("LogIDNew"),
    ).write()


def _digest(blobs: List[bytes]) -> str:
    return hashlib.sha256(b"".join(len(blob).to_bytes(4, "big") + blob for blob in blobs)).hexdigest()


def test_frames_decode_and_encode_as_the_sdk_s_protobuf_did():
    specs = _random_frames(500)
    wires = [_wire(fields) for fields in specs]
    # The test's writer is the SDK's, byte for byte, on all 500.
    assert _digest(wires) == RECORDED["codec"]["random_frames_sha256"]

    for fields, wire in zip(specs, wires):
        frame = decode_frame(wire)

        assert (frame.seq_id, frame.log_id, frame.service, frame.method) == (
            fields["SeqID"],
            fields["LogID"],
            fields["service"],
            fields["method"],
        )
        assert frame.headers == list(fields["headers"])
        assert frame.payload == fields.get("payload")
        assert encode_frame(frame) == wire


def test_a_ping_is_the_sdk_s_ping():
    assert encode_frame(ping_frame(33554678)).hex() == RECORDED["codec"]["ping_hex"]


@pytest.mark.parametrize(
    "code, result",
    [(200, None), (500, None), (200, {}), (200, {"toast": {"type": "info", "content": "已收到"}})],
    ids=["handled", "failed", "an empty card answer", "a card answer with text"],
)
def test_an_answer_is_built_as_the_sdk_built_it(code: int, result: Optional[Dict[str, Any]]):
    """The same 50 frames answered by the SDK's client (``_handle_data_frame``) for the recording."""
    ours = [
        encode_frame(
            answer_frame(decode_frame(_wire(fields)), code=code, result=result, handled_ms=17 if code == 200 else None)
        )
        for fields in _random_frames(50)
    ]

    assert _digest(ours) == RECORDED["codec"]["answers_sha256"][json.dumps([code, result], ensure_ascii=False)]


KNOWN = b"\x08\x07\x10\x08\x18\x09\x20\x01"  # SeqID 7, LogID 8, service 9, method 1
HEADER = b"\x0a\x04type\x12\x05event"  # key "type", value "event"


def _tag(number: int, wire: int) -> bytes:
    """A field's tag, written out by hand: the test must not lean on the codec it tests."""
    key, out = number << 3 | wire, bytearray()
    while key > 0x7F:
        out.append(key & 0x7F | 0x80)
        key >>= 7
    out.append(key)
    return bytes(out)


UNUSUAL_FRAMES = {
    "a varint and a bytes field no schema has": KNOWN + _tag(15, 0) + b"\x2a" + _tag(16, 2) + b"\x03new",
    "a group no schema has": KNOWN + _tag(20, 3) + _tag(1, 0) + b"\x05" + _tag(20, 4),
    "a group inside a group": KNOWN + _tag(20, 3) + _tag(21, 3) + b"\x08\x01" + _tag(21, 4) + _tag(20, 4),
    "a fixed32 and a fixed64 no schema has": KNOWN + _tag(17, 5) + b"\x01\x02\x03\x04" + _tag(18, 1) + bytes(8),
    "a varint no schema has, written longer than need be": KNOWN + _tag(15, 0) + b"\xaa\x80\x00",
    "a field no schema has inside a header": KNOWN + b"\x2a" + bytes([len(HEADER) + 2]) + HEADER + b"\x18\x01",
    "service as minus one in five bytes": b"\x08\x07\x10\x08\x18\xff\xff\xff\xff\x0f\x20\x01",
    "service as minus one in ten bytes": b"\x08\x07\x10\x08\x18" + b"\xff" * 9 + b"\x01\x20\x01",
    "method above 32 bits": b"\x08\x07\x10\x08\x18\x09\x20\x81\x80\x80\x80\x10",
    "a known field twice": KNOWN + b"\x18\x0a",
    "a known field with the wrong wire type": KNOWN + b"\x1a\x01x",
    "an empty payload": KNOWN + b"\x42\x00",
    "a known field under a tag written longer than need be": KNOWN + b"\x88\x00\x07",
    "a header under a tag written longer than need be": KNOWN + b"\xaa\x00" + bytes([len(HEADER)]) + HEADER,
}


@pytest.mark.parametrize("name", list(UNUSUAL_FRAMES))
def test_unusual_frames_are_read_and_written_as_the_sdk_did(name: str):
    recorded = RECORDED["codec"]["unusual"][name]

    frame = decode_frame(UNUSUAL_FRAMES[name])

    assert [frame.seq_id, frame.log_id, frame.service, frame.method, [list(h) for h in frame.headers]] == recorded["fields"]
    assert encode_frame(frame).hex() == recorded["written_hex"]


@pytest.mark.parametrize(
    "wire",
    [
        b"\x08\x07\x10\x08\x18\x09",
        b"",
        KNOWN + b"\x2a\x06\x0a\x04type",
        KNOWN + b"\x2a\x00",
        b"\x88\x00\x07\x10\x08\x18\x09\x20\x01",
        KNOWN + b"\x2a\x0e\x8a\x00\x04type\x12\x05event",
    ],
    ids=[
        "no method",
        "nothing at all",
        "a header without a value",
        "an empty header",
        "SeqID only under a tag written longer than need be",
        "a header's key only under such a tag",
    ],
)
def test_a_frame_without_a_required_field_is_read_and_cannot_be_written_back(wire: bytes):
    """As with the SDK's class: it parsed (these headers), and serialising it again was refused."""
    frame = decode_frame(wire)

    assert [list(header) for header in frame.headers] == RECORDED["codec"]["required_headers"][wire.hex()]
    with pytest.raises(FrameError, match="required"):
        encode_frame(frame)


@pytest.mark.parametrize(
    "wire",
    [
        b"\x08",
        b"\x42\x05ab",
        b"\x0e\x01",
        b"\x32\x02\xff\xfe",
        _tag(20, 3) + b"\x08\x01",
        _tag(20, 4),
        KNOWN + b"\x00\x01",
    ],
    ids=[
        "a varint cut short",
        "a field cut short",
        "a wire type nobody sends",
        "text that is not UTF-8",
        "a group that never ends",
        "the end of a group that never began",
        "field number zero",
    ],
)
def test_bytes_that_are_not_a_frame_are_refused(wire: bytes):
    """The SDK's class refused each of these too."""
    with pytest.raises(FrameError):
        decode_frame(wire)


# --- an event in several pieces ---------------------------------------------------


def test_pieces_are_joined_in_order_whatever_order_they_arrive_in():
    pieces = EventPieces()

    assert pieces.add("m1", 3, 2, b"C") is None
    assert pieces.add("m2", 2, 0, b"x") is None
    assert pieces.add("m1", 3, 0, b"A") is None
    assert pieces.add("m1", 3, 1, b"B") == b"ABC"
    assert pieces.add("m2", 2, 1, b"y") == b"xy"
    assert pieces.add("m3", 1, 0, b"whole") == b"whole"


def test_pieces_of_an_event_that_never_completes_are_dropped_after_five_seconds():
    now = [1000.0]
    with patch.object(feishu_ws.time, "monotonic", lambda: now[0]):
        pieces = EventPieces()
        assert pieces.add("m1", 2, 0, b"A") is None
        now[0] += 4.9
        assert pieces.add("m2", 2, 0, b"x") is None
        now[0] += 5.1  # m1's piece is 10 s old, m2's 5.1 s

        # A late second piece finds nothing to join; the event is Feishu's to send again.
        assert pieces.add("m1", 2, 1, b"B") is None
        assert pieces.add("m2", 2, 1, b"y") is None


@pytest.mark.parametrize("total, index", [(2, 2), (2, -1), (3, 7)])
def test_a_piece_number_outside_the_event_is_refused(total: int, index: int):
    with pytest.raises(FrameError):
        EventPieces().add("m1", total, index, b"A")


# --- the script, as the SDK's client ran it ------------------------------------------

UNKNOWN_EVENT = {"schema": "2.0", "header": {"event_id": "e_unknown", "event_type": "im.chat.updated_v1"}, "event": {}}
UNREADABLE_EVENT = {**message_event(event_id="e_unreadable"), "event": "text"}


def test_the_adapter_and_feishu_see_what_they_saw_with_the_sdk(fake: FakeFeishu):
    """One fixed script; the SDK's client ran the same one for the recording."""
    long_text = "长" * 6000
    with running_adapter(fake) as adapter:
        fake.wait_until(fake.pings, what="the first ping")
        fake.push_event(message_event(event_id="e1", text="one"), message_id="m1")
        fake.push_event(card_action_event(), message_id="m2")
        fake.push_frames(list(reversed(fake.event_frames(message_event(event_id="e3", text=long_text), pieces=4, message_id="m3"))))
        fake.push_event(UNREADABLE_EVENT, message_id="m4")
        fake.push_event(UNKNOWN_EVENT, message_id="m5")
        fake.push_event(message_event(event_id="e1", text="one"), message_id="m6")  # Feishu sending e1 again
        acknowledged = [fake.wait_acknowledged(f"m{number}") for number in range(1, 7)]
    recorded = RECORDED["script"]

    assert fake.endpoint_requests == recorded["endpoint request"]
    assert fake.pings()[0].raw.hex() == recorded["first ping"]
    assert [frame.bytes_without_timing().hex() for frame in acknowledged] == recorded["answers"]
    assert [[frame.headers["message_id"], frame.headers["seq"], frame.json()] for frame in acknowledged] == recorded[
        "answers, read"
    ]
    messages = json.dumps(adapter.messages, sort_keys=True, ensure_ascii=False).encode()
    assert (len(adapter.messages), hashlib.sha256(messages).hexdigest()) == (
        recorded["messages count"],
        recorded["messages_sha256"],
    )
    assert adapter.clicks == recorded["clicks"]
    assert len(fake.received) == recorded["frames Feishu received in all"]
    # And the script did what it was written to do.
    assert recorded["answers, read"] == [
        ["m1", "0", {"code": 200}],
        ["m2", "0", {"code": 200, "data": "e30="}],
        ["m3", "0", {"code": 200}],  # the pieces arrived last first: answered on piece 0
        ["m4", "0", {"code": 500}],
        ["m5", "0", {"code": 200}],
        ["m6", "0", {"code": 200}],
    ]


# --- dropped, refused, stopped -------------------------------------------------------


@pytest.mark.parametrize("at_start", [True, False])
def test_supervisor_does_not_advertise_or_retry_a_refused_app(fake, monkeypatch, at_start):
    monkeypatch.setattr("modules.im.multi._RUNTIME_RETRY_INITIAL_SECONDS", 0.05)
    ready = threading.Event()

    async def connected(**kwargs):
        ready.set()

    if at_start:
        fake.endpoint_code = 10014
    with supervised_adapter(fake, on_transport_ready=connected) as multi:
        if not at_start:
            assert ready.wait(5)
            fake.endpoint_code = 10014
            fake.drop_connection()
        fake.wait_until(lambda: multi.clients["lark"].verify_stopped(), what="receiver exit")
        assert ready.is_set() == (not at_start)
        fake.wait_until(lambda: not multi.is_transport_ready("lark"), timeout=2, what="refusal propagated")
        threading.Event().wait(0.25)  # longer than the supervisor's first retry
        assert len(fake.endpoint_requests) == (1 if at_start else 2)


@pytest.mark.parametrize("exit_reason", ["crash", "retry_budget"])
def test_supervisor_replaces_a_failed_receiver_but_not_a_short_disconnect(fake, monkeypatch, caplog, exit_reason):
    fake.app_name = "First"
    transitions = []

    async def connected(**kwargs):
        transitions.append("up")

    async def disconnected(**kwargs):
        transitions.append("down")

    with supervised_adapter(fake, on_transport_ready=connected, on_transport_unready=disconnected) as multi:
        fake.wait_until(multi.connected_accounts)
        fake.app_name = "Second"
        if exit_reason == "retry_budget":
            fake.client_config["ReconnectCount"] = 0
        fake.drop_connection()
        fake.wait_until(lambda: multi.connected_accounts().get("lark", {}).get("bot_name") == "Second")
        assert transitions == ["up"]

        async def crash():
            raise RuntimeError("socket-secret")

        receiver = multi.clients["lark"]._connection
        if exit_reason == "crash":
            monkeypatch.setattr(receiver, "_reconnect", crash)
        fake.drop_connection()
        fake.wait_until(lambda: "down" in transitions, timeout=3, what="transport unavailable during backoff")
        assert not multi.is_transport_ready("lark") and not multi.connected_accounts()
        fake.wait_until(multi.connected_accounts, timeout=5, what="fresh transport after receiver exit")
        assert multi.clients["lark"]._connection is not receiver
        assert transitions == ["up", "down", "up"]
    assert transitions == ["up", "down", "up", "down"]
    assert "socket-secret" not in caplog.text


def test_a_dropped_connection_is_replaced_through_a_new_endpoint(fake: FakeFeishu):
    with running_adapter(fake) as adapter:
        fake.drop_connection()
        fake.wait_connected(2)
        acknowledged = fake.wait_acknowledged(fake.push_event(message_event()))

    assert len(fake.endpoint_requests) == 2
    assert acknowledged.connection == 1
    assert len(adapter.messages) == 1


@pytest.mark.parametrize(
    "replies",
    [
        [{"code": 1, "msg": "system busy"}],
        [{"code": 1000040343, "msg": "internal error"}],
        [(503, {"msg": "upstream unavailable"})],
        [(502, {})],
        [(200, ["a gateway's page, not Feishu's answer"])],
    ],
    ids=["busy", "internal error", "an HTTP error with a message", "an HTTP error without one", "a reply that is no object"],
)
def test_an_endpoint_that_cannot_answer_now_is_asked_again(fake: FakeFeishu, replies: List[Any]):
    with running_adapter(fake):
        fake.endpoint_replies = list(replies)
        fake.drop_connection()
        fake.wait_connected(2)

    assert len(fake.endpoint_requests) == 3


def test_an_endpoint_that_refuses_the_app_is_not_asked_again(fake: FakeFeishu):
    with running_adapter(fake):
        fake.endpoint_replies = [{"code": 10014, "msg": "app secret invalid"}]
        fake.drop_connection()
        fake.wait_until(lambda: len(fake.endpoint_requests) == 2, what="the refused endpoint request")
        threading.Event().wait(0.5)  # ten retry intervals

        assert len(fake.endpoint_requests) == 2
        assert fake.connections_opened == 1


FINAL = "final"
RETRIED = "retried"


@pytest.mark.parametrize(
    "status, headers, outcome",
    [
        (403, {"Handshake-Status": "403", "Handshake-Msg": "forbidden"}, FINAL),
        (
            400,
            {"Handshake-Status": "514", "Handshake-Msg": "too many", "Handshake-Autherrcode": "1000040350"},
            FINAL,
        ),
        (400, {"Handshake-Status": "514", "Handshake-Msg": "auth failed", "Handshake-Autherrcode": "7"}, RETRIED),
        (400, {"Handshake-Status": "500", "Handshake-Msg": "server error"}, RETRIED),
        (502, {}, RETRIED),
    ],
    ids=["forbidden", "over the connection limit", "another auth failure", "a server error", "a refusal without a reason"],
)
def test_a_refused_handshake_is_final_or_retried_as_feishu_says(
    fake: FakeFeishu, status: int, headers: Dict[str, str], outcome: str
):
    with running_adapter(fake):
        fake.handshake_refusals = [(status, headers)]
        fake.drop_connection()
        fake.wait_until(lambda: fake.handshakes_refused == 1, what="the refused handshake")
        if outcome == RETRIED:
            fake.wait_connected(2)
        else:
            threading.Event().wait(0.5)  # ten retry intervals
            assert fake.connections_opened == 1
            assert len(fake.endpoint_requests) == 2


def test_the_ping_interval_is_the_server_s(fake: FakeFeishu):
    fake.client_config["PingInterval"] = 0.1

    with running_adapter(fake):
        fake.wait_until(lambda: len(fake.pings()) >= 4, timeout=5, what="four pings at the server's interval")

    assert {ping.service for ping in fake.pings()} == {33554678}


def test_a_configuration_sent_with_a_pong_takes_effect(fake: FakeFeishu):
    # The endpoint says to wait five minutes between attempts; the pong that answers the first ping says 50 ms.
    fake.client_config["ReconnectInterval"] = 300
    fake.pong_config = {**fake.client_config, "ReconnectInterval": 0.05}

    with running_adapter(fake):
        fake.wait_until(fake.pings, what="the first ping")
        fake.endpoint_replies = [{"code": 1, "msg": "system busy"}]
        fake.drop_connection()

        # One failed attempt, then the wait between attempts: over in a moment only on the pong's value.
        fake.wait_connected(2, timeout=5)


def test_a_stopped_connection_closes_cleanly_and_stays_closed(fake: FakeFeishu):
    with running_adapter(fake):
        pass
    fake.wait_until(lambda: fake.close_codes, what="the close")
    threading.Event().wait(0.5)  # ten retry intervals

    assert fake.close_codes == [1000]
    assert fake.connections_opened == 1
    assert len(fake.endpoint_requests) == 1


def test_a_peer_that_does_not_complete_the_close_is_cut_off_before_stop_returns(fake: FakeFeishu):
    fake.withhold_close_reply = True
    with running_adapter(fake) as adapter:
        connection = adapter.bot._connection
        transport = fake.wait_until(lambda: connection._socket, what="the socket").transport
    # Leaving the block stopped the adapter and verified its threads gone, within their 5 s.

    assert fake.closes_withheld == 1
    assert transport.is_closing()


def test_stopping_three_times_from_three_threads_ends_once_and_cleanly(fake: FakeFeishu):
    fake.withhold_close_reply = True  # the close takes its 3 s: time for the other stops to land in it
    uncaught: List[Any] = []
    with patch.object(threading, "excepthook", uncaught.append):
        with running_adapter(fake) as adapter:
            connection = adapter.bot._connection
            transport = fake.wait_until(lambda: connection._socket, what="the socket").transport
            stoppers = [threading.Thread(target=connection.stop) for _ in range(3)]
            for index, stopper in enumerate(stoppers):
                stopper.start()
                threading.Event().wait(0.3 * index)
            for stopper in stoppers:
                stopper.join(timeout=10)
            assert connection.stop() is True

    assert uncaught == []
    assert transport.is_closing()
    assert connection._loop.is_closed()


async def test_an_event_that_arrives_after_the_stop_is_neither_taken_nor_answered(fake: FakeFeishu):
    """Feishu sends an unanswered event again, and then the connection that replaced this one gets it."""
    taken: List[bytes] = []
    connection = FeishuLongConnection(
        base_url=fake.url, app_id="cli_app", app_secret="socket-secret", handle_event=taken.append
    )
    running = asyncio.create_task(connection.run())
    await asyncio.to_thread(fake.wait_connected)
    before = await asyncio.to_thread(fake.wait_acknowledged, fake.push_event(message_event(event_id="e_before")))

    connection._stopping = True  # what stop() does first; the cancellation follows from another thread
    late = fake.push_event(message_event(event_id="e_late"))
    await asyncio.sleep(0.3)
    running.cancel()
    await asyncio.gather(running, return_exceptions=True)

    assert before.json() == {"code": 200}
    assert len(taken) == 1
    assert fake.acknowledgements(late) == []


def test_stopping_while_waiting_to_reconnect_does_not_wait_out_the_interval(fake: FakeFeishu):
    fake.client_config["ReconnectInterval"] = 300
    with running_adapter(fake) as adapter:
        fake.endpoint_replies = [{"code": 1, "msg": "system busy"}]
        fake.drop_connection()
        fake.wait_until(lambda: len(fake.endpoint_requests) == 2, what="the failed reconnect")
    # Leaving the block stopped the adapter and joined its threads within their 5 s.

    assert adapter.bot.verify_stopped()


def test_the_connection_s_ticket_is_not_logged(fake: FakeFeishu, caplog: pytest.LogCaptureFixture):
    with caplog.at_level("INFO", logger="modules.im.feishu_ws"):
        with running_adapter(fake):
            pass

    assert "connected to ws://127.0.0.1" in caplog.text
    assert "conn_id=7000" in caplog.text
    for secret in ("access_key", "ticket", "once"):
        assert secret not in caplog.text


def test_the_number_of_attempts_is_the_one_in_force_when_reconnecting_began(fake: FakeFeishu):
    fake.client_config["ReconnectCount"] = 1
    with running_adapter(fake):
        # The one attempt allowed is refused at the handshake, after its endpoint said "without limit".
        fake.client_config["ReconnectCount"] = -1
        fake.handshake_refusals = [(503, {})]
        fake.drop_connection()
        fake.wait_until(lambda: fake.handshakes_refused == 1, what="the refused handshake")
        threading.Event().wait(0.5)  # ten retry intervals

        assert len(fake.endpoint_requests) == 2
        assert fake.connections_opened == 1


@pytest.mark.parametrize(
    "proxy_spelling", [lambda url: url, lambda url: url.split("://")[1]], ids=["with its scheme", "host and port alone"]
)
def test_the_endpoint_is_asked_for_through_the_environment_s_proxy(
    fake: FakeFeishu, proxy_spelling: Any, monkeypatch: pytest.MonkeyPatch
):
    """A deployment that reaches Feishu's API only through its proxy must still get an endpoint."""
    # The fake stands in for the proxy: a proxied request names the whole URL, and the fake answers by its path.
    monkeypatch.setenv("HTTP_PROXY", proxy_spelling(fake.url))
    monkeypatch.setenv("http_proxy", proxy_spelling(fake.url))
    unreachable = "http://feishu-open-platform.invalid"
    received: List[bytes] = []

    connection = FeishuLongConnection(
        base_url=unreachable, app_id="cli_app", app_secret="socket-secret", handle_event=received.append
    )
    connection.start()
    try:
        fake.wait_connected()
        fake.wait_acknowledged(fake.push_event(message_event()))
    finally:
        assert connection.stop() is True

    assert len(received) == 1


class _RecordingProxy:
    """An HTTP proxy that lets nothing through and notes what was asked of it."""

    def __init__(self) -> None:
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        self.asked: List[str] = []
        asked = self.asked

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args: Any) -> None:
                pass

            def do_POST(self) -> None:
                asked.append(self.path)
                self.send_response(502)
                self.send_header("Content-Length", "0")
                self.end_headers()

            do_CONNECT = do_GET = do_POST

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        self._thread = threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


@pytest.mark.parametrize("no_proxy", ["127.0.0.0/8", "127.0.0.1", "*"])
def test_the_app_secret_is_not_sent_to_a_proxy_the_environment_exempts_this_host_from(
    fake: FakeFeishu, no_proxy: str, monkeypatch: pytest.MonkeyPatch
):
    """Which proxy sees the endpoint request, and when none does, is decided by ``requests``, as with the SDK."""
    proxy = _RecordingProxy()
    try:
        for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
            monkeypatch.setenv(name, proxy.url)
        for name in ("NO_PROXY", "no_proxy"):
            monkeypatch.setenv(name, no_proxy)

        with running_adapter(fake):
            pass
    finally:
        proxy.close()

    assert proxy.asked == []
    assert fake.endpoint_requests[0]["body"]["AppSecret"] == "socket-secret"


def test_a_stop_just_after_the_socket_opened_still_closes_it(fake: FakeFeishu):
    """The socket exists and nobody but this coroutine knows it yet: the stop's cancellation must not orphan it."""
    fake.withhold_close_reply = True
    opened: List[Any] = []
    connection = FeishuLongConnection(
        base_url=fake.url, app_id="cli_app", app_secret="socket-secret", handle_event=lambda _payload: None
    )
    connect = feishu_ws.websockets.connect

    async def connect_then_stop(*args: Any, **kwargs: Any) -> Any:
        socket = await connect(*args, **kwargs)
        opened.append(socket)
        connection.stop(timeout=0)  # from the connection's own thread: asks, and does not wait
        return socket

    with patch.object(feishu_ws.websockets, "connect", connect_then_stop):
        connection.start()
        fake.wait_until(lambda: opened and not connection.is_alive(), timeout=10, what="the connection to end")

    assert connection.stop() is True
    assert opened[0].transport.is_closing()
    assert connection._loop.is_closed()
    assert connection._held is None


def test_a_stop_before_or_during_start_is_not_an_error_and_wins(fake: FakeFeishu):
    before = FeishuLongConnection(
        base_url=fake.url, app_id="cli_app", app_secret="socket-secret", handle_event=lambda _payload: None
    )
    assert before.stop() is True
    before.start()
    assert before.is_alive() is False

    failures: List[BaseException] = []

    def attempt(action: Any) -> None:
        try:
            action()
        except BaseException as exc:
            failures.append(exc)

    for _ in range(40):
        racing = FeishuLongConnection(
            base_url=fake.url, app_id="cli_app", app_secret="socket-secret", handle_event=lambda _payload: None
        )
        threads = [threading.Thread(target=attempt, args=(racing.start,)), threading.Thread(target=attempt, args=(racing.stop,))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        assert racing.stop() is True

    assert failures == []
    threading.Event().wait(0.3)
    assert before.is_alive() is False


def test_nothing_feishu_or_the_network_says_reaches_the_log(fake: FakeFeishu, caplog: pytest.LogCaptureFixture):
    """A refusal can quote the secret or the ticket back, in any spelling; so none of its text is logged."""
    with socket.socket() as placeholder:  # a loopback port with nothing behind it
        placeholder.bind(("127.0.0.1", 0))
        closed_port = placeholder.getsockname()[1]
    ticket = "T%2FICKET%3DMARK"  # as it travels; decoded it reads T/ICKET=MARK
    fake.endpoint_replies = [
        (503, {"msg": "bad credentials for socket-secret"}),
        {"code": 1000040343, "msg": "internal error near socket-secret"},
        {"code": 0, "data": {"URL": f"ws://127.0.0.1:{closed_port}/ws/v2?device_id=1&service_id=2&ticket={ticket}"}},
        {"code": 0, "data": {"URL": f"ws://127.0.0.1:1/ws/v2?ticket={ticket}"}},  # names no device
    ]
    # Then a real endpoint, whose handshake is refused twice with the ticket quoted back, both ways.
    fake.handshake_refusals = [
        (400, {"Handshake-Status": "500", "Handshake-Msg": "invalid ticket: once and T%2FICKET%3DMARK"}),
        (400, {"Handshake-Status": "500", "Handshake-Msg": "invalid ticket: T/ICKET=MARK"}),
    ]
    connection = FeishuLongConnection(
        base_url=fake.url, app_id="cli_app", app_secret="socket-secret", handle_event=lambda _payload: None
    )
    connection.config.reconnect_nonce, connection.config.reconnect_interval = 0, 0.02

    with caplog.at_level("DEBUG"):  # everything, the WebSocket library's own handshake lines included
        connection.start()
        try:
            fake.wait_connected(timeout=10)
        finally:
            assert connection.stop() is True

    ours = [record.getMessage() for record in caplog.records if record.name.startswith("modules.im")]
    failures = [line.split("err: ")[1] for line in ours if "connect failed" in line]
    assert failures[:2] == ["the endpoint answered HTTP 503", "the endpoint failed (code 1000040343)"]
    assert failures[2].startswith("the handshake failed (ConnectionRefusedError")  # a kind and a number, no text
    assert failures[3:] == [
        "the endpoint URL is unusable or names no device or service",
        "the handshake was refused (status 500, auth code 0)",
        "the handshake was refused (status 500, auth code 0)",
    ]
    # Every logger but the fake server's own access log, which is Feishu's side of the wire.
    client_side = "\n".join(record.getMessage() for record in caplog.records if record.name != "aiohttp.access")
    for marker in ("socket-secret", "ICKET", "ticket=", "invalid ticket", "bad credentials", "internal error near"):
        assert marker not in client_side


def test_an_app_the_endpoint_refuses_is_told_by_code_alone(fake: FakeFeishu, caplog: pytest.LogCaptureFixture):
    fake.endpoint_code, fake.endpoint_msg = 10014, "app secret invalid: socket-secret"
    connection = FeishuLongConnection(
        base_url=fake.url, app_id="cli_app", app_secret="socket-secret", handle_event=lambda _payload: None
    )

    connection.start()
    fake.wait_until(lambda: not connection.is_alive(), what="the connection to give up")

    assert "Feishu long connection refused, not trying again: 10014: the endpoint refused the app" in caplog.text
    assert "socket-secret" not in caplog.text and "app secret invalid" not in caplog.text
    assert len(fake.endpoint_requests) == 1


def test_a_stop_while_the_endpoint_request_is_out_is_not_done_until_it_returns(fake: FakeFeishu):
    """As with the SDK's client: the request holds the thread; nothing follows from its reply."""
    fake.endpoint_delays = [1.5]
    fake.events_on_open = [message_event()]
    handled: List[bytes] = []
    connection = FeishuLongConnection(
        base_url=fake.url, app_id="cli_app", app_secret="socket-secret", handle_event=handled.append
    )
    connection.start()
    fake.wait_until(lambda: fake.endpoint_requests, what="the endpoint request")

    assert connection.stop(timeout=0.2) is False  # said as it is: its thread is still there
    assert connection.is_alive()

    fake.wait_until(lambda: not connection.is_alive(), timeout=5, what="the connection's thread to end")
    assert connection.stop() is True
    assert (len(fake.endpoint_requests), fake.connections_opened, handled) == (1, 0, [])
    assert connection._loop.is_closed()
    assert not [thread for thread in threading.enumerate() if thread.name.startswith("feishu-ws")]


def test_an_endpoint_that_is_slow_to_answer_costs_no_attempt(fake: FakeFeishu):
    """One attempt is one request: a reply that takes its time is waited for, not counted against the budget."""
    handled: List[bytes] = []
    connection = FeishuLongConnection(
        base_url=fake.url, app_id="cli_app", app_secret="socket-secret", handle_event=handled.append
    )
    connection.config.reconnect_nonce = 0
    connection.start()
    try:
        fake.wait_connected()
        connection.config.reconnect_count, connection.config.reconnect_interval = 2, 0.05
        fake.endpoint_delays = [2.0]  # forty intervals long

        fake.drop_connection()
        fake.wait_connected(connections=2, timeout=8)
        fake.wait_acknowledged(fake.push_event(message_event(event_id="e_after")))
    finally:
        assert connection.stop() is True

    assert len(fake.endpoint_requests) == 2  # the first connection's, and one for the second
    assert len(handled) == 1


def test_an_endpoint_that_says_nothing_is_given_up_on_and_asked_again(
    fake: FakeFeishu, caplog: pytest.LogCaptureFixture
):
    fake.endpoint_delays = [1.5]
    connection = FeishuLongConnection(
        base_url=fake.url, app_id="cli_app", app_secret="socket-secret", handle_event=lambda _payload: None
    )
    connection.config.reconnect_nonce, connection.config.reconnect_interval = 0, 0.05
    with patch.object(feishu_ws, "_ENDPOINT_SILENCE_SECONDS", 0.3):
        connection.start()
        try:
            fake.wait_connected(timeout=8)
        finally:
            assert connection.stop() is True

    assert len(fake.endpoint_requests) == 2
    assert "connect failed, err: the endpoint request failed (ReadTimeout)" in caplog.text


def _frame_with_headers(message_id: str, body: Dict[str, Any], **headers: Optional[str]) -> bytes:
    """An event frame whose headers are as given: ``None`` leaves one out."""
    defaults = {"type": "event", "message_id": message_id, "sum": "1", "seq": "0", "trace_id": "t"}
    return _Frame(
        seq_id=1,
        log_id=2,
        service=33554678,
        method=1,
        headers=[[key, value] for key, value in {**defaults, **headers}.items() if value is not None],
        payload=json.dumps(body).encode("utf-8"),
    ).write()


@pytest.mark.parametrize(
    "headers, handled",
    [
        ({"trace_id": None}, False),
        ({"seq": None}, False),
        ({"sum": "one"}, False),
        ({"seq": ""}, True),  # one piece: which piece is not asked
        ({"seq": "x", "sum": " 1 "}, True),
        ({"sum": "2", "seq": "x"}, False),
    ],
    ids=["no trace id", "no seq", "a sum that is no number", "an empty seq", "a seq that is no number", "the same of two"],
)
def test_a_frame_s_headers_are_read_as_the_sdk_s_client_read_them(
    fake: FakeFeishu, headers: Dict[str, Optional[str]], handled: bool
):
    """Five headers must be there; ``seq`` is only read as a number when there are several pieces."""
    with running_adapter(fake) as adapter:
        fake.push_frames([_frame_with_headers("m_odd", message_event(event_id="e_odd"), **headers)])
        after = fake.wait_acknowledged(fake.push_event(message_event(event_id="e_after")))

    assert after.json() == {"code": 200}
    assert [frame.json() for frame in fake.acknowledgements("m_odd")] == ([{"code": 200}] if handled else [])
    assert len(adapter.messages) == (2 if handled else 1)


def test_an_endpoint_url_that_cannot_be_used_is_asked_for_again(fake: FakeFeishu):
    with running_adapter(fake) as adapter:
        fake.endpoint_replies = [{"code": 0, "data": {"URL": "ws://[not-a-host/ws?ticket=TICKET-MARK"}}]
        fake.drop_connection()
        fake.wait_connected(2)
        fake.wait_acknowledged(fake.push_event(message_event()))

    assert len(fake.endpoint_requests) == 3
    assert len(adapter.messages) == 1


# --- a config written while the switch existed ------------------------------------------


@pytest.mark.parametrize("value", ["sdk", "listen", "parallel", "own", "sideways"])
def test_a_config_from_a_release_with_the_long_connection_switch_loads_and_drops_it(
    value: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
):
    """3.2.8 and 3.2.9 wrote ``lark.long_connection``; it is ignored on load and gone after the next save."""
    from config.v2_config import V2Config

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    written = V2Config.default()
    path = tmp_path / "config.json"
    written.save(path)
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["platforms"] = {"enabled": ["lark"], "primary": "lark"}
    payload["lark"] = {"app_id": "cli_app", "app_secret": "socket-secret", "domain": "feishu", "long_connection": value}
    path.write_text(json.dumps(payload), encoding="utf-8")

    loaded = V2Config.load(path)
    assert (loaded.lark.app_id, loaded.lark.domain) == ("cli_app", "feishu")
    loaded.save(path)
    assert "long_connection" not in json.loads(path.read_text(encoding="utf-8"))["lark"]
