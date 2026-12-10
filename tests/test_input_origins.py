import pytest

from core.input_admission import InputEnvelope, InputProvenance, InputSender, admit_input
from storage import input_origins, message_deliveries as deliveries
from storage.db import create_sqlite_engine
from storage.models import agent_runs, agent_sessions, metadata


def _session(conn, session_id):
    now = "2026-12-10T00:00:00+00:00"
    conn.execute(agent_sessions.insert().values(
        id=session_id, agent_backend="vibey", agent_variant="vibey", session_anchor=session_id,
        native_session_id="", status="active", metadata_json="{}",
        created_at=now, updated_at=now, last_active_at=now,
    ))


def _input(conn, session_id, delivery_id, *, here=None, history=None, harness=False):
    return admit_input(
        conn,
        InputEnvelope(
            session_id, None, InputSender("harness" if harness else "user"),
            "harness" if harness else "user",
            InputProvenance(
                source="harness" if harness else "failure_retry" if history else "web_composer",
                origin="harness" if harness else "user", here=here,
            ),
            dispatch_text="继续", text="继续",
            metadata={"input_device_id": "untrusted-device", "source_turn_id": "turn-b"},
        ),
        delivery_id=delivery_id, history=history,
    ).delivery


def _turn(conn, session_id, turn_id, *rows):
    return deliveries.claim_start_batch(
        conn, turn_id=turn_id, session_id=session_id, backend="vibey",
        deliveries=list(rows), dispatch_text="继续",
    )["turn"]


def _run(conn, session_id, run_id, row, *, parent=None):
    now = "2026-12-10T00:00:00+00:00"
    conn.execute(agent_runs.insert().values(
        id=run_id, run_type="agent_run", status="running", session_id=session_id,
        parent_run_id=parent, delivery_id=row["id"], created_at=now, updated_at=now, metadata_json="{}",
    ))


def test_turn_origin_follows_admitted_input_not_session_or_retry_click(tmp_path):
    """MESSAGE-DELIVERY-343: a later input cannot rewrite a Turn's original device."""
    engine = create_sqlite_engine(tmp_path / "state.sqlite")
    metadata.create_all(engine)
    with engine.begin() as conn:
        _session(conn, "a")
        first = _input(conn, "a", "delivery-a", here="device-a")
        root = _turn(conn, "a", "turn-a", first)
        # End the first Turn before a different device opens work in the same Session.
        deliveries.cas_turn(
            conn, root["id"], expected_version=root["version"], expected_states=("starting",),
            values={"state": "terminal", "terminal_at": "2026-12-10T00:00:01+00:00",
                    "terminal_outcome": "failed", "settled_by": "output"},
        )
        retry = _input(
            conn, "a", "retry", here="device-b",
            history={
                "kind": deliveries.FAILURE_RETRY_HISTORY_KIND, "source_turn_id": "turn-a",
                "delivery_ids": ["retry"],
            },
        )
        _turn(conn, "a", "turn-b", retry)
        _run(conn, "a", "retry-run", retry)
        expected = input_origins.InputOrigin("a", "turn-a", ("delivery-a",), "device-a")
        assert input_origins.for_turn(conn, "turn-b", session_id="a") == expected
        assert input_origins.for_run(conn, "retry-run", session_id="a") == expected
        assert input_origins.for_turn(conn, "turn-a", session_id="other") is None
        assert input_origins.for_run(conn, "retry-run", session_id="other") is None


def test_ambiguous_initial_batch_and_unrelated_harness_runs_have_no_here(tmp_path):
    """MESSAGE-DELIVERY-343: a device is never guessed from another input or Run."""
    engine = create_sqlite_engine(tmp_path / "state.sqlite")
    metadata.create_all(engine)
    with engine.begin() as conn:
        _session(conn, "a")
        first = _input(conn, "a", "delivery-a", here="device-a")
        second = _input(conn, "a", "delivery-b", here="device-b")
        legacy = _input(conn, "a", "delivery-legacy")
        harness = _input(conn, "a", "delivery-task", harness=True)
        _turn(conn, "a", "turn-a", first, second, legacy)
        _run(conn, "a", "run-a", first)
        _run(conn, "a", "run-task", harness, parent="run-a")
        assert input_origins.for_turn(conn, "turn-a", session_id="a") == input_origins.InputOrigin(
            "a", "turn-a", ("delivery-a", "delivery-b", "delivery-legacy"), None,
        )
        assert input_origins.for_run(conn, "run-a", session_id="a").here == "device-a"
        assert input_origins.for_run(conn, "run-task", session_id="a") == input_origins.InputOrigin(
            "a", None, ("delivery-task",), None,
        )


@pytest.mark.parametrize("second_device", ["device-a", "device-b"])
def test_unwritten_turn_origin_survives_detach_and_retained_input_retry(tmp_path, second_device):
    """MESSAGE-DELIVERY-343: exact historical start membership survives reassignment."""
    engine = create_sqlite_engine(tmp_path / "state.sqlite")
    metadata.create_all(engine)
    with engine.begin() as conn:
        _session(conn, "a")
        first = _input(conn, "a", "delivery-a", here="device-a")
        second = _input(conn, "a", "delivery-b", here=second_device)
        _turn(conn, "a", "unwritten", first, second)
        expected_device = "device-a" if second_device == "device-a" else None
        expected = input_origins.InputOrigin("a", "unwritten", (first["id"], second["id"]), expected_device)
        assert input_origins.for_turn(conn, "unwritten", session_id="a") == expected
        requeued = [
            deliveries.record_definitive_attempt(
                conn, row["id"], expected_version=row["version"],
                expected_states=("claimed",), outcome="not_written", next_state="queued",
            )
            for row in deliveries.initial_deliveries_for_turn(conn, "unwritten")
        ]
        assert deliveries.terminalize_turn(
            conn, "unwritten", outcome="not_written", settled_by="terminal_result",
            evidence_kind="definitive_prewrite_failure",
        )["changed"]
        assert not deliveries.initial_deliveries_for_turn(conn, "unwritten")
        assert input_origins.for_turn(conn, "unwritten", session_id="a") == expected
        unrelated = _input(conn, "a", "delivery-unrelated", here="unrelated-device")
        assert unrelated["id"] not in expected.delivery_ids
        _turn(conn, "a", "retry", *requeued)
        assert input_origins.for_turn(conn, "unwritten", session_id="a") == expected
        assert input_origins.for_turn(conn, "retry", session_id="a") == input_origins.InputOrigin(
            "a", "retry", expected.delivery_ids, expected_device,
        )


def test_run_origin_failure_does_not_abort_the_callers_transaction(tmp_path, monkeypatch):
    """MESSAGE-DELIVERY-343: failure to project a Run's device is optional."""
    engine = create_sqlite_engine(tmp_path / "state.sqlite")
    metadata.create_all(engine)
    with engine.begin() as conn:
        _session(conn, "a")
        row = _input(conn, "a", "delivery-a", here="device-a")
        _run(conn, "a", "run-a", row)

        def unavailable(_row):
            # Real SQLite read error, on the same connection as the caller.
            return conn.exec_driver_sql("SELECT missing_origin FROM state_meta").scalar()

        with monkeypatch.context() as fault:
            fault.setattr(deliveries, "delivery_input_device", unavailable)
            assert input_origins.for_run(conn, "run-a", session_id="a") is None
            _turn(conn, "a", "turn-a", row)
    with engine.connect() as conn:
        assert input_origins.for_run(conn, "run-a", session_id="a").here == "device-a"
        assert deliveries.get_turn(conn, "turn-a")["state"] == "starting"
