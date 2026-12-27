"""HFR-514: the quota input must take its callers through the real return paths.

A person-only outage test cannot detect that a Run was already failed by the
output writer, or that an informational callback silently answered the pair.
"""
import asyncio
import json

import pytest
from sqlalchemy import select, update

from core.session_turns import SessionTurnManager
from storage import message_deliveries as store, quota_continuations as quota
from storage.models import agent_runs, messages
from tests.test_delegation_safety_net import _accept, _notices, _pair, _send, _turn_reply, harness  # noqa: F401
from tests.test_quota_continuation import _claim, _evidence
from tests.test_session_delivery_fsm import _Controller, _context


@pytest.fixture
def callers(harness):
    h = harness
    h.gate = SessionTurnManager(_Controller(), build_context=_context)
    h.gate._engine = h.engine
    h.gate.controller.scheduled_task_service = h.service
    h.bg = h.requests.sqlite_backend
    return h


def dispatch(h, sender="sesA", sync=False, **metadata):
    return _send(h, sender=sender, callback_session_id=sender, callback_active=not sync,
                 metadata={"callback_mode": "failure", **metadata})


def cut(h, turn, **facts):
    return h.gate._terminalize_durable_turn(
        turn, "failed", settled_by="terminal_result", evidence_kind="terminal_result",
        evidence={**_evidence(backend="vibey", **facts), "settles_run": True, "result_text": "first failure",
                  "output_provenance": {"turn_id": turn, "turn_failure_notification": {"failure_id": turn}}},
    )


def events(h, event):
    with h.engine.connect() as conn:
        return list(conn.execute(select(agent_runs).where(agent_runs.c.source_actor.like(f"quota-{event}:%"))
                                 .order_by(agent_runs.c.session_id)).mappings())


def claim(h):
    observations, _ = h.gate.scan_runtime_delivery_recovery(limit=50, occupied=frozenset())
    seen = next(item for item in observations if item.session_id == "sesB")
    trial = _claim(h.gate, seen)
    assert trial and not _claim(h.gate, seen)
    return trial


def accept(h, trial):
    with h.engine.begin() as conn:
        turn = store.get_turn(conn, trial)
        assert store.bind_native_start(conn, trial, expected_version=turn["version"], runtime_key=trial,
                                       runtime_turn_id=trial, native_turn_id=trial)
        return store.materialize_start_acceptance(conn, turn_id=trial, evidence={})


def finish(h, trial, status="succeeded", reply="successor reply"):
    if reply:
        _turn_reply(h, trial, reply)
    ids = []
    with h.engine.begin() as conn:
        ids = store.accepted_agent_run_ids_for_turn(conn, trial)
        store.terminalize_turn(conn, trial, outcome="completed" if status == "succeeded" else "failed",
                               settled_by="terminal_result", evidence_kind="terminal_result",
                               evidence={"settles_run": True, "result_text": reply})
    # Recovery must settle from this Turn even if the original dispatcher died.
    h.gate._reconcile_terminal_agent_runs()
    h.gate._reconcile_terminal_agent_runs()
    assert [h.requests.get_run(rid)["status"] for rid in ids] == [status] * len(ids)


def test_only_the_waiting_sender_gets_the_quota_successor(callers):
    h = callers
    first = dispatch(h)
    cut(h, _accept(h, first, finish=False))
    other = dispatch(h, "sesC")
    failed = _accept(h, other, finish=False)
    finish(h, failed, "failed", "other failure")
    assert h.requests.get_run(first.id)["wait_state"] == "waiting_for_quota"
    trial = claim(h)
    accept(h, trial)
    with h.engine.connect() as conn:
        assert store.accepted_agent_run_ids_for_turn(conn, failed) == [other.id]
        assert store.accepted_agent_run_ids_for_turn(conn, trial) == [first.id]
        text = store.get_turn(conn, trial)["dispatch_text"]
        assert text.startswith("Your earlier Turn was cut at ")
        assert "#<sesA>" in text and "sesC" not in text and "other failure" not in text
    finish(h, trial)
    assert [h.requests.get_run(rid)["result_text"] for rid in (first.id, other.id)] == ["successor reply", "other failure"]
    assert [r.session_id for r in events(h, "waiting")] == ["sesA"]
    assert not events(h, "stopped")
    assert h.lane._notify(_pair(h)) and not h.lane._notify(_pair(h))
    receipt, = _notices(h)
    assert receipt["session_id"] == "sesA" and receipt["prompt"].endswith("successor reply")
    assert "other failure" not in receipt["prompt"]


