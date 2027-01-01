"""What a Turn has worked on goes on as "go on", whatever fails next and however often. Its text is never sent whole again."""
import asyncio
from itertools import product

import pytest

from storage import message_deliveries as store
from storage.carry_members import RenderedInput
from storage.agent_transcript import SQLiteTranscriptStore
from tests.test_agent_transcript import _user
from tests.test_carry_continuation import FACT, claim, fail
from tests.test_delegation_safety_net import _accept, _turn_reply, harness  # noqa: F401
from tests.test_quota_callers import accept, callers, cut, dispatch, finish, claim as held_claim  # noqa: F401

ROUTE = ["vibey", "fixture-model"]


def outage(h, turn):
    """The provider is out: the Hub reports that nothing came of this Turn."""
    with h.engine.begin() as conn:
        store.terminalize_turn(conn, turn, outcome="failed", settled_by="terminal_result", evidence_kind="terminal_result", evidence={
            "output_provenance": {"error_kind": "server", "unprocessed_model_route_failure": True, "outage_route": ROUTE},
            "settles_run": True})


ENDS = {"error": fail, "outage": outage, "quota": cut}
TOLD = {("outage", "error"), ("quota", "error"), ("quota", "outage")}


def worked_on(h, kinds):
    """One Turn read these inputs, did something, and then failed."""
    requests = [dispatch(h, sender) for sender in ("sesA", "sesC")[:len(kinds)]]
    spec = {r.id: {"platform_specific": {"task_trigger_kind": kind, "task_execution_id": r.id}} for r, kind in zip(requests, kinds)}
    turn = _accept(h, *requests, finish=False, provenance=spec)
    transcript = SQLiteTranscriptStore(h.engine)
    with h.engine.connect() as conn:
        [read] = {row["message_id"] for row in store.initial_deliveries_for_turn(conn, turn)}
        text = store.get_turn(conn, turn)["dispatch_text"]
    assert text.count("Please work on this") == len(kinds)
    asyncio.run(transcript.consume_input("sesB", read, RenderedInput(_user(text).content)))
    _turn_reply(h, turn, "the work is done")
    fail(h, turn)
    return requests, read


def next_turn(h, before):
    with h.engine.begin() as conn:
        if before == "error" and (turn := claim(h, conn)):
            return turn
        if before == "error":  # Three errors in a row park it, until something new is said.
            store.release_parked_inputs(conn, "sesB", turn_id="external")
            return claim(h, conn)
    return held_claim(h)


@pytest.mark.parametrize("kinds", [("agent_run",), ("watch",), ("scheduled",), ("agent_run", "agent_run")], ids="+".join)
@pytest.mark.parametrize("later", [
    *[(one,) for one in ENDS], *product(ENDS, repeat=2), ("outage",) * 6, ("error",) * 6, ("error", "error", "outage", "outage", "quota", "quota"),
], ids="-".join)
def test_work_that_was_begun_is_never_sent_whole_again(callers, kinds, later):  # noqa: F811
    h = callers
    requests, read = worked_on(h, kinds)
    transcript, before, said = SQLiteTranscriptStore(h.engine), "error", []
    before_that = None
    for end in (*later, None):
        if (before_that, before) in TOLD:
            # A trial that fails otherwise, or a wait that fails again, is given up: its sender is told, and nothing is sent.
            h.gate._reconcile_terminal_agent_runs()
            with h.engine.connect() as conn:
                assert not store.list_queued(conn, "sesB")
            assert {h.requests.get_run(r.id)["status"] for r in requests} == {"failed"}
            return
        turn = next_turn(h, before)
        with h.engine.connect() as conn:
            row = store.get_turn(conn, turn)
        said.append(row["dispatch_text"])
        assert "Please work" not in row["dispatch_text"], (before, said)
        assert row["dispatch_text"] == FACT or row["initial_delivery_id"].startswith("~quota_")
        group = accept(h, turn)
        asyncio.run(transcript.consume_input("sesB", group[0]["message_id"], _user(row["dispatch_text"])))
        if end is None:
            finish(h, turn)
        else:
            ENDS[end](h, turn)
        before_that, before = before, end
    assert [h.requests.get_run(r.id)["status"] for r in requests] == ["succeeded"] * len(requests)
    inputs = [r.row_id for r in asyncio.run(transcript.load_for_run("sesB")).entries if r.kind == "input"]
    assert inputs[0] == read and inputs.count(read) == 1  # The request stands once, and where it stood.


@pytest.mark.parametrize("outages", [1, 3])
@pytest.mark.parametrize("fails", [False, True])
def test_what_never_reached_a_model_goes_whole_and_once(callers, outages, fails):  # noqa: F811
    h = callers
    request = dispatch(h)
    outage(h, _accept(h, request, finish=False))
    for left in reversed(range(outages)):
        turn = held_claim(h)
        with h.engine.connect() as conn:
            assert store.get_turn(conn, turn)["dispatch_text"] == request.prompt
        accept(h, turn)
        if left:
            outage(h, turn)
    if fails:  # It has worked on it now. Its sender is told, and it does not go again.
        _turn_reply(h, turn, "half of it is done")
        fail(h, turn)
        h.gate._reconcile_terminal_agent_runs()
    else:
        finish(h, turn)
    with h.engine.connect() as conn:
        assert not store.list_queued(conn, "sesB")
    assert h.requests.get_run(request.id)["status"] == ("failed" if fails else "succeeded")


def test_a_request_called_off_late_in_a_long_outage_is_no_longer_read(callers):  # noqa: F811
    from storage.models import agent_runs

    h = callers
    [request], read = worked_on(h, ("watch",))
    transcript, before = SQLiteTranscriptStore(h.engine), "error"
    for _ in range(6):
        turn = next_turn(h, before)
        group = accept(h, turn)
        asyncio.run(transcript.consume_input("sesB", group[0]["message_id"], _user(FACT)))
        outage(h, turn)
        before = "outage"
    inputs = lambda: [r.row_id for r in asyncio.run(transcript.load_for_run("sesB")).entries if r.kind == "input"]  # noqa: E731
    assert read in inputs()
    with h.engine.begin() as conn:
        conn.execute(agent_runs.update().where(agent_runs.c.id == request.id).values(cancel_requested=1))
        [waiting] = store.list_queued(conn, "sesB")
        assert store.retire_for_run_cancellation(conn, "sesB", waiting["id"], stopped_by="session:sesA")
    assert read not in inputs()


def test_a_restart_during_the_trial_sends_nothing_whole(callers):  # noqa: F811
    from core.session_turns import SessionTurnManager
    from tests.test_session_delivery_fsm import _Controller, _context

    h, sent = callers, []
    worked_on(h, ("watch",))
    turn = next_turn(h, "error")
    accept(h, turn)
    outage(h, turn)
    begun = held_claim(h)  # And then the service went.

    async def capture(_session, _context_value, text, **_kwargs):
        sent.append(text)

    h.gate = SessionTurnManager(_Controller(), build_context=_context)
    h.gate._engine = h.engine
    h.gate.controller.scheduled_task_service = h.service
    h.gate._active_identity = lambda *_: None
    h.gate._run = capture
    asyncio.run(h.gate.recover_durable_delivery_state("sesB", service_restart=True))
    with h.engine.connect() as conn:  # Whoever takes it up again sends this.
        assert store.get_turn(conn, begun)["dispatch_text"] == FACT
    assert not any("Please work" in text for text in sent)
