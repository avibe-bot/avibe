"""Exercise actual SQLite outer loss, not just a Python exception inside a savepoint."""

import pytest
from sqlalchemy.exc import DBAPIError

from core import inbox_events, message_mirror
from storage import message_deliveries as store, messages_service
from tests.test_quota_continuation import _evidence
from tests.test_quota_episode import _accept, _manager, episode  # noqa: F401


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["ROLLBACK", "ABORT"])
@pytest.mark.parametrize("step", ["mirror", "promotion", "receipt", "reservation", "distance"])
async def test_transaction_loss_is_not_an_ordinary_optional_error(episode, monkeypatch, caplog, action, step):
    engine, asks = episode
    sid = "ses_project"
    gate = _manager(engine)
    context, tid = await _accept(gate, sid, "request")
    target, warning = {
        "mirror": ("UPDATE OF type ON messages WHEN NEW.type='quota_pending'", "Quota notice staging unavailable"),
        "promotion": ("UPDATE OF type ON messages WHEN NEW.type='notify'", "Could not promote quota notice"),
        "receipt": ("INSERT ON state_meta WHEN NEW.key GLOB 'quota_alert:*'", "Quota alert unavailable"),
        "reservation": ("INSERT ON message_deliveries WHEN NEW.id GLOB '~quota_*'", "Quota continuation reservation failed"),
        "distance": ("UPDATE ON state_meta WHEN NEW.key GLOB 'harness_outage_success:*' "
                     "AND json_extract(NEW.value_json,'$.quota_pace.minutes')=5", "Quota trial distance not recorded"),
    }[step]
    with engine.begin() as conn:
        conn.exec_driver_sql(f"CREATE TRIGGER fail_step BEFORE {target} BEGIN SELECT RAISE({action}, 'lost'); END")
    published, errors = [], []
    monkeypatch.setattr(inbox_events.bus, "publish", lambda name, row: published.append(name))
    caplog.clear()
    row = await message_mirror.persist_agent_message_async(
        context, "notify", "ordinary failure", metadata={"event": "backend_failure", "turn_id": tid,
                                                         "failure_id": f"turn:{tid}"},
        stage_quota=True, error_sink=errors,
    )
    if step == "mirror" and action == "ROLLBACK":
        assert row is None and errors and not published and not asks
        return
    assert row and not errors
    if step != "mirror":
        assert not asks and "message.new" not in published

    def settle():
        return gate._terminalize_durable_turn(tid, "failed", settled_by="result", evidence_kind="terminal_result",
                                               evidence=_evidence(backend="vibey"))

    if action == "ROLLBACK":
        with pytest.raises(DBAPIError):
            settle()
        assert not asks and "message.new" not in published and "message.updated" not in published
        with engine.connect() as conn:
            assert store.get_turn(conn, tid)["state"] == "active"
            assert not any(r["type"] == "notify" for r in messages_service.list_session_messages(
                conn, session_id=sid, types=messages_service.TRANSCRIPT_TYPES,
            )["messages"])
    else:
        assert settle()["changed"]
        assert caplog.text.count(warning) == 1
        payload, = asks
        assert (payload["message_id"] != row["id"]) == (step == "promotion")
        with engine.connect() as conn:
            assert store.get_turn(conn, tid)["state"] == "terminal"
            assert messages_service.get_message(conn, payload["message_id"])["type"] == "notify"
