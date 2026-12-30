"""The end of a Turn, for a Session that is no partner: the very same scenes, in its own chat, by its own id."""
import asyncio

import pytest

from storage import topic_list_setting, turn_speech
from tests import test_closing_slip as scenes
from tests.test_closing_slip import (  # noqa: F401
    slip, test_a_fault_of_ours_beside_the_line_is_no_failure_of_the_turn, test_a_restart_after_the_work_was_done_ends_the_turn,
    test_a_slip_beside_a_command_is_no_step_and_is_not_lost, test_his_message_beside_the_line_is_new_work,
    test_killed_at_any_write_nothing_is_lost_and_nothing_counts_twice, test_what_becomes_of_that_one_request_is_no_failure,
    test_who_asked_and_was_told_nothing_is_asked_about_once,
)
from tests.test_vibey_agent import _SCOPES, _insert_session, engine, published, session, speech_partner  # noqa: F401

SID = "sesordinary01"


@pytest.fixture(autouse=True)
def an_ordinary_session(engine, speech_partner, monkeypatch):  # noqa: F811
    with engine.begin() as conn:
        _insert_session(conn, SID, _SCOPES["avibe"])
        topic_list_setting.update_settings(conn, {"enabled": True})
        turn_speech.set_every_session(conn, True)
    monkeypatch.setattr(scenes, "SID", SID)


@pytest.mark.parametrize("kind,actor,joins", [("cli", None, False), ("agent", "sesk8m4q2p7x", True)])
async def test_who_waits_for_the_final_message_gets_a_turn_of_its_own(engine, tmp_path, kind, actor, joins):  # noqa: F811
    """A script on the command line has no address. In a Turn that shows no final message its answer would be lost."""
    from core.agent_core.ai.provider import Done
    from core.services.agent_steering import ActiveSteerTarget, SteerOutcome, SteerRequest
    from tests.agent_core.fakes import assistant
    from tests.test_vibey_agent import _Harness, _turn

    held = scenes._Held(Done(assistant("")))
    harness = _Harness(engine, tmp_path, "avibe", [held, [Done(assistant(""))]], session_id=SID)
    request = harness.request("Look around", **scenes.ASKED)
    running = asyncio.create_task(harness.agent.handle_message(request))
    await asyncio.wait_for(held.begun.wait(), 10)
    turn, native = _turn(request.context), harness.controller.started[0]
    delivery, attempt = harness.open_steer("How many are there?", turn, native, author="harness")
    with engine.begin() as conn:
        conn.exec_driver_sql("INSERT INTO agent_runs (id, run_type, status, session_id, delivery_id, source_kind, source_actor, created_at, updated_at, metadata_json) "
                             "VALUES ('run_asks', 'agent_run', 'queued', ?, ?, ?, ?, 'now', 'now', '{}')", (SID, delivery, kind, actor))
    receipt = await harness.agent.steer_active_turn(
        SteerRequest(SID, turn, native, "How many are there?", attempt_id=attempt), ActiveSteerTarget("runtime", turn, request.context, request, harness.agent))
    assert receipt.outcome is (SteerOutcome.ACCEPTED if joins else SteerOutcome.REFUSED)
    if joins:
        harness.accept_steer(delivery, attempt, turn)
    held.go.set()
    await asyncio.wait_for(running, 20)
    if not joins:
        # Refused it waits in the queue, and the Turn it then begins answers as today.
        with engine.connect() as conn:
            assert turn_speech.snapshot(conn, SID, "vibey", delivery_ids=[delivery]) == "{}"
            assert "speaks_by_send" in turn_speech.snapshot(conn, SID, "vibey", delivery_ids=["another"])
