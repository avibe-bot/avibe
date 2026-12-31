"""The local composer's first dispatch, including its first native Session bind (not an already-bound row)."""

from dataclasses import replace
from datetime import timedelta

import aiohttp
import httpx
import pytest

from config.v2_sessions import SessionsStore
from core.agent_core.ai.openai_responses import OpenAIResponsesAdapter
from core.agent_core.ai.provider import ThreadObservation
from core.handlers.model_hub.native_refusal import NativeRefusal
from core.handlers.model_hub.native_turn_authority import read_witness
from core.input_admission import InputEnvelope, InputProvenance, InputSender, admit_input
from core.internal_server import _build_session_context
from core.session_turns import SessionTurnManager
from modules.agents.base import AgentRequest
from modules.agents.model_hub import resolve_model_hub_launch
from modules.agents.vibey.agent import _Run
from modules.sessions_facade import SessionsFacade
from storage import message_deliveries, projects_service, workbench_sessions_service
from storage.models import agent_sessions, messages
from tests.agent_core.ai.test_provider_adapters import _events, _request
from tests.test_native_responses_gateway import accept, claim, exchange, fixture_hub, launch
from tests.test_vibey_agent import _Harness, engine  # noqa: F401


def local_dispatch(engine, project):
    sid, tid = "ses_first_bind", "turn_first_bind"
    with engine.begin() as conn:
        scope = projects_service.create_project(conn, str(project))["scope_id"]
        session = workbench_sessions_service.create_session(
            conn, scope_id=scope, session_id=sid, agent_backend="vibey", model="menu-alias",
        )
        assert not session["native_session_id"]
        delivery = admit_input(conn, InputEnvelope(
            session_id=sid, scope_id=scope, sender=InputSender("user", "local"), kind="user",
            provenance=InputProvenance(source="web_composer"), dispatch_text="remember violet", text="remember violet",
        ), delivery_id="dlv_first_bind").delivery
        batch = message_deliveries.claim_start_batch(
            conn, turn_id=tid, session_id=sid, backend="vibey", deliveries=[delivery], dispatch_text="remember violet",
        )
    ctx = _build_session_context(sid)
    SessionTurnManager()._prepare_turn_dispatch(ctx, batch["turn"], batch["deliveries"])
    req = AgentRequest(ctx, "remember violet", "remember violet", str(project), sid, sid, sid,
                       vibe_agent_backend="vibey", vibe_agent_model="menu-alias")
    return sid, tid, delivery["id"], req


@pytest.mark.usefixtures("the_old_way")
@pytest.mark.asyncio
async def test_new_local_session_first_bind_then_native_seed(engine, tmp_path, tmp_project_folder, monkeypatch):
    sid, tid, did, req = local_dispatch(engine, tmp_project_folder)
    async with fixture_hub(tmp_path, monkeypatch, mode="consumer") as hub:
        harness = _Harness(engine, tmp_path, "avibe", [], session_id=sid,
                           providers=lambda _: OpenAIResponsesAdapter(gateway=True))
        harness.controller.model_hub_runtime = hub.controller.model_hub_runtime
        store = SessionsStore()
        harness.agent.sessions = SessionsFacade(store)
        try:
            before = read_witness(sid, tid, did)
            await harness.agent.handle_message(req)
            after = read_witness(sid, tid, did)
            assert before.input_owner == after.input_owner and before.cut != after.cut
            rows = await harness.context_rows()
            assert [r.kind for r in rows] == ["input", "response"]
            frames = rows[1].payload["cache"]["responses_frames"]
            assert [(f["mode"], f.get("reason"), f.get("admission_refusal"), f.get("outcome")) for f in frames] == [
                ("create", "no_parent", None, "committed")
            ]
            assert len(hub.frames) == 1 and "previous_response_id" not in hub.frames[0]
            assert frames[0]["engine_create_bytes"] > 0
            assert any("remember violet" in str(item) for item in hub.frames[0]["input"])
        finally:
            store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("change,reason", [
    ("cut", NativeRefusal.FIRST_BIND), ("input", NativeRefusal.FIRST_BIND),
    ("identity", NativeRefusal.FIRST_BIND), ("no-bind", NativeRefusal.FIRST_BIND),
    ("not-accepted", NativeRefusal.WITNESS), ("generation", NativeRefusal.STALE_ROUTE),
])
async def test_pending_admission_permits_only_the_original_self_bind(engine, tmp_path, tmp_project_folder, monkeypatch, change, reason):
    sid, tid, did, req = local_dispatch(engine, tmp_project_folder)
    async with fixture_hub(tmp_path, monkeypatch) as hub:
        result = await resolve_model_hub_launch(hub.controller, "vibey", "menu-alias", context=req.context,
                                                process_scope=f"vibey:{sid}", turn_id=tid)
        pending = result.pending_first_bind
        assert pending is not None and result.native_responses_grant is None
        assert "native_responses_grant" not in result.to_hop_resolution() and not hub.gateway._native.launches
        if change != "not-accepted":
            accept(engine, tid)
        with engine.begin() as conn:
            values = {"native_session_id": sid if change != "identity" else "another-native-session"}
            if change == "cut":
                values["session_anchor"] = "edited"
            if change != "no-bind":
                conn.execute(agent_sessions.update().where(agent_sessions.c.id == sid).values(**values))
            if change == "input":
                mid = message_deliveries.get_delivery(conn, did)["message_id"]
                conn.execute(messages.update().where(messages.c.id == mid).values(author_id="another-producer"))
        if change == "generation":
            with hub.supervisor._lock:
                hub.supervisor._next_generation_locked()
        assert await pending.finish() is reason
        assert await pending.finish() is NativeRefusal.FIRST_BIND  # consumed, including on refusal
        assert not hub.gateway._native.launches and not hub.sockets


