"""The shared projector and durable window retain news beyond wake audio."""
from dataclasses import replace
import hashlib

from sqlalchemy import select

from storage import device_pending as pending
from storage.models import messages
from tests.test_device_pending import projector, reserve, transaction, reopen
from tests.test_device_session_receipts import receipt_owner  # noqa: F401


def test_news_uses_real_complete_attributed_results_beyond_audio_budget(receipt_owner):
    h = receipt_owner
    expected = []
    for body, options, included, over in [
        ("One sentence.", {}, True, False),
        ("One. Two.", {}, True, False),
        ("One. Two. Three.", {}, True, True),
        ("A" * 121 + ".", {}, True, True),
        ("One. Missing ending", {}, False, False),
        ("https://example.org", {}, False, False),
        ("Private Web result.", {"mixed": True}, False, False),
        ("Failed.", {"outcome": "failed"}, False, False),
    ]:
        rid, _ = reserve(h)
        h.complete(rid, body, **options)
        if included:
            expected.append((rid, over))
    reopen(h)
    with transaction(h) as conn:
        wake = pending.awaiting_wake(conn, h.store, h.conversation.binding, projector(h))
        news = pending.awaiting_wake(conn, h.store, h.conversation.binding, projector(h), include_news=True)
        assert [(item.request_id, item.over_budget) for item in news] == expected
        assert [item.request_id for item in wake] == [rid for rid, over in expected if not over]
        long_result = news[-1]
        assert not long_result.parts
        envelope = pending.Envelope(long_result, "epoch", "notice", "play", "notice", ("s1",))
        assert not pending.settle(conn, h.store, h.conversation.binding, envelope, envelope,
                                  phase="drained")
        assert pending.current_result(conn, h.store, h.conversation.binding, long_result.request_id,
                                      projector(h)) == long_result
    assert not any(entry["settled"] for entry in h.pending_entries.values())


def test_offered_revision_and_malformed_committed_fact_are_revalidated(receipt_owner):
    h = receipt_owner
    rid, _ = reserve(h)
    row = h.complete(rid, "A valid result.")
    with transaction(h) as conn:
        selected = pending.current_result(conn, h.store, h.conversation.binding, rid, projector(h))
        assert selected.outputs == ((row["id"], hashlib.sha256(b"A valid result.").hexdigest()),)
    envelope = pending.Envelope(selected, "epoch", "notice", "play", "notice", ("s1",))
    with transaction(h) as conn:
        conn.execute(messages.update().where(messages.c.id == row["id"]).values(content_text="Edited."))
        current = pending.current_result(conn, h.store, h.conversation.binding, rid, projector(h))
        assert current != selected
        assert not pending.settle(conn, h.store, h.conversation.binding, envelope, envelope,
                                  phase="drained")
        original_json = conn.scalar(select(messages.c.content_json).where(messages.c.id == row["id"]))
        conn.execute(messages.update().where(messages.c.id == row["id"]).values(content_json="{bad"))
        assert not pending.awaiting_wake(conn, h.store, h.conversation.binding, projector(h), include_news=True)
        assert pending.current_result(conn, h.store, h.conversation.binding, rid, projector(h)) is None
        edited = replace(envelope, result=current)
        assert not pending.settle(conn, h.store, h.conversation.binding, edited, edited,
                                  phase="drained")
        conn.execute(messages.update().where(messages.c.id == row["id"]).values(content_json=original_json))
        assert pending.current_result(conn, h.store, h.conversation.binding, rid, projector(h)) == current
    assert not h.pending_entries[rid]["settled"]


def test_quiet_exception_uses_attested_original_admission_not_last_write(receipt_owner, monkeypatch):
    from datetime import datetime, timedelta, timezone
    import json
    from storage import message_deliveries as deliveries
    from storage.models import message_deliveries

    h = receipt_owner
    completed = datetime(2026, 12, 29, 23, tzinfo=timezone.utc)
    monkeypatch.setattr(pending, "utc_now", lambda: completed)
    for seconds, qualifies in [(15, True), (180, True), (180.001, False), (1800, False), (-1, False)]:
        admitted = completed - timedelta(seconds=seconds)
        monkeypatch.setattr(deliveries, "utc_now_iso", lambda: admitted.isoformat())
        monkeypatch.setattr(deliveries, "turn_now_iso", lambda: admitted.isoformat())
        rid, _ = reserve(h)
        monkeypatch.setattr(deliveries, "turn_now_iso", lambda: completed.isoformat())
        h.complete(rid, "Result.")
        with transaction(h) as conn:
            result = pending.current_result(conn, h.store, h.conversation.binding, rid, projector(h))
            assert result and result.recent_at(completed) is qualifies
            assert not result.recent_at(completed + timedelta(hours=6))
            if seconds != 15:
                continue
            original = deliveries.get_delivery(conn, result.delivery_id)
            history = json.loads(original["delivery_history_json"])
            # An ordinary later history event or updated_at must never reset
            # the original durable admission used by the exception.
            for invalid in [None, "bad", "2026-12-29T22:59:45"]:
                history["events"][0]["at"] = invalid
                conn.execute(message_deliveries.update().where(message_deliveries.c.id == result.delivery_id).values(
                    delivery_history_json=json.dumps(history), updated_at=completed.isoformat()))
                selected = pending.current_result(conn, h.store, h.conversation.binding, rid, projector(h))
                assert selected and not selected.recent_at(completed)
            history["events"][0]["at"] = admitted.isoformat()
            history["events"][0]["context"]["surface_request"]["origin"] = "another_surface"
            conn.execute(message_deliveries.update().where(message_deliveries.c.id == result.delivery_id).values(
                delivery_history_json=json.dumps(history)))
            assert pending.current_result(conn, h.store, h.conversation.binding, rid, projector(h)) is None