@pytest.mark.parametrize("kind", ["scheduled", "letter"])
def test_completed_automation_does_not_answer_a_joined_question(callers, kind):
    from core.scheduled_tasks_models import TaskExecutionRequest
    from tests.test_delegation_safety_net import _person_input, _start_turn

    h = callers
    for tid in ("work", "question"):
        with h.engine.begin() as conn:
            _start_turn(conn, tid, [_person_input(conn, platform="avibe", delivery_id="msg_" + tid)])
        cut(h, tid, source_label=tid, model_output_possible=tid == "work")
    if kind == "scheduled":
        other = TaskExecutionRequest(id="fire", request_type="scheduled", session_key="avibe::project::sesB",
                                     session_policy="existing", session_id="sesB", agent_backend="vibey",
                                     source_kind="scheduler", prompt="scheduled report")
        h.requests.enqueue(other)
        provenance = {other.id: {"platform_specific": {"task_trigger_kind": "scheduled", "task_execution_id": other.id}}}
    else:
        other = dispatch(h)
        provenance = None
    finish(h, _accept(h, other, finish=False, provenance=provenance), reply="a different answer")
    trial = claim(h)
    with h.engine.connect() as conn:
        note = store.get_turn(conn, trial)["dispatch_text"]
        assert "the quota of work ran out" in note
        assert "Messages that came after it were cut too and are not answered yet." in note
        assert "<silent>" not in note


@pytest.mark.parametrize("kind,marked", [("cli", False), ("agent", True)])
def test_who_reads_the_final_message_still_gets_one_after_the_quota(callers, kind, marked):
    """A script has no address: its work goes on in a Turn that shows its final message, and is told nothing else."""
    from storage import topic_list_setting, turn_speech

    h = callers
    with h.engine.begin() as conn:
        topic_list_setting.update_settings(conn, {"enabled": True})
        turn_speech.set_every_session(conn, True)
    asked = dispatch(h, sync=True)
    if kind == "cli":
        with h.engine.begin() as conn:
            conn.execute(update(agent_runs).where(agent_runs.c.id == asked.id).values(source_kind="cli", source_actor=None))
    cut(h, _accept(h, asked, finish=False))
    trial = claim(h)
    with h.engine.connect() as conn:
        assert turn_speech.marked(conn, trial) is marked
        note = store.get_turn(conn, trial)["dispatch_text"]
    assert ("send nothing" in note) is marked and ("output only `<silent>reason</silent>`" in note) is not marked, note
    accept(h, trial)
    finish(h, trial)
    if not marked:
        assert h.requests.get_run(asked.id)["result_text"] == "successor reply"


def test_silent_quota_success_does_not_quote_an_intervening_answer(callers):
    h = callers
    run = dispatch(h)
    cut(h, _accept(h, run, finish=False))
    other = dispatch(h, "sesC")
    finish(h, _accept(h, other, finish=False), reply="a different answer")
    trial = claim(h)
    accept(h, trial)
    finish(h, trial, reply="")
    assert not h.requests.get_run(run.id)["result_text"] and not events(h, "stopped")
    assert h.lane._notify(_pair(h))
    receipt, = _notices(h)
    assert receipt["session_id"] == "sesA" and receipt["prompt"].endswith("]")
    assert "a different answer" not in receipt["prompt"]


def test_failed_wait_leader_lookup_preserves_the_run(callers, caplog):
    from sqlalchemy import event

    h = callers
    run = dispatch(h)
    cut(h, _accept(h, run, finish=False))
    before = h.requests.get_run(run.id)
    assert before.pop("wait_state") == "waiting_for_quota"

    def fail(conn, cursor, sql, args, *rest):
        if "message_deliveries.dedupe_key =" in sql and "quota:" in args:
            raise RuntimeError("private view failure")

    event.listen(h.bg.engine, "before_cursor_execute", fail)
    try:
        assert h.requests.get_run(run.id) == before
    finally:
        event.remove(h.bg.engine, "before_cursor_execute", fail)
    assert caplog.text.count("Quota wait view unavailable") == 1 and "private view failure" not in caplog.text
    assert h.requests.get_run(run.id)["wait_state"] == "waiting_for_quota"


