"""DeviceSessions owner contracts over real pairing/admission/output storage.

Listener identity is explicitly a double here, never kernel-peer evidence. The
E2E test covers that boundary. Completed Turns below are storage fixtures, not
claims of Agent execution; projection and receipt ownership consume real rows.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
import os
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from config import paths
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
from storage.models import device_surface_requests, message_deliveries, messages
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
            row = messages_service.append(conn, scope_id=None, session_id="ses_main", platform="avibe",
                author="agent", source="agent", message_type="result", text=body, content={"kind": "result"},
                metadata={"turn_id": tid, **({"answer_to": parent} if addressed else {})})
            if outcome is not None:
                assert deliveries.terminalize_turn(conn, tid, outcome=outcome, settled_by="terminal_result",
                                                   evidence_kind="owner_fixture")["changed"]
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
    assert not h.owner.pending[h.conversation.binding][first].settled_outputs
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
    assert not h.owner.pending[h.conversation.binding][original].settled_outputs
    await h.owner.close(h.peer, h.conversation.id)
    await h.open()
    await h.answer()
    assert h.speech == ["Answer."]
    await h.drain()


async def test_audio_budget_with_optional_notice_keeps_the_answer_for_plain_recovery(receipt_owner):
    h = receipt_owner
    old = await h.reserve("Old")
    h.complete(old, "Old answer.")
    fresh = await h.reserve("Fresh")
    h.complete(fresh, "Fresh answer.")
    before = h.counts()
    with h.engine.connect() as conn:
        web_before = conn.execute(select(messages)).all()
    rid, _ = await h.answer("Fresh", rid=fresh)
    assert h.speech == ["Fresh answer.", "An earlier result is ready."]
    envelope = h.conversation.envelope
    await h.owner.playback_unavailable(h.peer, h.conversation.id, rid, envelope.segments, "audio_too_long")
    assert h.conversation.envelope is None
    assert not h.owner.pending[h.conversation.binding][old].settled_outputs
    assert not h.owner.pending[h.conversation.binding][fresh].settled_outputs
    assert not h.owner.pending[h.conversation.binding][fresh].unavailable_outputs

    # A real reconnect captures a new request ID. Empty captures recover the
    # oldest result first, without submitting work or appending a notice.
    await h.owner.close(h.peer, h.conversation.id)
    await h.open()
    old_capture, _ = await h.answer()
    assert old_capture not in {old, fresh}
    assert h.speech == ["Old answer."]
    await h.drain()
    assert old not in h.owner.pending[h.conversation.binding]
    fresh_capture, _ = await h.answer()
    assert fresh_capture not in {old, fresh, old_capture}
    assert h.speech == ["Fresh answer."]
    envelope = h.conversation.envelope
    await h.owner.playback(h.peer, h.conversation.id, fresh_capture, envelope.segments, phase="started")
    assert not h.owner.pending[h.conversation.binding][fresh].settled_outputs
    with pytest.raises(ValueError, match="device_playback_mismatch"):
        await h.owner.playback(h.peer, h.conversation.id, old_capture, envelope.segments)
    assert not h.owner.pending[h.conversation.binding][fresh].settled_outputs
    await h.drain()
    assert fresh not in h.owner.pending[h.conversation.binding]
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


@pytest.mark.parametrize(("body", "outcome", "expected"), [
    ("", "completed", "There is no spoken result. You can check the conversation in Avibe."),
    ("", "failed", "This request did not finish. You can check its status in Avibe."),
    ("", "canceled", "This request was cancelled. You can check its status in Avibe."),
    ("```python\nprint(1)\n```", "completed", "Your result is ready in Avibe."),
    *[(body, outcome, expected) for body in ("Short result.", "A" * 130 + ".")
      for outcome, expected in (
          ("failed", "This request did not finish. You can check its status in Avibe."),
          ("canceled", "This request was cancelled. You can check its status in Avibe."),
      )],
])
async def test_terminal_copy_depends_on_attributed_output_and_actual_outcome(receipt_owner, body, outcome, expected):
    h = receipt_owner
    rid = await h.reserve()
    h.complete(rid, body, outcome=outcome)
    before = h.counts()
    await h.answer("Original question", rid=rid)
    assert h.speech == [expected]
    assert h.conversation.envelope.source_request_id is None
    await h.drain()
    if outcome in {"failed", "canceled"}:
        await h.answer()
        assert not h.speech
        assert not h.owner.pending[h.conversation.binding][rid].settled_outputs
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
    state, page, _ = await h.owner.read(h.peer, h.conversation, rid)
    assert state["stream_request_id"] == old and page["outputs"][0]["output_id"] == row["id"]
    await h.answer("Update", rid=rid)
    expected = (
        h.owner._copy("sessionSteer") if outcome is None else
        h.owner._copy("sessionCancelled") if outcome == "canceled" else
        h.owner._copy("sessionNotFinished") if outcome == "failed" else
        body if body == "Update result." else
        h.owner._copy("sessionResultInWeb") if body else h.owner._copy("sessionNoSpokenResult")
    )
    assert h.speech == [expected]
    playable = outcome == "completed" and body == "Update result."
    assert h.conversation.envelope.source_request_id == (rid if playable else None)
    assert not h.owner.pending[h.conversation.binding][rid].settled_outputs
    await h.drain()
    assert (rid not in h.owner.pending[h.conversation.binding]) is playable
    assert not h.owner.pending[h.conversation.binding][old].settled_outputs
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
    assert not h.owner.pending[h.conversation.binding][rid].settled_outputs
    assert h.counts() == before


@pytest.mark.parametrize("outcome", ["failed", "canceled", None])
async def test_unfinished_or_failed_output_never_advertises_an_earlier_result(receipt_owner, outcome):
    h = receipt_owner
    old = await h.reserve("Old")
    if outcome is None:
        fresh = await h.reserve("Fresh")
        h.complete(fresh, "Old output.", steered_from=old, outcome=None)
        expected = h.owner._copy("sessionSteer")
    else:
        h.complete(old, "Old output.", outcome=outcome)
        fresh = await h.reserve("Fresh")
        h.complete(fresh, "Fresh result.")
        expected = "Fresh result."
    await h.answer("Fresh", rid=fresh)
    assert h.speech == [expected]
    assert not h.conversation.envelope.has_notice
    await h.drain()
    assert old in h.owner.pending[h.conversation.binding]
    assert not h.owner.pending[h.conversation.binding][old].settled_outputs


async def test_absolute_quick_reply_deadline_bounds_slow_reads_after_admission(receipt_owner, monkeypatch):
    """After real admission, a simulated 200ms reply window cancels a blocked read."""
    import time
    from core.handlers import device_session

    h = receipt_owner
    original_submit = h.owner.submit
    clock = SimpleNamespace(time=time.time, monotonic=time.monotonic, monotonic_ns=time.monotonic_ns)
    monkeypatch.setattr(device_session, "time", clock)
    admission_deadline = time.time() + 2
    async def submit(*args, **kwargs):
        state = await original_submit(*args, **kwargs)
        # Real admission gets its own allowance. Only afterward simulate the
        # end of capture's absolute reply budget: +4 - 3.6 - 0.2 margin = 0.2s.
        clock.time = lambda: admission_deadline + 3.6
        return state
    entered = asyncio.Event()
    cancelled = asyncio.Event()
    async def blocked_read(*args):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()
    monkeypatch.setattr(h.owner, "submit", submit)
    monkeypatch.setattr(h.owner, "read", blocked_read)
    # This covers admission plus the short window, but cannot pass if answer()
    # incorrectly waits its full four seconds after submission.
    await asyncio.wait_for(h.owner.answer(h.peer, h.conversation.id, str(uuid4()), "Question", h.emit,
                                         deadline=admission_deadline), 3)
    assert entered.is_set() and cancelled.is_set()
    assert h.speech == [h.owner._copy("sessionTransition", name=h.conversation.display_name)]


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
    await h.answer("Original question", rid=original)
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
    assert not h.owner.pending[h.conversation.binding][original].settled_outputs
    await h.drain()
    assert original not in h.owner.pending[h.conversation.binding]
    await h.open()
    _, response = await h.answer()
    assert response["outcome"] == "silent" and h.speech == []
    assert h.counts() == before  # Recovery neither submits an input nor duplicates a Web reply.


async def test_fresh_input_owns_its_envelope_before_an_older_completed_result(receipt_owner):
    h = receipt_owner
    old = await h.reserve("Old question")
    h.complete(old, "Old answer.")
    fresh = str(uuid4())
    answer = asyncio.create_task(h.answer("New question", rid=fresh))
    try:
        async with asyncio.timeout(3):
            while fresh not in h.owner.pending[h.conversation.binding]:
                await asyncio.sleep(.01)
            h.states[fresh], _, _ = await h.owner.read(h.peer, h.conversation, fresh)
            h.complete(fresh, "New answer.")
            await answer
    finally:
        answer.cancel()
        await asyncio.gather(answer, return_exceptions=True)
    assert h.speech == ["New answer.", "An earlier result is ready."] and h.conversation.envelope.source_request_id == fresh
    await h.drain()
    assert not h.owner.pending[h.conversation.binding][old].settled_outputs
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
    rid = str(uuid4())
    task = asyncio.create_task(h.answer(text, rid=rid))
    try:
        async with asyncio.timeout(3):
            while rid not in h.owner.pending[h.conversation.binding]:
                await asyncio.sleep(.01)
            h.states[rid], _, _ = await h.owner.read(h.peer, h.conversation, rid)
            h.complete(rid, "New answer.")
            await task
        assert h.speech == ["New answer."]
        assert h.conversation.envelope.source_request_id == rid
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_local_control_receipt_cannot_settle_a_pending_partner_result(receipt_owner):
    """A local confirmation consumes only its matching envelope, never older output."""
    h = receipt_owner
    original = await h.reserve()
    h.complete(original, "The earlier result.")
    pending = h.owner.pending[h.conversation.binding][original]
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
    assert not pending.settled_outputs and h.counts() == before
    await h.answer()
    assert h.speech == ["The earlier result."]
    assert h.conversation.envelope.source_request_id == original
    await h.drain()


async def test_optional_old_result_lookup_cannot_hold_a_ready_fresh_reply(receipt_owner, monkeypatch):
    h = receipt_owner
    old = await h.reserve("Old question")
    h.complete(old, "Old result.")
    fresh = await h.reserve("Fresh question")
    h.complete(fresh, "Fresh result.")
    read = h.owner.read
    cancelled = asyncio.Event()

    async def slow_old(peer, conversation, rid):
        if rid == old:
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        return await read(peer, conversation, rid)

    monkeypatch.setattr(h.owner, "read", slow_old)
    await asyncio.wait_for(h.answer("Fresh question", rid=fresh), 1)
    assert cancelled.is_set() and h.speech == ["Fresh result."]
    assert not h.owner.pending[h.conversation.binding][old].settled_outputs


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
async def test_changed_binding_or_launch_cannot_release_old_audio_or_notices(receipt_owner, change):
    h = receipt_owner
    rid = await h.reserve()
    h.complete(rid, "Old result must remain in Web.")
    await h.answer("Original question", rid=rid)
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
    assert h.counts() == before and len(h.owner.pending[h.conversation.binding]) == 1


async def test_full_replay_window_preserves_submission_web_and_inflight_receipt(receipt_owner, monkeypatch):
    h = receipt_owner
    monkeypatch.setattr("core.handlers.device_session.MAX_PENDING", 2)
    oldest = await h.reserve("Old long question")
    old_row = h.complete(oldest, "A" * 121 + ".")
    playing = await h.reserve("Question being played")
    h.complete(playing, "Playing result.")
    await h.answer()
    assert h.conversation.envelope.source_request_id == playing
    fresh = await h.reserve("New question despite full replay window")
    h.complete(fresh, "New result.")
    pending = h.owner.pending[h.conversation.binding]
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
    status, page, _ = await h.owner.read(h.peer, h.conversation, rid)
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
    assert rid in h.owner.pending[h.conversation.binding]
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
