"""Stop on a Turn that outlived its Avibe: the Turn owner, Agent service, dispatcher and database are real."""

import asyncio
import json
from types import SimpleNamespace

from sqlalchemy import select, update

from core.agent_output import TurnEnd, TurnOutcome, emit_output
from core.message_output import terminal_output_for
from modules.agents.base import AgentRequest
from storage import message_deliveries as deliveries
from storage.models import agent_sessions, messages
from tests.test_model_hub_needs_person_launch import _Chat
from tests.test_model_hub_vibey_consumer import _vibey_service
from tests.test_opencode_v2_recovery_f3_f6 import _claim_start, _human_message
from tests.test_vibey_agent import SESSION, engine, session  # noqa: F401

TURN, NATIVE = "trn_survivor", "opencode:ses_native:ocg_survivor"


def test_stop_ends_a_turn_that_outlived_its_avibe_and_the_next_message_goes(engine, session, tmp_path):  # noqa: F811
    """MESSAGE-DELIVERY-357. Its record still names the runtime turn of the Avibe that is gone."""
    chat = _Chat(engine, tmp_path, _vibey_service(tmp_path, []))
    controller, turns = chat.controller, chat.turns
    controller.resolve_agent_for_context = lambda _context: "opencode"
    stops = []

    class _OpenCode:
        name = "opencode"

        async def handle_stop(self, request):  # As the real one ends: silently, by the shared road.
            stops.append(request.context.platform_specific.get("turn_token"))
            await emit_output(controller, request.context, TurnEnd(
                outcome=TurnOutcome.STOPPED, silent=True, output=terminal_output_for(request)))
            return True

    async def handle(_context, body, **_kwargs):
        chat.starts.append(body)

    controller.message_handler = SimpleNamespace(handle_user_message=handle, handle_scheduled_message=handle)
    controller.agent_service.register(_OpenCode())
    controller.command_handler = SimpleNamespace(handle_stop=lambda context: controller.agent_service.handle_stop(
        "opencode", AgentRequest(context=context, message="stop", user_message="", working_path=str(tmp_path),
                                 base_session_id=SESSION, composite_session_id=SESSION, session_key=f"avibe::{SESSION}")))
    with engine.begin() as conn:
        conn.execute(update(agent_sessions).where(agent_sessions.c.id == SESSION).values(
            agent_name="opencode", agent_backend="opencode", native_session_id="ses_native", workdir=str(tmp_path)))
        _claim_start(conn, turns, SESSION, TURN, "msg_run", "run it", workdir=str(tmp_path))
        bound = deliveries.bind_native_start(
            conn, TURN, expected_version=deliveries.get_turn(conn, TURN)["version"],
            runtime_key="opencode:the-dead-avibe", runtime_turn_id="token-of-the-dead-avibe", native_turn_id=NATIVE)
        assert bound and deliveries.materialize_start_acceptance(conn, turn_id=TURN, evidence={"kind": "native_start"})
        deliveries.insert_delivery(
            conn, delivery_id="msg_behind", session_id=SESSION, priority="p3", state="queued",
            snapshot=_human_message(SESSION, "behind it", None), dispatch_text="behind it")
    turns._active_identity = lambda _backend, _session, logical: (TURN, NATIVE) if logical == TURN else None

    async def scenario():
        assert (await turns.cancel(SESSION, person_stop=True))["ok"]
        for _ in range(200):
            if chat.starts:
                break
            await asyncio.sleep(0.01)
        await chat.gateway.close()

    asyncio.run(scenario())
    with engine.connect() as conn:
        turn = deliveries.get_turn(conn, TURN)
        marks = conn.scalars(select(messages.c.metadata_json).where(messages.c.type == "turn_stopped")).all()
    assert (stops, turn["state"], turn["terminal_outcome"], turn["settled_by"]) == ([TURN], "terminal", "canceled", "stopped")
    assert json.loads(turn["terminal_evidence_json"])["ending"]["cause"] == "person_stop"
    assert [json.loads(mark) for mark in marks] == [{"stopped_turn_id": TURN}]
    assert chat.starts == ["behind it"]