def test_one_claim_one_message_two_live_runs_and_one_outcome_each(callers):
    h = callers
    first, second = dispatch(h), dispatch(h, "sesC")
    ids = [first.id, second.id]
    turn = _accept(h, first, second, finish=False)
    provenance = {"turn_id": turn, "quota_candidate": True, "turn_failure_notification": {"failure_id": turn}}
    assert not h.bg.record_turn_run_outputs(ids, output_id="terminal", text="cut", terminal_status="failed", provenance=provenance)
    cut(h, turn, reset_at="2099-01-01T00:00:00Z")
    cut(h, turn)
    waiting = events(h, "waiting")
    assert [notice.session_id for notice in waiting] == ["sesA", "sesC"]
    for notice, rid in zip(waiting, ids, strict=True):
        assert "the quota of Fixture ran out" in notice.prompt and ", expected " in notice.prompt
        assert notice.prompt.endswith(f"To end it instead: `vibe runs cancel {rid}`.")
        assert h.requests.get_run(rid)["wait_state"] == "waiting_for_quota"
        _accept(h, h.requests.claim(notice.id))
        assert _pair(h, sender=notice.session_id)["state"] == "open"
        assert not _pair(h, sender="sesB", recipient=notice.session_id)
    from vibe import cli

    page = h.bg.list_runs_page(page_request=None)
    live = {item["id"]: cli._cli_run_result_payload(h.requests, item, brief=True).get("wait_state")
            for item in page.items if item["id"] in ids}
    assert live == dict.fromkeys(ids, "waiting_for_quota")
    with h.engine.connect() as conn:
        assert not store.list_queued(conn, "sesB")
        assert not store.claimable_fifo_head(conn, "sesB")
        held = quota.pending(conn, "sesB")
        assert not store.retire_queued_with_run(conn, "sesB", held["id"])
        assert len(store.outage_holds(conn, ("vibey", "fixture-model"))) == 1
    trial = claim(h)
    with h.engine.connect() as conn:
        rows = store.initial_deliveries_for_turn(conn, trial)
        assert len(rows) == 2 and not rows[1]["dispatch_text"]
        assert all(h.gate._has_resolvable_delivery_input(conn, row) for row in rows)
        text = store.get_turn(conn, trial)["dispatch_text"]
        assert text.count("is still waiting") == 2 and "Please work" not in text
    h.gate._terminalize_durable_turn(trial, "not_written", settled_by="pre_write_failure", evidence_kind="fixture")
    trial = claim(h)
    accepted = accept(h, trial)
    assert all(not h.requests.get_run(rid).get("wait_state") for rid in ids)
    assert len(accepted) == 2 and accepted[0]["message_id"] == accepted[1]["message_id"]
    with h.engine.connect() as conn:
        assert store.accepted_agent_run_ids_for_turn(conn, trial) == ids
        shown = conn.scalar(select(messages.c.content_text).where(messages.c.id == accepted[0]["message_id"]))
        # An accepted input is real context, not yet proof of visible progress.
        assert shown is None
        assert store.execution_delivery_payload(conn, accepted[0])["text"] == "Continued by itself"
    cut(h, trial)
    successor = claim(h)
    accept(h, successor)
    assert not h.bg.record_turn_run_outputs(ids, output_id="late", text="cut", terminal_status="failed", provenance=provenance)
    assert len(events(h, "waiting")) == 2
    _accept(h, _send(h, sender="sesB", recipient="sesA", metadata={"no_reply": True}))
    finish(h, successor)
    assert _pair(h)["state"] == "answered"
    assert h.lane._notify(_pair(h, sender="sesC"))
    assert len(_notices(h)) == 1 and _notices(h)[0]["prompt"].endswith("successor reply")
    assert not h.lane._notify(_pair(h, sender="sesC"))
    assert all(h.requests.get_run(rid)["result_text"] == "successor reply" for rid in ids)


def cancel_as(h, run_id, caller, code="run_canceled_without_live_stop"):
    from types import SimpleNamespace
    from vibe.cli_data_runs import _runs_cancel

    invocation = SimpleNamespace(stores=SimpleNamespace(request_store=h.requests, session_turns=h.gate),
                                 caller_env={"AVIBE_SESSION_ID": caller} if caller else {})
    command = _runs_cancel(SimpleNamespace(run_id=run_id), invocation)
    # A live Run returns the owner call; a settled one returns its payload.
    result = asyncio.run(command()) if callable(command) else command
    assert result["cancel_code"] == code, result
    assert result["run"]["status"] == "canceled"
    return result["run"]["result_text"]


def stopped(by):
    return f"#<sesB> was stopped{by} while it waited for quota and will not continue. What it wrote before the cut at "


def control(h, trial, origin):
    with h.engine.begin() as conn:
        turn = store.get_turn(conn, trial)
        assert store.cas_turn(conn, trial, expected_version=turn["version"], expected_states=(turn["state"],), values={
            "control_state": "pending", "control_mode": "stop_only", "control_attempt_id": "atm_stop",
            "control_receipt_json": json.dumps({"origin": origin} if origin else {}),
        })


