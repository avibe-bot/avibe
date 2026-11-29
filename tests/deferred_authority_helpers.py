"""Exercise the persisted writer-to-backend boundary without launching a native tool."""

import json
from types import SimpleNamespace

from core import internal_server
from modules.agents.codex.agent import CodexAgent
from storage import message_deliveries as deliveries
from tests.test_internal_server import _build_controller_double


def claimed_child_snapshot(engine, delivery_id, *, backend="codex"):
    controller = _build_controller_double()
    internal_server.create_app(controller)
    with engine.begin() as conn:
        row = deliveries.get_delivery(conn, delivery_id)
        session_id = row["session_id"]
        turn_id = deliveries.new_turn_id()
        deliveries.claim_start_batch(conn, turn_id=turn_id, session_id=session_id, backend=backend,
                                     deliveries=[row], dispatch_text=row["dispatch_text"] or "")
        turn = deliveries.get_turn(conn, turn_id)
        inputs = deliveries.initial_deliveries_for_turn(conn, turn_id)
    fresh = internal_server._build_session_context(session_id)
    controller.session_turns._prepare_turn_dispatch(fresh, turn, inputs)
    request = SimpleNamespace(context=fresh, working_path=None)
    adapter = SimpleNamespace(controller=controller, config=SimpleNamespace())
    if backend == "vibey":
        from modules.agents.vibey.agent import VibeyAgent

        env = VibeyAgent._turn_environment(adapter, request, None)
    else:
        env = CodexAgent._caller_env_for_request(adapter, request)
    if env.get("AVIBE_CALLER_REMOTE") != "1":
        assert "AVIBE_CALLER_RESOURCE_CONTEXT" not in env
        return None
    return json.loads(env["AVIBE_CALLER_RESOURCE_CONTEXT"])
