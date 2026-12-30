"""Family labels never address these requests: the ordinary Vibey loop speaks to a synthetic Google engine."""

from dataclasses import replace

import pytest
from aiohttp import web

from config.v2_config import ModelHubBackendModelConfig
from config.v2_sessions import SessionsStore
from core.handlers.message_handler import MessageHandler
from core.handlers.model_hub.adapter import DiscoveredModel, ModelInventory
from core.handlers.model_hub.member_declarations import record_listing
from core.handlers.model_hub.turn_gateway import ModelHubTurnGateway
from modules.agents.model_hub import ModelHubRuntimeRouter
from modules.im import MessageContext
from modules.sessions_facade import SessionsFacade
from storage.workbench_sessions_service import update_session
from tests.test_bots import home, service as bot_service
from tests.test_message_handler_typing import _StubController, _StubSessionHandler
from tests.test_model_hub_l3 import _source, _service
from tests.test_model_hub_retry_lifecycle import loopback_engine
from tests.test_vibey_agent import _Harness, _TEXT_STREAMS
from modules.agents.vibey.models import registry_providers


def listing():
    return ModelInventory(
        [
            DiscoveredModel("opaque-" + e, family_id="fixture-family", family_level=e, family_default=e == "high")
            for e in ("low", "medium", "high", "xhigh")
        ],
        family_status="complete",
    )


def setup(tmp_path):
    src = replace(
        _source("src_fixture01", "Fixture", vendor="gemini", protocol="openai_chat", model_id="opaque-low"),
        kind="subscription",
        billing="monthly",
    )
    svc = _service(tmp_path, sources=[src])
    cfg = svc.store.load()
    src = cfg.sources[0]
    src.models = [replace(src.models[0], id=m.id) for m in listing()]
    a = cfg.agents["vibey"]
    a.sources.order = [src.id]
    a.models = [ModelHubBackendModelConfig(id="opaque-" + e, origin="provider") for e in ("low", "high")]
    return svc, src


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("saved", "effort"),
    [
        (None, "high"),
        ("opaque-high", "medium"),
        ("opaque-high", "low"),
        ("opaque-high", "xhigh"),
        ("opaque-high", None),
        ("opaque-high", "max"),
    ],
)
async def test_ordinary_workbench_message_uses_member_and_separate_effort(
    tmp_path, monkeypatch, bot_service, saved, effort
):
    # A Bot's settings already chose its member before the first send. Effort never selects one.
    bot = bot_service.create_bot(display_name="Fixture", handle="fixture")
    bot_service.store.update(bot.agent.name, model="opaque-low", reasoning_effort=None)
    agent = bot_service.store.get(bot.agent.name)
    sid = bot.session_id
    sessions = SessionsStore()
    svc, source = setup(tmp_path)
    source.protocol = "google"
    if saved and effort == "xhigh":
        member = next(m for m in svc.store.load().agents["vibey"].models if m.id == saved)
        member.reasoning_efforts = ["low", "medium", "high"]
    gateway = ModelHubTurnGateway(svc)
    captured = []

    async def engine_response(request):
        captured.append((request.path, await request.json()))
        return web.Response(text=_TEXT_STREAMS["google"][1], content_type="text/event-stream")

    from vibe.model_hub_runtime.state import system_secrets

    monkeypatch.setattr(system_secrets, "live_sealing_enabled", lambda: False)
    try:
        async with loopback_engine(tmp_path, svc, engine_response) as (adapter, _client):
            prefix = await adapter.credential_address(svc.store.load().sources[0].credential_ref)
            assert prefix
            # The listing predates the wire migration: the same grant still owns its members.
            record_listing(replace(source, protocol="openai_chat"), listing())
            if saved and effort == "xhigh":
                from vibe.api import _hub_route_menu

                menu = _hub_route_menu(svc.get_agent_sources("vibey"))
                assert effort in next(r for r in menu if r["value"] == saved)["reasoning_efforts"]
            handler_owner = _StubController(platform="avibe", ack_mode="reaction", typing_result=True)
            handler_owner.settings_manager.sessions = SessionsFacade(sessions)
            handler_owner.model_hub_service = svc
            monkeypatch.setattr(handler_owner, "resolve_vibe_agent_for_context", lambda *a, **kw: agent)
            handler = MessageHandler(handler_owner)
            handler.set_session_handler(_StubSessionHandler())
            with sessions._service.engine.begin() as conn:
                from tests.test_vibey_agent import _SCOPES, upsert_scope, NOW

                monkeypatch.setitem(
                    _SCOPES,
                    "avibe",
                    upsert_scope(conn, platform="avibe", scope_type="project", native_id="proj_fixture", now=NOW),
                )
                if saved:
                    update_session(conn, sid, model=saved)
                update_session(conn, sid, reasoning_effort=effort)
            row = sessions.get_agent_session_by_id(sid)
            exact = saved or "opaque-low"
            assert (row["model"], row["reasoning_effort"]) == (exact, effort)
            assert bot_service.store.require(bot.agent.name).model == exact
            ctx = MessageContext(
                user_id="fixture",
                channel_id=sid,
                message_id="one",
                platform="avibe",
                platform_specific={"agent_session_target": row},
            )
            await handler.handle_user_message(ctx, "hello")
            [(backend, msg)] = handler_owner.agent_service.requests
            assert (backend, msg.vibe_agent_model) == ("vibey", exact)
            harness = _Harness(
                sessions._service.engine,
                tmp_path,
                "avibe",
                [],
                session_id=sid,
                providers=registry_providers(media_loader=None),
            )
            harness.controller.model_hub_runtime = ModelHubRuntimeRouter(service=svc, turn_gateway=gateway)
            req = harness.request("hello")
            req.vibe_agent_model = msg.vibe_agent_model
            req.vibe_agent_reasoning_effort = msg.vibe_agent_reasoning_effort
            req.vibe_agent_inherited_model = agent.model
            req.vibe_agent_inherited_reasoning_effort = agent.reasoning_effort
            await harness.agent.handle_message(req)
            assert captured, harness.controller.terminals
            # Its answer stood in the final message alone, so it is asked for it once more, by the same member and effort.
            assert len(captured) == 2
            assert all(path.endswith(f"/v1beta/models/{prefix}/{exact}:streamGenerateContent") for path, _ in captured)
            levels = {body["generationConfig"].get("thinkingConfig", {}).get("thinkingLevel") for _, body in captured}
            cold = SessionsStore(sessions_path=sessions.sessions_path)
            try:
                stored = cold.get_agent_session_by_id(sid)
                selected = "xhigh" if effort == "max" else effort
                assert (
                    stored["model"],
                    stored["reasoning_effort"],
                    msg.vibe_agent_reasoning_effort,
                ) == (exact, selected, selected)
                assert levels == {selected}
            finally:
                cold.close()
    finally:
        await gateway.close()
        sessions.close()