ME, PERSON = " by you", " by the person"
# Callers sesA (first Run) and sesC (second Run). Each path: the stored line,
# the line the cancelling command returns (None: no command), and each caller's
# return. Only an actor the stop recorded is named; "you" only for that Session.
ACTORS = {
    "store": ("", None, {"sesA": ""}),
    "session": ("", None, {"sesA": "", "sesC": ""}),
    "claimed_session": ("", None, {"sesA": "", "sesC": ""}),
    "person": (PERSON, None, {"sesA": PERSON, "sesC": PERSON}),
    "claimed_person": (PERSON, None, {"sesA": PERSON, "sesC": PERSON}),
    "claimed_control": (PERSON, None, {"sesA": PERSON, "sesC": PERSON}),
    "owner": (" by #<sesC>", ME, {"sesA": " by #<sesC>"}),
    "claimed": (" by #<sesC>", ME, {"sesA": " by #<sesC>"}),
    "other": (" by #<sesX>", ME, {"sesA": " by #<sesX>", "sesC": " by #<sesX>"}),
    "caller": (" by #<sesA>", ME, {"sesA": ME, "sesC": " by #<sesA>"}),
    # A Session ID that spells the person marker is still just a Session.
    "spoof": (" by #<person_stop>", ME, {"sesA": " by #<person_stop>", "sesC": " by #<person_stop>"}),
    # A later person Stop does not own a stop another control already holds,
    "claimed_late_person": ("", None, {"sesA": "", "sesC": ""}),
    # and a later Run cancel does not take over a person's pending Stop.
    "claimed_fence": (PERSON, PERSON, {"sesA": PERSON}),
}
CANCELLER = {"owner": "sesC", "claimed": "sesC", "claimed_fence": "sesC", "other": "sesX", "caller": "sesA",
             "spoof": "person_stop"}


@pytest.mark.parametrize("path", list(ACTORS))
def test_cancel_any_member_stops_the_whole_wait_and_suppresses_stale_notices(callers, path, monkeypatch):
    from core import inbox_events
    from storage import messages_service

    h = callers
    first, second = dispatch(h), dispatch(h, "sesC")
    turn = _accept(h, first, second, finish=False)
    # All cancellation entry points must clear the linked ending after commit.
    # Person-only cancellation does not go through either Run writer.
    with h.engine.begin() as conn:
        notice = messages_service.append(
            conn, session_id="sesB", scope_id=None, platform="avibe", author="agent", source="agent",
            message_type="notify", text="original failure", metadata={
                "event": "backend_failure", "turn_id": turn, "failure_id": turn,
            },
        )
    updates = []
    monkeypatch.setattr(inbox_events.bus, "publish", lambda event, row: updates.append(row) if event == "message.updated" else None)
    cut(h, turn)
    assert any(row["id"] == notice["id"] and row["content"].get("quota_continuation") for row in updates)
    updates.clear()
    notices = events(h, "waiting")
    member_id = h.requests.get_run(second.id)["delivery_id"]
    assert len(notices) == 2 and all("expected" not in notice.prompt for notice in notices)
    assert all(_pair(h, sender=notice.session_id)["state"] == "open" for notice in notices)
    trial = claim(h) if path.startswith("claimed") else None
    stored, inline, returns = ACTORS[path]
    if path in {"claimed_late_person", "claimed_fence"}:
        control(h, trial, "person_stop" if path == "claimed_fence" else None)
    if path == "claimed_control":
        # A live prewrite Stop: the person's Stop control is on the Turn when the
        # runtime's cancellation settles it (the #6024 record, not a guess).
        control(h, trial, "person_stop")
        assert h.gate._terminalize_durable_turn(
            trial, "not_written", settled_by="stopped", evidence_kind="user_stop_before_native_write",
            evidence={"reason": "prewrite_canceled"}, retire_unwritten_attempt_outcome="canceled",
        )["changed"]
    elif path == "store":
        assert h.requests.cancel_run(second.id, suppress_callback=True)
    elif path in CANCELLER:
        assert cancel_as(h, second.id, CANCELLER[path]).startswith(stopped(inline))
    else:
        assert asyncio.run(h.gate.cancel("sesB", person_stop=path.endswith("person")))["ok"]
    assert not quota.cancel_queued(h.engine, "sesB")
    if path == "store":
        # Run cancellation retires the action, not the outage's first-alert receipt.
        from storage import quota_episode

        with h.engine.connect() as conn:
            assert quota_episode._read(conn, "sesB")["first"] == notice["id"]
    assert [row["content"].get("quota_continuation") for row in updates if row["id"] == notice["id"]] == [None]
    for request, notice in zip((first, second), notices, strict=True):
        assert not h.requests.claim(notice.id)
        saved = h.requests.get_run(request.id)
        assert saved["status"] == "canceled" and saved["result_text"].startswith(stopped(stored))
        pair = _pair(h, sender=notice.session_id)
        assert pair["state"] == "answered" and not h.lane._notify(pair)
    # A sender who canceled got the outcome inline; other callers get one return each.
    sent = {row.session_id: row.prompt for row in events(h, "stopped")}
    assert sent.keys() == returns.keys()
    assert all(prompt.startswith(stopped(returns[caller])) for caller, prompt in sent.items())
    assert not h.requests.list_pending_callbacks()
    with h.engine.connect() as conn:
        assert store.get_delivery(conn, member_id)["state"] == "retired"
        assert not quota.pending(conn, "sesB") and not store.outage_holds(conn, ("vibey", "fixture-model"))
        assert not store.claimable_fifo_head(conn, "sesB")