@pytest.mark.asyncio
async def test_grant_for_another_live_session_or_an_old_cut_never_dials(engine, tmp_path, monkeypatch):
    async with fixture_hub(tmp_path, monkeypatch) as hub, aiohttp.ClientSession() as client:
        one = await launch(hub, claim(engine, "ses_one", "turn_one"))
        two = await launch(hub, claim(engine, "ses_two", "turn_two"))
        accept(engine, "turn_one")
        accept(engine, "turn_two")
        assert await exchange(client, two, grant=one["native_responses_grant"]) == [
            {"disposition": "not_sent", "require_fresh_grant": True}
        ]
        with engine.begin() as conn:
            conn.execute(agent_sessions.update().where(agent_sessions.c.id == "ses_one").values(session_anchor="edited"))
        stale, = await exchange(client, one)
        assert stale["disposition"] == "not_sent" and "parent" not in stale
        assert not hub.sockets and not hub.frames


@pytest.mark.asyncio
async def test_direct_full_records_the_first_refusal_of_its_own_resolve(engine, tmp_path, tmp_project_folder, monkeypatch):
    sid, tid, _, req = local_dispatch(engine, tmp_project_folder)
    async with fixture_hub(tmp_path, monkeypatch) as hub:
        harness = _Harness(engine, tmp_path, "avibe", [], session_id=sid)
        harness.controller.model_hub_runtime = hub.controller.model_hub_runtime
        turn = _Run(req, sid, tid, "test")
        src = hub.service.store.config.sources[0]
        src.state.status = "cooldown"
        src.state.retry_at = (hub.service.now() + timedelta(minutes=2)).isoformat()
        src.state.detail_key = "models.source.cooldown.rate_limited"
        hub.service._engine_synced = False
        router = turn.router = await harness.agent._preflight(turn)
        # First resolve sees two failures; a later one sees only the waitable (non-runnable) route.
        first = await router.resolve()
        hub.service._engine_synced = True
        second = await router.resolve()
        calls = []

        def http_only(request):
            calls.append(request.url.path)
            assert "x-avibe-responses-grant" not in request.headers
            return httpx.Response(503)

        async with httpx.AsyncClient(transport=httpx.MockTransport(http_only)) as client:
            for selection, expected in ((second, NativeRefusal.NO_HOP), (first, NativeRefusal.SYNC)):
                observation = ThreadObservation(sid)
                request = replace(_request("openai_responses"), endpoint=selection.endpoint, thread_observation=observation)
                await _events(OpenAIResponsesAdapter(client, gateway=True), request)
                frame, = observation.attempts
                assert (frame["mode"], frame["reason"], frame["admission_refusal"]) == ("direct_full", "no_admission", expected.value)
        assert calls == ["/vibey/v1/responses"] * 2 and not hub.sockets
        await router.aclose()
