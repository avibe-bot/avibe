"""An ordinary Hub message must use the selection that survived Session succession."""

import json

import aiohttp
import pytest

from config.v2_config import ModelHubBackendModelConfig
from core.handlers.message_handler import MessageHandler
from core.handlers.model_hub.adapter import RawOutcomeKind
from core.handlers.model_hub.families import record_listing
from core.handlers.model_hub.turn_gateway import ModelHubTurnGateway
from modules.agents.model_hub import ModelHubRuntimeRouter
from modules.im import MessageContext
from modules.sessions_facade import SessionsFacade
from config.v2_sessions import SessionsStore
from storage.workbench_sessions_service import update_session
from tests.test_message_handler_typing import _StubController, _StubSessionHandler
from tests.test_model_hub_family_transport import FAMILY, Listing, Row, fixture
from tests.test_model_hub_l3 import _outcome


@pytest.mark.asyncio
@pytest.mark.parametrize("alternate_low", [False, True])
async def test_next_message_preserves_family_and_dispatches_selected_member(tmp_path, monkeypatch, alternate_low):
    if alternate_low:
        from tests.test_model_hub_family_shared_rows import supplies

        service, grant, other = supplies(tmp_path, another_low=True)
        initial, level, default = "member-high", "low", "unrelated"
        serving = (other.id, "second-low", "codex")
    else:
        service, grant, other = fixture(tmp_path, literal=False)
        record_listing(
            grant,
            Listing(
                [
                    Row("opaque-a", family_id=FAMILY, family_level="low", selectable="yes"),
                    Row("opaque-hidden", family_id=FAMILY, family_level="high", selectable="yes"),
                ]
            ),
        )
        backend = service.store.load().agents["codex"]
        backend.mode = "hub"
        backend.sources.order = [grant.id, other.id]
        backend.models = [ModelHubBackendModelConfig(id=name, origin="provider") for name in ("opaque-a", "other")]
        initial, level, default = "opaque-a", "high", "other"
        serving = (grant.id, "opaque-hidden", "codex")
    controller = _StubController(platform="avibe", ack_mode="reaction", typing_result=True)
    controller.model_hub_service = service
    agent = controller.resolve_vibe_agent_for_context(None)
    agent.backend, agent.model, agent.reasoning_effort = "codex", default, "low"
    monkeypatch.setattr(controller, "resolve_vibe_agent_for_context", lambda *args, **kw: agent)
    store = SessionsStore(sessions_path=tmp_path / "sessions.json")
    gateway = ModelHubTurnGateway(service)
    try:
        controller.settings_manager.sessions = SessionsFacade(store)
        sid = store._service.reserve_agent_session(
            scope_key="avibe::project::fixture",
            agent_backend="codex",
            session_anchor="family-test",
            agent_name=agent.name,
            agent_id=agent.id,
            model=initial,
            reasoning_effort="high" if alternate_low else "low",
            workdir=str(tmp_path),
        )
        assert store.get_agent_session_by_id(sid)["model"] == initial
        with store._service.engine.begin() as conn:
            update_session(conn, sid, model=FAMILY, reasoning_effort=level)
        row = store.get_agent_session_by_id(sid)
        assert (row["model"], row["reasoning_effort"]) == (FAMILY, level)
        handler = MessageHandler(controller)
        handler.set_session_handler(_StubSessionHandler())
        context = MessageContext(
            user_id="fixture",
            channel_id=sid,
            message_id="message-1",
            platform="avibe",
            platform_specific={"agent_session_target": row},
        )
        await handler.handle_user_message(context, "hello")
        [(selected_backend, request)] = controller.agent_service.requests
        launch = await ModelHubRuntimeRouter(service=service, turn_gateway=gateway).resolve(
            selected_backend,
            request.vibe_agent_model,
            family_effort=request.vibe_agent_reasoning_effort,
            process_scope="codex:fixture",
            turn_id="turn-fixture",
        )
        service.adapter.outcomes.append(_outcome(RawOutcomeKind.SUCCESS, status=200))
        async with aiohttp.ClientSession() as client:
            async with client.post(
                launch.gateway_base_url + "/v1/responses",
                headers={
                    "Authorization": "Bearer " + launch.gateway_token,
                    "x-codex-turn-metadata": json.dumps(launch.gateway_request_metadata),
                },
                json={"model": launch.runtime_model, "input": "hello", "reasoning": {"effort": level}},
            ) as res:
                assert res.status == 200, await res.text()
        stored = store.get_agent_session_by_id(sid)
        assert (stored["model"], stored["reasoning_effort"], service.adapter.invocations) == (
            FAMILY,
            level,
            [serving],
        )
    finally:
        await gateway.close()
        store.close()