@pytest.mark.parametrize("claimed", [False, True])
def test_wait_stop_rolls_back_the_group_before_a_second_stop(callers, claimed):
    h = callers
    first, second = dispatch(h), dispatch(h, "sesC")
    cut(h, _accept(h, first, second, finish=False))
    trial = claim(h) if claimed else None
    with h.engine.begin() as conn:
        owner = quota.pending(conn, "sesB")
        # Fail after both Delivery retirements and at least one caller outcome.
        conn.exec_driver_sql("CREATE TRIGGER fail_stop AFTER UPDATE ON agent_runs "
                             "WHEN NEW.status='canceled' AND NEW.id='" + second.id + "' "
                             "BEGIN SELECT RAISE(ABORT, 'caller fault'); END")
    if claimed:
        from sqlalchemy.exc import IntegrityError
        with pytest.raises(IntegrityError, match="caller fault"):
            asyncio.run(h.gate.cancel("sesB", person_stop=True))
    else:
        failure = asyncio.run(h.gate.cancel("sesB", person_stop=True))
        assert not failure["ok"] and failure["code"] == "stop_failed"
    with h.engine.begin() as conn:
        assert quota.pending(conn, "sesB")["id"] == owner["id"]
        if claimed:
            assert store.get_turn(conn, trial)["state"] == "starting"
        for rid in (first.id, second.id):
            row = h.requests.get_run(rid)
            assert row["status"] != "canceled"
            assert store.get_delivery(conn, row["delivery_id"])["state"] == ("claimed" if claimed else "queued")
        conn.exec_driver_sql("DROP TRIGGER fail_stop")
    assert not events(h, "stopped")
    assert asyncio.run(h.gate.cancel("sesB", person_stop=True))["ok"]
    assert not asyncio.run(h.gate.cancel("sesB", person_stop=True))["ok"]
    assert sorted(row.session_id for row in events(h, "stopped")) == ["sesA", "sesC"]
    with h.engine.connect() as conn:
        assert not quota.pending(conn, "sesB")


def test_only_the_session_that_stopped_it_reads_you(callers):
    h = callers
    first, second = dispatch(h), dispatch(h, "sesC")
    cut(h, _accept(h, first, second, finish=False))
    assert cancel_as(h, second.id, "sesC").startswith(stopped(ME))
    # A repeat stops nothing; each reader sees the stored actor, and "you" only
    # for the Session the record names.
    repeat = "cancel_request_recorded_only"
    assert cancel_as(h, second.id, "sesA", repeat).startswith(stopped(" by #<sesC>"))
    assert cancel_as(h, second.id, None, repeat).startswith(stopped(" by #<sesC>"))
    assert cancel_as(h, second.id, "sesC", repeat).startswith(stopped(ME))


@pytest.mark.parametrize("read", ["sync", "detach"])
def test_a_sync_caller_that_stopped_the_wait_reads_you(callers, read):
    from vibe.cli_agent import _wait_for_run_result

    h = callers
    first, second = dispatch(h, sync=True), dispatch(h, "sesC")
    cut(h, _accept(h, first, second, finish=False))
    assert cancel_as(h, second.id, "sesA").startswith(stopped(ME))
    # sesA's own synchronous Run was stopped by sesA: its waiter or its detached
    # return says "you"; the stored record and sesC's return name sesA.
    assert h.requests.get_run(first.id)["result_text"].startswith(stopped(" by #<sesA>"))
    if read == "sync":
        result = asyncio.run(_wait_for_run_result(h.requests, first.id, wait_timeout=1))
        assert result["result_text"].startswith(stopped(ME))
    else:
        h.requests.mark_callback_pending(first.id)
        for callback in h.requests.list_pending_callbacks():
            assert asyncio.run(h.service._process_run_callback(callback))
    sent = {row.session_id: row.prompt for row in events(h, "stopped")}
    expected = {"sesC": " by #<sesA>", **({"sesA": ME} if read == "detach" else {})}
    assert sent.keys() == expected.keys()
    assert all(sent[caller].startswith(stopped(by)) for caller, by in expected.items())


