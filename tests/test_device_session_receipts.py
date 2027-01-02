"""DeviceSessions owner contracts over real pairing/admission/output storage.

Listener identity is explicitly a double here, never kernel-peer evidence. The
E2E test covers that boundary. Completed Turns below are storage fixtures, not
claims of Agent execution; projection and receipt ownership consume real rows.
"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
import json
from dataclasses import dataclass, replace
import os
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from config import paths
from core import async_timeouts
from core.bots import BotService
from core.control_requests import new_request
from core.delivery_wakes import DeliveryWakes
from core.handlers.device_session import DeviceSessions
from core.handlers.device_voice import handle_device_voice
from core.input_admission import InputEnvelope, InputProvenance, InputSender, admit_input
from core.surface_v1 import SurfaceError
from storage import message_deliveries as deliveries, messages_service, voice_hardware_setting
from storage.db import get_cached_sqlite_engine
from storage.importer import ensure_sqlite_state
from storage.models import device_surface_requests, message_deliveries, messages, state_meta
from tests.test_device_pairing_v2 import Device, fingerprint_of

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(os.name == "nt", reason="POSIX pairing Store")]


@dataclass(frozen=True)
class LaunchDouble:
    root: Path
    model: str = "m5stack-cores3"
    launch_id: str = "owner-test-launch"


class ReceiptHarness:
    def __init__(self, engine, root):
        from avibe_device.v2 import Store

        self.engine = engine
        self.store = Store(root)
        self.board = Device(fingerprint_of(root))
        self.pair()
        self.launch = LaunchDouble(root)
        self.peer = object()
        self.dispatches = []
        self.wakes = DeliveryWakes(self.dispatch)
        self.controller = SimpleNamespace(config=SimpleNamespace(language="en"))
        self.owner = DeviceSessions(self.controller, self, self.wakes)
        self.controller.device_sessions = self.owner
        self.states = {}
        self.events = []

    def pair(self):
        self.store.redeem(self.board.claim(self.store, {})["code"], "main")
        counter, signature = self.board.sign("ws", self.board.public)
        self.bound = self.store.admit(fingerprint=self.board.fingerprint, public_key=self.board.public,
                                      counter=counter, signature=signature)

    def verify_peer(self, peer):
        """Only substitute listener authority, never claim this is real peer verification."""
        assert peer is self.peer
        return self.launch

    async def dispatch(self, payload):
        # This owner suite observes handoff; it does not claim to run a backend.
        self.dispatches.append(payload)

    async def open(self, **overrides):
        args = {"action": "open", "device_id": self.bound["binding_id"],
                "binding_id": self.bound["binding_id"], "generation": self.bound["generation"], **overrides}
        response = await self.owner.open(self.peer, args)
        self.conversation = self.owner._conversation(response["conversation_id"])
        return self.conversation

    def read(self, rid):
        from storage import surface_text

        with self.engine.connect() as conn:
            binding = self.conversation.binding
            state = surface_text._status(conn, binding, rid)
            return state, surface_text._output_page(conn, binding, state, 0)

    async def reserve(self, body="Original question", *, rid=None):
        rid = rid or str(uuid4())
        state, _ = await self.owner.submit(self.peer, self.conversation, rid, body)
        self.states[rid] = state
        return rid

    def complete(self, rid, body, *, mixed=False, addressed=False, outcome="completed", steered_from=None):
        """Seed a committed output using real Delivery writers; no execution is simulated."""
        tid = "trn_" + uuid4().hex
        with self.engine.begin() as conn:
            original = deliveries.get_delivery(conn, self.states[steered_from or rid]["delivery_id"])
            deliveries.claim_start_batch(conn, turn_id=tid, session_id="ses_main", backend="vibey",
                                                deliveries=[original], dispatch_text="fixture input")
            turn = deliveries.get_turn(conn, tid)
            assert deliveries.bind_native_start(conn, tid, expected_version=turn["version"],
                runtime_key="owner-test", runtime_turn_id=tid, native_turn_id="owner-test:" + tid)
            assert deliveries.materialize_start_acceptance(conn, turn_id=tid, evidence={"kind": "owner_fixture"})
            if steered_from:
                update = deliveries.get_delivery(conn, self.states[rid]["delivery_id"])
                attempt = str(uuid4())
                assert deliveries.open_steer_attempt(conn, update["id"], expected_version=update["version"],
                    turn_id=tid, attempt_id=attempt, expected_native_turn_id="owner-test:" + tid)
                assert deliveries.materialize_steer_acceptance(conn, leader_delivery_id=update["id"],
                    expected_attempt_id=attempt, turn_id=tid, evidence={"kind": "owner_fixture"})
            if mixed:
                web = admit_input(conn, InputEnvelope(
                    session_id="ses_main", scope_id=None, sender=InputSender("user"), kind="user",
                    provenance=InputProvenance(source="web_composer"), dispatch_text="Private Web question",
                    text="Private Web question", to_bot=True,
                ), delivery_id=deliveries.new_delivery_id()).delivery
                attempt = str(uuid4())
                assert deliveries.open_steer_attempt(conn, web["id"], expected_version=web["version"],
                    turn_id=tid, attempt_id=attempt, expected_native_turn_id="owner-test:" + tid)
                assert deliveries.materialize_steer_acceptance(conn, leader_delivery_id=web["id"],
                    expected_attempt_id=attempt, turn_id=tid, evidence={"kind": "owner_fixture"})
            parent = deliveries.get_delivery(conn, self.states[rid]["delivery_id"])["message_id"]
            evidence = {}
            if steered_from and addressed:
                # The model answered this capture. Seed the read boundary too:
                # an unconsumed steer would instead be waiting for a new Turn.
                from storage.agent_transcript import _next_context_seq

                seq = _next_context_seq(conn, 'ses_main')
                conn.execute(messages.update().where(messages.c.id == parent).values(context_seq=seq))
                evidence = {'output_provenance': {deliveries.READ_THROUGH_KEY: seq}}
            row = messages_service.append(conn, scope_id=None, session_id="ses_main", platform="avibe",
                author="agent", source="agent", message_type="result", text=body, content={"kind": "result"},
                metadata={"turn_id": tid, **({"answer_to": parent} if addressed else {})})
            if outcome is not None:
                assert deliveries.terminalize_turn(conn, tid, outcome=outcome, settled_by="terminal_result",
                                                   evidence_kind="owner_fixture", evidence=evidence)["changed"]
        return row

    async def emit(self, event):
        self.events.append(event)

    async def answer(self, body="", *, rid=None):
        self.events.clear()
        rid = rid or str(uuid4())
        response = await self.owner.answer(self.peer, self.conversation.id, rid, body, self.emit)
        return rid, response

    @property
    def speech(self):
        return [event["text"] for event in self.events]

    async def drain(self, *, rid=None, segments=None):
        envelope = self.conversation.envelope
        if getattr(envelope, "phase", "prepared") == "prepared":
            await self.owner.playback(self.peer, self.conversation.id, rid or envelope.request_id,
                                      envelope.segments if segments is None else segments, phase="started")
        await self.owner.playback(self.peer, self.conversation.id, rid or envelope.request_id,
                                  envelope.segments if segments is None else segments)

    @property
    def pending_entries(self):
        with self.engine.connect() as conn:
            raw = conn.scalar(select(state_meta.c.value_json).where(state_meta.c.key == voice_hardware_setting.PENDING_KEY))
            return json.loads(raw)['requests'] if raw else {}

    def counts(self):
        with self.engine.connect() as conn:
            return tuple(conn.scalar(select(func.count()).select_from(table))
                         for table in (device_surface_requests, message_deliveries, messages))


@pytest.fixture
async def receipt_owner(tmp_path):
    assert paths.get_state_dir().is_relative_to(tmp_path)
    ensure_sqlite_state()
    engine = get_cached_sqlite_engine()
    with BotService() as bots:
        bots.ensure_main_bot()
        bots.store.update("main", model="test-model")
        other = bots.create_bot(display_name="Other", handle="other")
        bots.store.update(other.agent.name, model="test-model")
    with engine.begin() as conn:
        voice_hardware_setting.set_enabled(conn, True)
    harness = ReceiptHarness(engine, tmp_path / "pairing")
    await harness.open()
    try:
        yield harness
    finally:
        await harness.wakes.close()


async def test_fallback_greeting_is_local_and_cannot_acknowledge_pending_work(receipt_owner):
    h = receipt_owner
    original = await h.reserve("Check the build.")
    h.complete(original, "The build passed.")
    before = h.counts()
    await h.answer("Hello!")
    assert h.speech == ["Hello!"]
    assert h.conversation.envelope.source_request_id is None
    await h.drain()
    assert h.counts() == before
    await h.answer()
    assert h.speech == ["The build passed."]
    assert h.conversation.envelope.source_request_id == original


@pytest.mark.parametrize(("text", "expected"), [
    ("What time is it?", "It's 12:05 AM here."),
    ("WHAT’S TODAY’S DATE?", "Here, today's date is January 2, 2026."),
    ("现在几点了？", "这里现在是0:05。"),
    ("今天是几号？", "这里今天是2026年1月2日。"),
    ("What’s the date?", None),
    ("What is the date?", None),
    (" 好   吗？ ", None),
    ("THAnk   you.", "You're welcome!"),
    ("谢谢！", "不客气！"),
])
async def test_fallback_local_rules_use_only_whole_utterances_and_host_clock(receipt_owner, monkeypatch, text, expected):
    from datetime import datetime, timedelta, timezone
    from core.handlers import device_voice_fallback

    monkeypatch.setattr(device_voice_fallback, "_local_now",
                        lambda: datetime(2026, 1, 2, 0, 5, tzinfo=timezone(timedelta(hours=8))))
    h = receipt_owner
    before = h.counts()
    await h.answer(text)
    if expected is None:
        assert h.counts() == (before[0] + 1, before[1] + 1, before[2])
    else:
        assert h.speech == [expected] and h.counts() == before
        assert h.conversation.envelope.source_request_id is None
    await h.drain()


@pytest.mark.parametrize(("utterance", "handoff"), [
    pytest.param("Hello, check the build.", "I'll ask Vibey to handle it.", id="ordinary"),
    pytest.param("没啥了", None, id="withdrawal"),
])
async def test_pending_handoff_acknowledges_only_ordinary_input_without_polling(
        receipt_owner, monkeypatch, utterance, handoff):
    h = receipt_owner
    before = h.counts()

    async def must_not_poll(*_):
        pytest.fail("a fresh handoff must not read a reply")

    monkeypatch.setattr(h.owner, "recovery_results", must_not_poll)
    rid, response = await h.answer(utterance)
    assert h.counts() == (before[0] + 1, before[1] + 1, before[2])
    with h.engine.connect() as conn:
        state, original = conn.execute(select(message_deliveries.c.state, message_deliveries.c.dispatch_text)).one()
    assert (state, original) == ("reserved", utterance)
    if handoff is None:
        assert response == {"request_id": rid, "outcome": "silent"}
        assert not h.speech and h.conversation.envelope is None
    else:
        assert h.speech == [handoff] and h.conversation.envelope.source_request_id is None
        await h.drain(rid=rid)
    assert not h.pending_entries[rid]["settled"]


async def test_unavailable_output_revision_is_skipped_without_settlement_or_web_loss(receipt_owner):
    h = receipt_owner
    first = await h.reserve("First")
    row = h.complete(first, "First result.")
    second = await h.reserve("Second")
    h.complete(second, "Second result.")
    before = h.counts()
    rid, _ = await h.answer()
    envelope = h.conversation.envelope
    args = {"action": "playback_unavailable", "conversation_id": h.conversation.id,
            "request_id": rid, "segment_ids": envelope.segments, "reason": "audio_too_long"}
    response = await handle_device_voice(h.controller, new_request("device.voice", args), peer=h.peer)
    assert response["payload"]["ok"]
    assert h.conversation.envelope is None
    assert not h.pending_entries[first]['settled']
    await h.answer()
    assert h.speech == ["Second result."]
    await h.drain()
    assert h.counts() == before
    # Content revision, not a permanent request ban: an edited result is eligible.
    with h.engine.begin() as conn:
        conn.execute(messages.update().where(messages.c.id == row["id"]).values(content_text="Edited result."))
    await h.answer()
    assert h.speech == ["Edited result."]


@pytest.mark.parametrize("invalid", ["wrong_request", "partial", "reversed", "unknown_reason", "after_start"])
async def test_unavailable_requires_prepared_exact_envelope(receipt_owner, invalid):
    h = receipt_owner
    original = await h.reserve()
    h.complete(original, "First sentence. Second sentence.")
    rid, _ = await h.answer()
    envelope = h.conversation.envelope
    if invalid == "after_start":
        await h.owner.playback(h.peer, h.conversation.id, rid, envelope.segments, phase="started")
    args = {"action": "playback_unavailable", "conversation_id": h.conversation.id,
            "request_id": str(uuid4()) if invalid == "wrong_request" else rid,
            "segment_ids": (["s1"] if invalid == "partial" else
                            ["s2", "s1"] if invalid == "reversed" else envelope.segments),
            "reason": "timeout" if invalid == "unknown_reason" else "audio_too_long"}
    response = await handle_device_voice(h.controller, new_request("device.voice", args), peer=h.peer)
    assert not response["payload"]["ok"]
    assert h.conversation.envelope is envelope
    await h.owner.close(h.peer, h.conversation.id)
    await h.open()
    await h.answer()
    assert h.speech == ["First sentence.", "Second sentence."]


async def test_playback_preparation_is_not_a_receipt_and_cannot_be_repeated(receipt_owner):
    h = receipt_owner
    original = await h.reserve()
    h.complete(original, "Answer.")
    rid, _ = await h.answer()
    envelope = h.conversation.envelope
    with pytest.raises(ValueError, match="device_playback_mismatch"):
        await h.owner.playback(h.peer, h.conversation.id, rid, envelope.segments)
    await h.owner.playback(h.peer, h.conversation.id, rid, envelope.segments, phase="started")
    with pytest.raises(ValueError, match="device_playback_mismatch"):
        await h.owner.playback(h.peer, h.conversation.id, rid, envelope.segments, phase="started")
    assert not h.pending_entries[original]['settled']
    await h.owner.close(h.peer, h.conversation.id)
    await h.open()
    await h.answer()
    assert h.speech == ["Answer."]
    await h.drain()


@pytest.mark.parametrize("text", ["", "read the previous result"])
async def test_recovery_cancels_a_blocked_read_at_the_absolute_reply_deadline(receipt_owner, monkeypatch, text):
    from core.handlers import device_session

    h = receipt_owner
    original = await h.reserve()
    before = h.counts()
    entered, cancelled = asyncio.Event(), asyncio.Event()

    async def blocked_read(peer, conversation):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    # Simulate arrival 3.5s past admission after the real reservation. Leave
    # the event loop's monotonic clock alone so cancellation runs normally.
    monkeypatch.setattr(device_session, "time", SimpleNamespace(time=lambda: 103.5))
    monkeypatch.setattr(h.owner, "recovery_results", blocked_read)
    async with async_timeouts.timeout(2):
        with pytest.raises(asyncio.TimeoutError):
            await h.owner.answer(h.peer, h.conversation.id, str(uuid4()), text, h.emit, deadline=100)
    assert entered.is_set() and cancelled.is_set()
    assert not h.speech and h.conversation.envelope is None and h.counts() == before
    assert not h.pending_entries[original]['settled']


async def test_recovery_drains_in_order_without_writing_another_input(receipt_owner):
    h = receipt_owner
    old = await h.reserve("Old")
    h.complete(old, "Old answer.")
    fresh = await h.reserve("Fresh")
    h.complete(fresh, "Fresh answer.")
    with h.engine.connect() as conn:
        web_before = conn.execute(select(messages)).all()
    before = h.counts()
    old_capture, _ = await h.answer()
    assert old_capture not in {old, fresh} and h.speech == ["Old answer."]
    await h.drain()
    fresh_capture, _ = await h.answer()
    assert fresh_capture not in {old, fresh, old_capture} and h.speech == ["Fresh answer."]
    envelope = h.conversation.envelope
    await h.owner.playback(h.peer, h.conversation.id, fresh_capture, envelope.segments, phase="started")
    with pytest.raises(ValueError, match="device_playback_mismatch"):
        await h.owner.playback(h.peer, h.conversation.id, old_capture, envelope.segments)
    assert not h.pending_entries[fresh]['settled']
    await h.drain()
    _, result = await h.answer()
    assert result["outcome"] == "silent" and not h.speech
    assert h.counts() == before
    with h.engine.connect() as conn:
        assert conn.execute(select(messages)).all() == web_before

@pytest.mark.parametrize("short", [False, True])
async def test_short_upstream_failure_is_host_owned_and_retains_fixed_reason(receipt_owner, monkeypatch, short):
    h = receipt_owner
    rid = str(uuid4())
    async def unavailable(*args):
        raise ValueError("voice_upstream_unavailable")
    monkeypatch.setattr("core.handlers.device_voice.cloud_audio", unavailable)
    response = await handle_device_voice(h.controller, new_request("device.voice", {
        "action": "transcribe", "audio": "provider-fixture", "conversation_id": h.conversation.id,
        "request_id": rid, "short_clip": short,
    }), peer=h.peer)
    if short:
        assert response["payload"]["ok"] and response["payload"]["outcome"] == "not_heard"
        _, answer = await h.answer(rid=rid)
        assert answer["outcome"] == "not_heard" and len(h.speech) == 1
        await h.drain()
        _, answer = await h.answer(rid=rid)
        assert answer["outcome"] == "silent"
    else:
        assert not response["payload"]["ok"]
        assert response["payload"]["reason"] == "voice_upstream_unavailable"


@pytest.mark.parametrize("body", ["", "Short result.", "A" * 130 + ".", "```python\nprint(1)\n```"])
@pytest.mark.parametrize("outcome", ["completed", "failed", "canceled", None])
async def test_recovery_requires_completed_work_and_spoken_output(receipt_owner, body, outcome):
    h = receipt_owner
    rid = await h.reserve()
    h.complete(rid, body, outcome=outcome)
    before = h.counts()
    await h.answer()
    if outcome == "completed" and body == "Short result.":
        assert h.speech == [body]
        assert h.conversation.envelope.source_request_id == rid
        await h.drain()
    else:
        assert not h.speech and h.conversation.envelope is None
        assert not h.pending_entries[rid]['settled']
    assert h.counts() == before

@pytest.mark.parametrize("outcome", ["completed", "failed", "canceled", None])
@pytest.mark.parametrize("body", ["", "Update result.", "A" * 130 + "."])
async def test_steered_capture_uses_terminal_truth_and_its_own_addressed_output(receipt_owner, outcome, body):
    """A later capture shares the Turn, but only its addressed reply can be spoken."""
    h = receipt_owner
    old = await h.reserve("Original")
    rid = await h.reserve("Update")
    row = h.complete(rid, body, steered_from=old, addressed=True, outcome=outcome)
    before = h.counts()
    state, page = h.read(rid)
    assert state["stream_request_id"] == old and page["outputs"][0]["output_id"] == row["id"]
    await h.answer()
    playable = outcome == "completed" and body == "Update result."
    assert h.speech == ([body] if playable else [])
    if playable:
        assert h.conversation.envelope.source_request_id == rid
        assert not h.pending_entries[rid]['settled']
        await h.drain()
    else:
        assert h.conversation.envelope is None
    assert bool(h.pending_entries[rid]["settled"]) is playable
    assert not h.pending_entries[old]['settled']
    await h.answer()
    assert not h.speech  # No old-answer attribution, active output, or failed-result replay.
    with h.engine.connect() as conn:
        assert conn.scalar(select(messages.c.content_text).where(messages.c.id == row["id"])) == body
    assert h.counts() == before


async def test_retired_capture_reports_not_finished_without_claiming_web_output(receipt_owner):
    h = receipt_owner
    rid = await h.reserve()
    with h.engine.begin() as conn:
        assert deliveries.retire_reserved(conn, "ses_main", h.states[rid]["delivery_id"], reason="fixture")
    before = h.counts()
    await h.answer("Original question", rid=rid)
    assert h.speech == [h.owner._copy("sessionNotFinished")]
    assert h.conversation.envelope.source_request_id is None
    await h.drain()
    assert not h.pending_entries[rid]['settled']
    assert h.counts() == before


@pytest.mark.parametrize("outcome", ["failed", "canceled"])
async def test_recovery_skips_an_ineligible_older_item(receipt_owner, outcome):
    h = receipt_owner
    old = await h.reserve("Old")
    h.complete(old, "Old output.", outcome=outcome)
    fresh = await h.reserve("Fresh")
    h.complete(fresh, "Fresh result.")
    await h.answer()
    assert h.speech == ["Fresh result."] and h.conversation.envelope.source_request_id == fresh
    await h.drain()
    assert not h.pending_entries[old]['settled']


async def test_fallback_handoff_reads_current_localized_name_at_admission(receipt_owner):
    h = receipt_owner
    h.controller.config.language = "zh"
    await h.answer("检查构建。")
    assert h.speech == ["我让歪比去办。"]
    await h.drain()
    with BotService() as bots:
        bots.update_bot("main", display_name="小歪")
    await h.answer("检查另一份构建。")
    assert h.speech == ["我让小歪去办。"]
    await h.drain()


@pytest.mark.parametrize("name", ["Dr. Who", "Vibey!"])
async def test_handoff_never_reads_the_handle_for_a_multi_sentence_name(receipt_owner, name):
    h = receipt_owner
    with BotService() as bots:
        bots.update_bot("main", display_name=name)
    await h.answer("Check the build.")
    assert h.speech == ["I've passed that along."]
    await h.drain()


@pytest.mark.parametrize(("outcome", "utterance"), [
    pytest.param("completed", "Original question", id="completed"),
    pytest.param("failed", "Original question", id="failed"),
    pytest.param("canceled", "Original question", id="canceled"),
    pytest.param("failed", "没啥了", id="failed-withdrawal"),
])
async def test_terminal_retry_does_not_announce_future_work(receipt_owner, outcome, utterance):
    h = receipt_owner
    rid = await h.reserve(utterance)
    h.complete(rid, "The result.", outcome=outcome)
    state, _ = h.read(rid)
    assert state["completed"] and state["outcome"] == outcome
    before = h.counts()
    _, response = await h.answer(utterance, rid=rid)
    assert response["request_id"] == rid
    assert h.counts() == before
    if outcome == "completed":
        assert response["outcome"] == "silent" and not h.speech
    else:
        assert h.speech == [h.owner._copy("sessionNotFinished")]
        assert h.conversation.envelope.source_request_id is None
        await h.drain(rid=rid)
    assert not h.pending_entries[rid]['settled']


async def test_fallback_handoff_waits_for_durable_admission_only(receipt_owner, monkeypatch):
    h = receipt_owner
    entered, release = asyncio.Event(), asyncio.Event()
    original_submit = h.owner.submit
    before = h.counts()

    async def paused_submit(*args, **kwargs):
        entered.set()
        await release.wait()
        return await original_submit(*args, **kwargs)

    monkeypatch.setattr(h.owner, "submit", paused_submit)
    task = asyncio.create_task(h.answer("Check the build."))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        assert not h.speech and h.conversation.envelope is None and h.counts() == before
        release.set()
        await asyncio.wait_for(task, 3)
        assert h.speech == ["I'll ask Vibey to handle it."]
        assert h.counts() == (before[0] + 1, before[1] + 1, before[2])
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_sqlite_writer_contention_releases_pairing_lock_and_rechecks_unpair(receipt_owner):
    """A busy writer must not block the pairing reader or admit after unpair."""
    import time

    h = receipt_owner
    before = h.counts()
    conn = h.engine.connect()
    conn.exec_driver_sql("BEGIN IMMEDIATE")
    submit = asyncio.create_task(h.owner.submit(h.peer, h.conversation, str(uuid4()), "Question",
                                                deadline=time.time() + 2))
    def unpair_between_attempts():
        with h.store._locked(deadline=time.monotonic() + .3):
            row = h.store._read()
            row["binding"] = None
            row["generation"] += 1
            h.store._write(row)
    try:
        await asyncio.sleep(.05)
        await asyncio.to_thread(unpair_between_attempts)
    finally:
        conn.rollback()
        conn.close()
        # Retrieve the failure even if the Store-lock observation itself fails.
        result = (await asyncio.gather(submit, return_exceptions=True))[0]
    assert isinstance(result, ValueError) and str(result) == "device_session_unavailable"
    assert h.counts() == before


async def test_admission_expiring_inside_reservation_rolls_back_without_handoff(receipt_owner, monkeypatch):
    import time
    from storage import surface_text

    h = receipt_owner
    before = h.counts()
    reserve = surface_text.reserve_in
    entered = []
    def slow_reservation(*args, **kwargs):
        result = reserve(*args, **kwargs)
        entered.append(True)
        time.sleep(.3)
        return result
    monkeypatch.setattr(surface_text, "reserve_in", slow_reservation)
    with pytest.raises(ValueError, match="deadline_expired"):
        await h.owner.submit(h.peer, h.conversation, str(uuid4()), "Question", deadline=time.time() + .2)
    assert entered and h.counts() == before and h.dispatches == []


@pytest.mark.parametrize("bad_receipt", ["original_request", "partial", "reordered", "duplicate"])
async def test_lost_drain_replays_whole_envelope_and_only_current_full_receipt_settles(receipt_owner, bad_receipt):
    h = receipt_owner
    original = await h.reserve()
    h.complete(original, "First complete sentence. Second complete sentence.")
    await h.answer()
    first = list(h.speech)
    assert len(first) == 2
    await h.owner.close(h.peer, h.conversation.id)
    await h.open()
    before = h.counts()
    current, _ = await h.answer()
    assert h.speech == first
    envelope = h.conversation.envelope
    assert envelope.source_request_id == original and envelope.request_id == current
    bad_rid = original if bad_receipt == "original_request" else current
    bad_segments = {"original_request": ["s1", "s2"], "partial": ["s1"],
                    "reordered": ["s2", "s1"], "duplicate": ["s1", "s1"]}[bad_receipt]
    with pytest.raises(ValueError, match="device_playback_mismatch"):
        await h.drain(rid=bad_rid, segments=bad_segments)
    assert h.conversation.envelope is envelope
    assert not h.pending_entries[original]['settled']
    await h.drain()
    assert h.pending_entries[original]["settled"]
    await h.open()
    _, response = await h.answer()
    assert response["outcome"] == "silent" and h.speech == []
    assert h.counts() == before  # Recovery neither submits an input nor duplicates a Web reply.


async def test_fresh_input_takes_precedence_without_settling_earlier_result(receipt_owner):
    h = receipt_owner
    old = await h.reserve("Old question")
    h.complete(old, "Old answer.")
    await h.answer("New question")
    assert h.speech == ["I'll ask Vibey to handle it."]
    assert h.conversation.envelope.source_request_id is None
    await h.drain()
    assert not h.pending_entries[old]['settled']
    before = h.counts()
    await h.answer()
    assert h.speech == ["Old answer."] and h.conversation.envelope.source_request_id == old
    assert h.counts() == before

@pytest.mark.parametrize("text", [
    "read the previous result", "  READ   the previous result!  ", "读一下之前的结果。 ",
])
@pytest.mark.parametrize("available", [False, True])
async def test_explicit_recovery_selects_existing_result_without_a_second_submission(receipt_owner, text, available):
    h = receipt_owner
    if available:
        original = await h.reserve()
        h.complete(original, "The earlier result.")
    before = h.counts()
    await h.answer(text)
    assert h.speech == (["The earlier result."] if available else ["There is no result waiting to be played."])
    await h.drain()
    assert h.counts() == before


@pytest.mark.parametrize("text", ["What does the previous result mean?", "读一下之前的结果，然后删掉它。"])
async def test_ordinary_questions_about_results_still_submit(receipt_owner, text):
    h = receipt_owner
    rid, _ = await h.answer(text)
    assert h.conversation.envelope.source_request_id is None and rid in h.pending_entries
    with h.engine.connect() as conn:
        assert conn.scalar(select(message_deliveries.c.dispatch_text)) == text


async def test_local_control_receipt_cannot_settle_a_pending_partner_result(receipt_owner):
    """A local confirmation consumes only its matching envelope, never older output."""
    h = receipt_owner
    original = await h.reserve()
    h.complete(original, "The earlier result.")
    before = h.counts()
    rid = str(uuid4())
    response = await h.owner.device_control(h.peer, h.conversation.id, rid, "静音", "已静音。")
    assert response == {"request_id": rid, "segment_id": "s1"}
    for received_rid, segments, phase in [
        (rid, ["s1"], "drained"),
        (original, ["s1"], "started"),
        (rid, ["s2"], "started"),
    ]:
        with pytest.raises(ValueError, match="device_playback_mismatch"):
            await h.owner.playback(h.peer, h.conversation.id, received_rid, segments, phase=phase)
        assert h.conversation.envelope.phase == "prepared"
    await h.drain()
    assert not h.pending_entries[original]["settled"] and h.counts() == before
    await h.answer()
    assert h.speech == ["The earlier result."]
    assert h.conversation.envelope.source_request_id == original
    await h.drain()



@pytest.mark.parametrize("capture", ["no_speech", "not_heard"])
async def test_empty_capture_never_submits_and_retry_cue_requires_drain_once(receipt_owner, monkeypatch, capture):
    h = receipt_owner
    rid = str(uuid4())
    before = h.counts()
    if capture == "not_heard":
        async def transcribe(*args):
            return {"text": " …。 "}
        monkeypatch.setattr("core.handlers.device_voice.cloud_audio", transcribe)
        response = await handle_device_voice(h.controller, new_request("device.voice", {
            "action": "transcribe", "audio": "provider-fixture", "conversation_id": h.conversation.id,
            "request_id": rid,
        }), peer=h.peer)
        assert response["payload"]["ok"]
    _, response = await h.answer(rid=rid)
    if capture == "not_heard":
        assert len(h.speech) == 1
        with pytest.raises(ValueError, match="device_playback_pending"):
            await h.answer()
        await h.drain()
        _, response = await h.answer(rid=rid)
        assert response["outcome"] == "silent" and h.speech == []
        rid = str(uuid4())
        response = await handle_device_voice(h.controller, new_request("device.voice", {
            "action": "transcribe", "audio": "provider-fixture", "conversation_id": h.conversation.id,
            "request_id": rid,
        }), peer=h.peer)
        assert response["payload"]["ok"]
        _, response = await h.answer(rid=rid)
    assert response["outcome"] == "silent" and h.speech == []
    assert h.counts() == before and h.dispatches == []


@pytest.mark.parametrize("change", ["launch", "unpair", "generation", "target"])
async def test_changed_binding_or_launch_cannot_release_old_audio(receipt_owner, change):
    h = receipt_owner
    rid = await h.reserve()
    h.complete(rid, "Old result must remain in Web.")
    await h.answer()
    if change == "generation":
        with pytest.raises(ValueError, match="device_session_unavailable"):
            await h.open(generation=h.bound["generation"] - 1)
        return
    if change == "launch":
        h.launch = replace(h.launch, launch_id="new-owner-test-launch")
    elif change == "unpair":
        h.store.unpair(h.bound["binding_id"])
    else:
        h.store.set_bot("other", running=False)
    before = h.counts()
    for operation in (h.drain, h.answer):
        with pytest.raises(ValueError, match="device_session_unavailable"):
            await operation()
    assert h.counts() == before
    if change == "unpair":
        h.pair()
    await h.open()
    _, response = await h.answer()
    if change == "launch":
        assert h.speech == ["Old result must remain in Web."]
        await h.drain()
        await h.open()
        _, response = await h.answer()
    assert response["outcome"] == "silent" and h.speech == []
    assert h.counts() == before


async def test_exact_retry_reuses_real_reservation_and_payload_conflict_is_not_work(receipt_owner):
    h = receipt_owner
    rid = await h.reserve("你好，检查文件。")
    state = h.states[rid]
    before = h.counts()
    same, eligible = await h.owner.submit(h.peer, h.conversation, rid, "你好，检查文件。")
    assert same["delivery_id"] == state["delivery_id"] and eligible
    with pytest.raises(SurfaceError, match="request_conflict"):
        await h.owner.submit(h.peer, h.conversation, rid, "不同请求。")
    assert h.counts() == before and len(h.pending_entries) == 1


async def test_full_replay_window_preserves_submission_web_and_inflight_receipt(receipt_owner, monkeypatch):
    h = receipt_owner
    monkeypatch.setattr("storage.device_pending.MAX_PENDING", 2)
    oldest = await h.reserve("Old long question")
    old_row = h.complete(oldest, "A" * 121 + ".")
    playing = await h.reserve("Question being played")
    h.complete(playing, "Playing result.")
    await h.answer()
    assert h.conversation.envelope.source_request_id == playing
    fresh = await h.reserve("New question despite full replay window")
    h.complete(fresh, "New result.")
    pending = h.pending_entries
    assert set(pending) == {playing, fresh}
    before = h.counts()
    state, eligible = await h.owner.submit(h.peer, h.conversation, oldest, "Old long question")
    assert state["delivery_id"] == h.states[oldest]["delivery_id"] and not eligible
    assert set(pending) == {playing, fresh} and h.counts() == before
    await h.drain()  # This receipt still maps to the protected older envelope.
    await h.answer()
    assert h.speech == ["New result."]
    await h.drain()
    await h.answer("read the previous result")
    assert h.speech == ["There is no result waiting to be played."]
    with h.engine.connect() as conn:
        assert conn.execute(select(messages.c.content_text).where(messages.c.id == old_row["id"])).scalar_one() == "A" * 121 + "."
    assert h.counts() == before


@pytest.mark.parametrize(("mixed", "addressed", "audible"), [
    (False, False, True), (True, False, False), (True, True, True),
])
async def test_shared_output_attribution_controls_recovery(receipt_owner, mixed, addressed, audible):
    h = receipt_owner
    rid = await h.reserve()
    h.complete(rid, "Attributed answer.", mixed=mixed, addressed=addressed)
    status, page = h.read(rid)
    assert status["completed"] and bool(page["outputs"]) is audible
    await h.answer()
    assert h.speech == (["Attributed answer."] if audible else [])


@pytest.mark.parametrize("body", [
    "First sentence. Second sentence. Do not proceed.",
    "Complete sentence. The missing conclusion is",
    "A" * 120 + ".",
    "The check found " + "x" * 60 + ". Do not proceed until the failed safety check has been resolved.",
])
async def test_unrepresentable_result_is_wholly_withheld_instead_of_truncated(receipt_owner, body):
    h = receipt_owner
    rid = await h.reserve()
    h.complete(rid, body)
    before = h.counts()
    _, response = await h.answer()
    assert response.get("outcome") == "silent" and h.speech == [], (response, h.speech)
    assert rid in h.pending_entries
    assert h.counts() == before


@pytest.mark.parametrize("rename_at", ["before_selection", "before_receipt"])
async def test_display_name_is_current_but_rename_does_not_replay_drained_output(receipt_owner, rename_at):
    h = receipt_owner
    rid = await h.reserve()
    h.complete(rid, "@<bot:main> finished the check.")
    if rename_at == "before_selection":
        with BotService() as bots:
            bots.update_bot("main", display_name="New partner")
    await h.answer()
    assert h.speech == [f'{"New partner" if rename_at == "before_selection" else "Vibey"} finished the check.']
    if rename_at == "before_receipt":
        with BotService() as bots:
            bots.update_bot("main", display_name="New partner")
    await h.drain()
    await h.open()
    _, response = await h.answer()
    assert response.get("outcome") == "silent" and h.speech == [], (response, h.speech)


async def test_durable_owner_rebuild_recovers_only_unheard_prose(receipt_owner):
    from storage.db import dispose_cached_sqlite_engines

    h = receipt_owner
    rid = await h.reserve()
    h.complete(rid, "The count is 42.")
    with h.engine.begin() as conn:
        link = messages_service.append(conn, scope_id=None, session_id="ses_main", platform="avibe",
            author="agent", source="agent", message_type="result", text="https://example.org/report",
            content={"kind": "result"}, metadata={"turn_id": deliveries.get_delivery(conn, h.states[rid]["delivery_id"])["turn_id"]})
    before = h.counts()
    await h.answer()
    assert h.speech == ["The count is 42."]
    old = h.conversation
    await h.owner.playback(h.peer, old.id, old.envelope.request_id, old.envelope.segments, phase="started")
    dispose_cached_sqlite_engines()
    h.engine = get_cached_sqlite_engine()
    h.launch = replace(h.launch, launch_id="new-launch")
    h.owner = DeviceSessions(h.controller, h, h.wakes)
    h.controller.device_sessions = h.owner
    await h.open()
    with pytest.raises(ValueError, match="device_session_unavailable"):
        await h.owner.playback(h.peer, old.id, old.envelope.request_id, old.envelope.segments)
    await h.answer()
    assert h.speech == ["The count is 42."]
    await h.drain()
    await h.open()
    await h.answer()
    assert not h.speech and h.counts() == before
    with h.engine.begin() as conn:
        conn.execute(messages.update().where(messages.c.id == link["id"]).values(content_text="New details."))
    await h.answer()
    assert h.speech == ["New details."]
    await h.drain()


async def test_expired_window_scan_stays_read_only_and_off_loop(receipt_owner, monkeypatch):
    import threading
    import time
    from sqlalchemy import event
    from storage import device_pending
    from datetime import datetime, timedelta, timezone

    h = receipt_owner
    for _ in range(128):
        rid = await h.reserve()
        h.complete(rid, "Old result.")
    monkeypatch.setattr(device_pending, "utc_now", lambda: datetime.now(timezone.utc) + timedelta(days=1))
    engine = get_cached_sqlite_engine(read_only=True)
    queries = []
    loop_thread = threading.get_ident()

    def observe(conn, cursor, sql, params, ctx, many):
        assert threading.get_ident() != loop_thread
        queries.append(sql)

    event.listen(engine, "before_cursor_execute", observe)
    try:
        start = time.monotonic()
        assert not await h.owner.recovery_results(h.peer, h.conversation)
        elapsed = time.monotonic() - start
    finally:
        event.remove(engine, "before_cursor_execute", observe)
    assert sum("SELECT session_turns.terminal_at" in sql for sql in queries) == 128
    assert not any("FROM messages INDEXED" in sql or sql.startswith(("INSERT", "UPDATE", "DELETE")) for sql in queries)
    print(f"Expired window: {len(queries)} statements, {elapsed * 1000:.1f} ms")


@pytest.mark.parametrize("during_retry", ["release", "exhaust", "deadline", "unpair", "replace"])
async def test_real_drain_writer_contention_retries_only_current_receipt(receipt_owner, monkeypatch, during_retry):
    import threading
    import time
    from core.handlers import device_session

    h = receipt_owner
    rid = await h.reserve()
    row = h.complete(rid, "A completed result.")
    await h.answer()
    old = h.conversation
    envelope = old.envelope
    await h.owner.playback(h.peer, old.id, envelope.request_id, envelope.segments, phase="started")
    # A real second SQLite connection conflicts at BEGIN IMMEDIATE. Pause in
    # the retry gap, after both the Store lock and the attempted connection left.
    loop = asyncio.get_running_loop()
    busy = asyncio.Event()
    resume = threading.Event()
    offset = 0
    attempts = []

    def pause(seconds):
        attempts.append(seconds)
        loop.call_soon_threadsafe(busy.set)
        assert resume.wait(5)

    monkeypatch.setattr(device_session, "time", SimpleNamespace(
        time=lambda: time.time() + offset, monotonic=lambda: time.monotonic() + offset,
        monotonic_ns=time.monotonic_ns, sleep=pause))
    blocker = h.engine.connect()
    blocker.exec_driver_sql("BEGIN IMMEDIATE")
    deadline = time.time() + 1.5 if during_retry == "deadline" else None
    drain = asyncio.create_task(h.owner.playback(h.peer, old.id, envelope.request_id, envelope.segments, **({"deadline": deadline} if deadline is not None else {})))
    waiting = asyncio.create_task(busy.wait())
    try:
        done, _ = await asyncio.wait({drain, waiting}, timeout=4, return_when=asyncio.FIRST_COMPLETED)
        if drain in done:
            await drain  # The previous head raises actual SQLITE_BUSY here.
        assert waiting in done and not drain.done()
        if during_retry == "exhaust":
            offset = device_session.WRITE_RETRY_SECONDS + 1
        elif during_retry == "deadline":
            offset = 1.6
        elif during_retry == "unpair":
            await asyncio.to_thread(h.store.unpair, old.binding.binding_id)
        elif during_retry == "replace":
            await h.open()
            await h.answer()
            newer_envelope = h.conversation.envelope
        if during_retry == "release":
            blocker.rollback()
        resume.set()
        if during_retry == "release":
            await asyncio.wait_for(drain, 4)
        else:
            reason = "deadline_expired" if during_retry == "deadline" else "device_session_(busy|unavailable)"
            with pytest.raises(ValueError, match=reason):
                await asyncio.wait_for(drain, 4)
    finally:
        resume.set()
        blocker.rollback()
        blocker.close()
        waiting.cancel()
        await asyncio.gather(drain, waiting, return_exceptions=True)
    assert attempts and old.envelope is None
    if during_retry == "release":
        assert list(h.pending_entries[rid]["settled"]) == [row["id"]]
        assert len(attempts) == 1
    else:
        assert h.pending_entries[rid]["settled"] == {}
    if during_retry == "replace":
        assert h.owner.conversations == {h.conversation.id: h.conversation}
        assert h.conversation.envelope is newer_envelope
        assert h.speech == ["A completed result."]


async def test_drain_write_failure_releases_only_attempted_envelope(receipt_owner, monkeypatch):
    from storage import device_pending
    from sqlalchemy.exc import OperationalError

    h = receipt_owner
    rid = await h.reserve()
    h.complete(rid, "Still waiting.")
    await h.answer()
    attempts = []

    def fail(*args):
        attempts.append(True)
        raise OperationalError("INSERT", (), RuntimeError("fixture write failure"))

    with monkeypatch.context() as patch:
        patch.setattr(device_pending, "_save", fail)
        with pytest.raises(OperationalError):
            await h.drain()
    assert attempts == [True] and h.pending_entries[rid]["settled"] == {}
    assert h.conversation.envelope is None
    await h.answer()
    assert h.speech == ["Still waiting."]
    await h.drain()
    assert h.pending_entries[rid]["settled"]


async def test_open_read_failure_preserves_old_owner(receipt_owner, monkeypatch):
    h = receipt_owner
    old = h.conversation

    def fail(*args):
        raise ValueError("fixture presentation failure")

    with monkeypatch.context() as patch:
        patch.setattr(h.owner, "_display_name", fail)
        with pytest.raises(ValueError, match="fixture presentation failure"):
            await h.open()
    assert not old.closed and h.owner.conversations == {old.id: old}
    await h.answer("hello")
    await h.drain()


async def test_cancelled_open_before_publication_keeps_old_owner(receipt_owner, monkeypatch):
    import threading
    from contextlib import contextmanager

    h = receipt_owner
    old = h.conversation
    entered, exited = asyncio.Event(), asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    original = h.owner._display_name
    bound = h.owner._bound

    def blocked(*args):
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(5)
        return original(*args)

    @contextmanager
    def observe(*args, **kwargs):
        try:
            with bound(*args, **kwargs) as value:
                yield value
        finally:
            if kwargs.get("binding_id"):
                loop.call_soon_threadsafe(exited.set)

    monkeypatch.setattr(h.owner, "_display_name", blocked)
    monkeypatch.setattr(h.owner, "_bound", observe)
    opening = asyncio.create_task(h.open())
    try:
        await asyncio.wait_for(entered.wait(), 4)
        opening.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(opening, 4)
        assert not old.closed and h.owner.conversations == {old.id: old}
    finally:
        release.set()
        await asyncio.gather(opening, return_exceptions=True)
        await asyncio.wait_for(exited.wait(), 4)
    assert not old.closed and h.owner.conversations == {old.id: old}


@pytest.mark.parametrize("replace_before_cancel", [False, True])
async def test_cancelled_open_after_publication_revokes_only_its_candidate(receipt_owner, monkeypatch, replace_before_cancel):
    import threading
    from contextlib import contextmanager

    h = receipt_owner
    old = h.conversation
    published, exited = asyncio.Event(), asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    bound = h.owner._bound
    first = True

    @contextmanager
    def pause_after_publish(*args, **kwargs):
        nonlocal first
        with bound(*args, **kwargs) as value:
            yield value
        if first and kwargs.get("binding_id"):
            first = False
            loop.call_soon_threadsafe(published.set)
            try:
                assert release.wait(5)
            finally:
                loop.call_soon_threadsafe(exited.set)

    monkeypatch.setattr(h.owner, "_bound", pause_after_publish)
    opening = asyncio.create_task(h.open())
    try:
        await asyncio.wait_for(published.wait(), 4)
        [candidate] = h.owner.conversations.values()
        assert old.closed and candidate is not old
        newer = await h.open() if replace_before_cancel else None
        opening.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(opening, 4)
        assert candidate.closed
        assert h.owner.conversations == ({newer.id: newer} if newer else {})
    finally:
        release.set()
        await asyncio.gather(opening, return_exceptions=True)
        await asyncio.wait_for(exited.wait(), 4)


async def test_cross_launch_exact_retry_confirms_only_original_handoff(receipt_owner):
    h = receipt_owner
    prior = await h.reserve("Earlier request")
    h.complete(prior, "Earlier result.")
    rid = await h.reserve("Original question")
    before = h.counts()
    h.launch = replace(h.launch, launch_id="another-launch")
    await h.open()
    await h.answer("Original question", rid=rid)
    assert h.speech == ["I'll ask Vibey to handle it."]
    await h.drain()
    assert h.counts() == before and not h.pending_entries[prior]["settled"]
    h.complete(rid, "Original result.")
    completed = h.counts()
    _, response = await h.answer("Original question", rid=rid)
    assert response["outcome"] == "silent" and not h.speech
    assert h.counts() == completed
    assert not h.pending_entries[rid]["settled"] and not h.pending_entries[prior]["settled"]


async def test_optional_write_that_rolls_back_real_outer_transaction_cannot_acknowledge_work(receipt_owner):
    from sqlalchemy.exc import SQLAlchemyError

    h = receipt_owner
    before = h.counts()
    # Disposable fixture only: SQLite itself aborts the complete transaction,
    # rather than merely refusing a statement inside the optional savepoint.
    with h.engine.begin() as conn:
        conn.exec_driver_sql(f"""CREATE TRIGGER fail_pending_fixture BEFORE INSERT ON state_meta
            WHEN NEW.key = '{voice_hardware_setting.PENDING_KEY}'
            BEGIN SELECT RAISE(ROLLBACK, 'fixture outer rollback'); END""")
    try:
        with pytest.raises(SQLAlchemyError):
            await h.answer("Original question")
        assert h.counts() == before and not h.pending_entries
        assert not h.dispatches and not h.speech and h.conversation.envelope is None
    finally:
        with h.engine.begin() as conn:
            conn.exec_driver_sql("DROP TRIGGER fail_pending_fixture")


@pytest.mark.parametrize("already_expired", [False, True])
async def test_matching_drain_deadline_limits_admission_not_an_acquired_receipt_write(receipt_owner, monkeypatch, already_expired):
    import hashlib
    import time
    from core.handlers import device_session
    from storage import device_pending

    h = receipt_owner
    rid = await h.reserve()
    body = "A completed result."
    row = h.complete(rid, body)
    await h.answer()
    conversation = h.conversation
    envelope = conversation.envelope
    await h.owner.playback(h.peer, conversation.id, envelope.request_id, envelope.segments, phase="started")
    assert not h.pending_entries[rid]["settled"]
    wall, monotonic = time.time(), time.monotonic()
    deadline = wall + 1.5
    offset = 3 if already_expired else 0
    written = []
    actual_settle = device_pending.settle

    def finish_after_deadline(conn, *args, **kwargs):
        nonlocal offset
        assert wall + offset < deadline
        assert actual_settle(conn, *args, **kwargs)
        # This observes the real SQLite mutation inside the still-open writer.
        raw = conn.scalar(select(state_meta.c.value_json).where(state_meta.c.key == voice_hardware_setting.PENDING_KEY))
        written.append(json.loads(raw)["requests"][rid]["settled"])
        offset = 3
        assert wall + offset > deadline
        return True

    monkeypatch.setattr(device_session, "time", SimpleNamespace(
        time=lambda: wall + offset, monotonic=lambda: monotonic + offset,
        monotonic_ns=time.monotonic_ns, sleep=time.sleep))
    monkeypatch.setattr(device_pending, "settle", finish_after_deadline)
    if already_expired:
        with pytest.raises(ValueError, match="deadline_expired"):
            await h.owner.playback(h.peer, conversation.id, envelope.request_id, envelope.segments, deadline=deadline)
        assert not written and not h.pending_entries[rid]["settled"]
    else:
        await h.owner.playback(h.peer, conversation.id, envelope.request_id, envelope.segments, deadline=deadline)
        expected = {row["id"]: hashlib.sha256(body.encode()).hexdigest()}
        assert written == [expected] and h.pending_entries[rid]["settled"] == expected
    assert conversation.envelope is None


async def test_failed_audio_limit_write_retries_without_resynthesizing(receipt_owner):
    from sqlalchemy import event
    from sqlalchemy.exc import OperationalError

    h = receipt_owner
    original = await h.reserve()
    h.complete(original, "Original result.")
    later = await h.reserve()
    h.complete(later, "Shorter result.")
    rid, _ = await h.answer()
    envelope = h.conversation.envelope
    writer = get_cached_sqlite_engine(synchronous_full=True)

    def fail_window_write(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("INSERT INTO state_meta") and voice_hardware_setting.PENDING_KEY in parameters:
            return "INSERT INTO test_no_such_window_table DEFAULT VALUES", ()
        return statement, parameters

    event.listen(writer, "before_cursor_execute", fail_window_write, retval=True)
    try:
        with pytest.raises(OperationalError, match="no such table"):
            await h.owner.playback_unavailable(h.peer, h.conversation.id, rid, envelope.segments, "audio_too_long")
    finally:
        event.remove(writer, "before_cursor_execute", fail_window_write)
    assert h.conversation.envelope is None
    assert set(h.pending_entries[original]) == {"delivery", "settled"}
    await h.answer()
    assert h.speech == ["Shorter result."]
    async with asyncio.timeout(3):
        while "audio_too_long" not in h.pending_entries[original]:
            await asyncio.sleep(.01)
    assert not h.pending_entries[original]["settled"]


async def test_audio_limit_report_cannot_clear_a_replaced_envelope_in_writer(receipt_owner, monkeypatch):
    h = receipt_owner
    original = await h.reserve()
    h.complete(original, "Original result.")
    rid, _ = await h.answer()
    envelope = h.conversation.envelope
    replacement = replace(envelope, request_id=str(uuid4()))
    bound = h.owner._bound

    @contextmanager
    def replace_during_writer(*args, **kwargs):
        with bound(*args, **kwargs) as snapshot:
            if kwargs.get("write"):
                assert envelope.phase == "withheld" and h.conversation.envelope is envelope
                assert kwargs.get("conversation") is None
                h.conversation.envelope = replacement
            yield snapshot

    monkeypatch.setattr(h.owner, "_bound", replace_during_writer)
    await h.owner.playback_unavailable(h.peer, h.conversation.id, rid, envelope.segments, "audio_too_long")
    assert h.conversation.envelope is replacement
    assert h.pending_entries[original]["audio_too_long"] == envelope.result.rendered_revision
    assert not h.pending_entries[original]["settled"]


async def test_display_name_change_is_a_new_rendering_after_audio_limit(receipt_owner):
    h = receipt_owner
    original = await h.reserve()
    h.complete(original, "@<bot:main> finished the check.")
    rid, _ = await h.answer()
    envelope = h.conversation.envelope
    assert h.speech == ["Vibey finished the check."]
    await h.owner.playback_unavailable(h.peer, h.conversation.id, rid, envelope.segments, "audio_too_long")
    assert h.pending_entries[original]["audio_too_long"] == envelope.result.rendered_revision
    assert not h.pending_entries[original]["settled"]
    with BotService() as bots:
        bots.update_bot("main", display_name="New partner")
    await h.answer()
    assert h.conversation.envelope.result.rendered_revision != envelope.result.rendered_revision
    assert h.speech == ["New partner finished the check."]