@pytest.mark.parametrize("terminal_member", [True, False])
def test_reconcile_terminal_participant_retires_exact_group_without_replacing_failure(callers, terminal_member):
    # The scheduler reconciles a refused terminal stamp without calling cancel.
    # A member-only retirement would leave the other caller waiting forever.
    h = callers
    first, second = dispatch(h), dispatch(h, "sesC")
    cut(h, _accept(h, first, second, finish=False))
    failed, other = (second, first) if terminal_member else (first, second)
    assert h.bg.settle_run_terminal(failed.id, terminal_status="failed", error="definition changed") == "failed"
    result = asyncio.run(h.gate.reconcile_terminal_run_delivery(failed.id, session_id="sesB"))
    assert result == {"changed": True, "state": "retired"}
    assert not asyncio.run(h.gate.reconcile_terminal_run_delivery(failed.id, session_id="sesB"))["changed"]
    with h.engine.connect() as conn:
        assert not quota.pending(conn, "sesB")
        for rid in (first.id, second.id):
            assert store.get_delivery(conn, h.requests.get_run(rid)["delivery_id"])["state"] == "retired"
    assert h.requests.get_run(failed.id)["status"] == "failed"
    assert h.requests.get_run(other.id)["status"] == "canceled"
    assert [row["id"] for row in h.requests.list_pending_callbacks()] == [failed.id]
    assert [row.session_id for row in events(h, "stopped")] == [other.source_actor]


@pytest.mark.parametrize("path", ["claim", "stop", "orphan", "archive"])
def test_incomplete_group_cannot_stall_other_sessions_or_stop(callers, path, caplog):
    h = callers
    first, second = dispatch(h), dispatch(h, "sesC")
    cut(h, _accept(h, first, second, finish=False))
    member_id = h.requests.get_run(second.id)["delivery_id"]
    with h.engine.begin() as conn:
        leader = quota.pending(conn, "sesB")["id"]
        if path == "archive":
            # Exercise member-first order regardless of SQLite's default traversal.
            conn.exec_driver_sql("PRAGMA reverse_unordered_selects=ON")
            try:
                assert store.retire_for_archive(conn, "sesB")["delivery_ids"] == [leader]
            finally:
                conn.exec_driver_sql("PRAGMA reverse_unordered_selects=OFF")
        elif path == "orphan":
            # Without its Run, a linked member must never start independently.
            conn.execute(agent_runs.delete().where(agent_runs.c.id == second.id))
        else:
            # Reproduce the durable shape left by the old single-row reconciler.
            assert store.retire_not_written(conn, "sesB", member_id, reason="terminal_run_before_native_write")
    if path == "stop":
        assert asyncio.run(h.gate.cancel("sesB"))["ok"]
    elif path in {"claim", "orphan"}:
        healthy = _send(h, sender="sesA", recipient="sesD", callback_session_id="sesA", callback_active=True)
        cut(h, _accept(h, healthy, finish=False))
        observations, _ = h.gate.scan_runtime_delivery_recovery(limit=50, occupied=frozenset())
        seen = {item.session_id: item for item in observations}
        assert not _claim(h.gate, seen["sesB"])
        assert _claim(h.gate, seen["sesD"])
    if path != "archive":
        assert "lost quota participant" in caplog.text
    with h.engine.connect() as conn:
        assert not quota.pending(conn, "sesB")
        assert all(store.get_delivery(conn, did)["state"] == "retired" for did in (leader, member_id))
    surviving = [first] if path == "orphan" else [first, second]
    assert all(h.requests.get_run(run.id)["status"] == "canceled" for run in surviving)
    assert [row.session_id for row in events(h, "stopped")] == [run.source_actor for run in surviving]


@pytest.mark.parametrize("mode", ["sync", "detach", "failure", "no_reply"])
def test_terminal_waiter_or_detached_return_but_not_both(callers, mode):
    h = callers
    run = dispatch(h, sync=mode in {"sync", "detach"}, no_reply=mode == "no_reply")
    cut(h, _accept(h, run, finish=False))
    assert len(events(h, "waiting")) == (0 if mode == "no_reply" else 1)
    if mode == "detach":
        h.requests.mark_callback_pending(run.id)
    trial = claim(h)
    accept(h, trial)
    finish(h, trial, "failed" if mode == "failure" else "succeeded")
    if mode == "sync":
        h.requests.record_sync_return(run.id)
        assert _pair(h)["state"] == "answered"
    if mode == "no_reply":
        assert not _pair(h)
    for callback in h.requests.list_pending_callbacks():
        assert asyncio.run(h.service._process_run_callback(callback))
    if mode == "failure":
        callback_id = h.requests.get_run(run.id)["callback_run_id"]
        assert callback_id
        _accept(h, h.requests.claim(callback_id))
        assert _pair(h)["state"] == "answered"
    if mode != "no_reply":
        assert h.lane._notify(_pair(h)) == (mode == "detach")
    assert len(_notices(h)) == (1 if mode == "detach" else 0)
    assert not h.requests.list_pending_callbacks()


@pytest.mark.parametrize("fault", ["before", "after", "transferred", "terminal", "sent", "authority"])
def test_no_wait_for_terminal_or_failed_reservation(callers, monkeypatch, fault):
    from storage import quota_callers

    h = callers
    run = dispatch(h, **({"resource_user_context": {"origin": "sender"}} if fault == "authority" else {}))
    provenance = {run.id: {"platform_specific": {"task_trigger_kind": "agent_run", "task_execution_id": run.id,
                    "source_kind": "agent", "source_actor": "sesA",
                    "message_metadata": {"resource_user_context": {"origin": "different"}}}}} if fault == "authority" else None
    turn = _accept(h, run, finish=False, provenance=provenance)
    if fault == "sent":
        with h.engine.begin() as conn:
            conn.execute(update(agent_runs).where(agent_runs.c.id == run.id).values(callback_status="sent"))
    elif fault == "terminal":
        h.bg.record_turn_run_outputs([run.id], output_id="terminal", text="failed", terminal_status="failed",
                                     provenance={"turn_id": turn})
    elif fault == "transferred":
        transfer = quota_callers.transfer

        def crash_after_transfer(*args):
            transfer(*args)
            raise RuntimeError("crash after ownership change")

        monkeypatch.setattr(quota_callers, "transfer", crash_after_transfer)
    elif fault != "authority":
        notify = quota_callers._notify

        def crash(*args):
            if fault == "after":
                notify(*args)
            raise RuntimeError("notification fault")

        monkeypatch.setattr(quota_callers, "_notify", crash)
    if fault == "terminal":
        with h.engine.begin() as conn:
            store.terminalize_turn(conn, turn, outcome="failed", settled_by="terminal_result", evidence_kind="terminal_result",
                                   evidence={**_evidence(backend="vibey"), "output_provenance": {
                                       "unprocessed_model_route_failure": True, "outage_route": ["vibey", "fixture-model"],
                                   }})
            assert not store.outage_holds(conn, ("vibey", "fixture-model"))
            assert not store.list_queued(conn, "sesB")
    else:
        cut(h, turn)
    assert h.requests.get_run(run.id)["status"] == "failed"
    assert not events(h, "waiting") and len(h.requests.list_pending_callbacks()) == (0 if fault == "sent" else 1)
    with h.engine.connect() as conn:
        assert store.get_turn(conn, turn)["terminal_outcome"] == "failed" and not quota.pending(conn, "sesB")
        assert store.accepted_agent_run_ids_for_turn(conn, turn) == [run.id]


@pytest.mark.parametrize("kind", ["terminal_result", "terminal_reconciliation"])
async def test_async_reservation_rollback_settles_before_completion(callers, monkeypatch, kind):
    """Neither async tail may leave a deferred failure to the stale-Run sweep."""
    from storage import quota_callers

    h = callers
    run = dispatch(h)
    turn = _accept(h, run, finish=False)

    def crash(*args):
        raise RuntimeError("notification fault")

    monkeypatch.setattr(quota_callers, "_notify", crash)
    result = await h.gate._terminalize_durable_turn_async(
        turn, "failed", settled_by="terminal_result", evidence_kind=kind,
        evidence={**_evidence(backend="vibey"), "settles_run": True, "result_text": "first failure",
                  "output_provenance": {"turn_id": turn}},
    )
    if result.get("completion_pending"):
        await asyncio.wait_for(h.gate._join_terminal_cleanup(turn), 5)
    assert h.requests.get_run(run.id)["status"] == "failed"
    assert [item["id"] for item in h.requests.list_pending_callbacks()] == [run.id]
    assert not events(h, "waiting")


@pytest.mark.parametrize("kind", ["watch", "scheduled"])
@pytest.mark.parametrize("outcome", ["failed", "succeeded", "silent", "canceled", "external_stop", "self"])
def test_automatic_fire_uses_original_failure_owner_or_result_destination(callers, kind, outcome):
    from core.scheduled_tasks_models import TaskExecutionRequest
    from storage.background import snapshot_task_failure_owner

    h = callers
    policy = "existing" if outcome == "self" else "create_per_run"
    metadata = {"created_by": {"caller": {"session_id": "sesA"}}}
    if kind == "scheduled":
        metadata["task_failure_owner"] = snapshot_task_failure_owner(metadata, "sesB", policy, "fire")
    fire = TaskExecutionRequest(id="fire", request_type=kind, session_key="avibe::project::sesB", session_policy=policy,
                                session_id="sesB", agent_backend="vibey", source_kind="scheduler", prompt="one event",
                                metadata=metadata, deliver_key="avibe::channel::sesC")
    h.requests.enqueue(fire)
    cut(h, _accept(h, fire, finish=False))
    notices = events(h, "waiting")
    assert [row.session_id for row in notices] == ([] if outcome == "self" else ["sesA"])
    if notices:
        assert notices[0].prompt.endswith("It continues by itself when its route is available again.\n"
                                          "To end it instead: `vibe runs cancel fire`.")
    if outcome == "external_stop":
        assert h.requests.cancel_run(fire.id)
        assert [row.session_id for row in events(h, "stopped")] == ["sesA"]
        return
    if outcome == "canceled":
        assert cancel_as(h, fire.id, "sesA").startswith(stopped(" by you"))
        assert not events(h, "stopped") and not h.requests.claim(notices[0].id)
        with h.engine.connect() as conn:
            assert not quota.pending(conn, "sesB") and not store.outage_holds(conn, ("vibey", "fixture-model"))
        return
    if outcome == "succeeded":
        other = dispatch(h, "sesC")
        finish(h, _accept(h, other, finish=False), "failed", "other failure")
    trial = claim(h)
    accept(h, trial)
    if outcome == "silent":
        finish(h, trial, reply="")
        assert not h.requests.get_run(fire.id)["result_text"]
        assert not h.bg.owed_failure_notice(fire.id) and not events(h, "stopped")
        return
    finish(h, trial, "failed" if outcome == "self" else outcome)
    if outcome == "succeeded":
        assert h.requests.get_run(other.id)["result_text"] == "other failure"
        assert not events(h, "stopped")
    saved = h.requests.get_run(fire.id)
    assert saved["deliver_key"] == "avibe::channel::sesC"
    assert saved["result_text"] == "successor reply"
    if outcome != "succeeded":
        assert h.service._definition_failure_owner(saved)[0] == ("sesB" if outcome == "self" else "sesA")
        assert h.bg.owed_failure_notice(fire.id)["state"] == "pending"
    else:
        assert not h.bg.owed_failure_notice(fire.id)


async def test_dispatcher_does_not_report_failure_while_terminal_cas_is_still_pending(callers):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from core.handlers.model_hub.provenance import QuotaCutFacts
    from core.message_output import terminal_turn_output
    from tests.test_harness_failure_visibility import _live_turn_dispatcher

    h = callers
    request = dispatch(h)
    turn = _accept(h, request, finish=False)
    controller, dispatcher, _ = _live_turn_dispatcher()
    controller.session_turns = Mock()
    controller.session_turns._sqlite_engine.return_value = h.engine
    controller.session_turns.accepted_agent_run_ids_for_turn.return_value = [request.id]
    facts = QuotaCutFacts(**_evidence(backend="vibey", reset_at=None)["quota_cut"])
    controller.model_hub_turn_gateway = SimpleNamespace(correlation=SimpleNamespace(quota_cut_facts=lambda *a, **k: facts))
    context = _context("sesB")
    context.platform_specific.update(turn_token=turn, agent_backend="vibey", task_execution_id=request.id,
                                     task_trigger_kind="agent_run", suppress_delivery=True)
    await dispatcher.emit_agent_message(context, "result", "quota failure", is_error=True, output=terminal_turn_output())
    evidence = controller.session_turns.on_terminal_result.call_args.kwargs["terminal_evidence"]
    assert "fallback_run_id" not in evidence["output_provenance"].get("turn_failure_notification", {})
    assert h.requests.get_run(request.id)["status"] == "running" and not h.requests.list_pending_callbacks()
    h.gate._terminalize_durable_turn(turn, "failed", settled_by="terminal_result", evidence_kind="terminal_result", evidence=evidence)
    assert len(events(h, "waiting")) == 1 and not h.bg.owed_failure_notice(request.id)


@pytest.mark.parametrize("outcome", ["ack", "detach"])
def test_stop_during_sync_wait_has_one_terminal_reader(callers, outcome):
    h = callers
    run = dispatch(h, sync=True)
    cut(h, _accept(h, run, finish=False))
    # Stop came from outside the waiting caller (no inline cancel response).
    assert h.requests.cancel_run(run.id)
    saved = h.requests.get_run(run.id)
    assert "was stopped while it waited" in saved["result_text"]
    assert not events(h, "stopped")
    if outcome == "ack":
        h.requests.record_sync_return(run.id)
        # A stale detach handoff after the terminal read must not duplicate it.
        h.requests.mark_callback_pending(run.id, deliver_result=True)
    else:
        h.requests.mark_callback_pending(run.id)
    for callback in h.requests.list_pending_callbacks():
        assert asyncio.run(h.service._process_run_callback(callback))
    assert [row.prompt for row in events(h, "stopped")] == ([saved["result_text"]] if outcome == "detach" else [])
