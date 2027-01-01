"""The system writes some inputs differently from how it queued them. The Turn's right to send, and to send again, stays."""

import json

import aiohttp
import pytest

from core.handlers.model_hub.adapter import RawOutcomeKind
from core.handlers.model_hub.native_turn_authority import read_witness
from config.v2_sessions import SessionsStore
from core.agent_core.ai.openai_responses import OpenAIResponsesAdapter
from core.internal_server import _build_session_context
from core.session_turns import SessionTurnManager
from modules.agents.base import AgentRequest
from modules.sessions_facade import SessionsFacade
from storage import message_deliveries as store
from storage import quota_continuations as quota
from storage import quota_episode
from storage.models import messages
from tests.test_model_hub_l3 import LiveInvokeHandle, _outcome
from tests.test_native_responses_gateway import NOW, _insert_session, accept, assert_http_handback, claim, exchange, fixture_hub, launch, upsert_scope
from tests.test_native_responses_first_bind import local_dispatch
from tests.test_vibey_agent import _context, _Harness, engine  # noqa: F401

SID = "ses_written"
CUT = dict(outcome="failed", settled_by="terminal_result", evidence_kind="terminal_result", evidence={"quota_cut": {
    "cause": "quota_exhausted", "backend": "vibey", "requested_model": "shared-model", "source_id": "src_native001",
    "source_label": "Fixture", "stream_started": False, "model_output_possible": False}})


def after_quota(db):
    """The limit cut a person's Turn. What goes on afterwards is queued as `harness` and written hidden."""
    claim(db, SID, "turn_cut")
    accept(db, "turn_cut")
    with db.begin() as conn:
        store.terminalize_turn(conn, "turn_cut", **CUT)
        owner = quota.pending(conn, SID)
        return start(conn, [{**owner, **quota.render(conn, owner, "en")}])


def after_failure(db):
    """A failed Turn goes on with what it had read: one line in the system's name instead of the letters."""
    return start_rows(db, ["letter~carry"], continue_context=True)


def several(db):
    return start_rows(db, ["first", "second"])


def from_the_page(db):
    return start_rows(db, ["page"], said=dict(platform="avibe", author="user", author_id="workbench", source="user"))


def a_watch(db):
    return start_rows(db, ["watch"], said=dict(platform="avibe", author="harness", source="harness", message_type="harness", metadata={
        "scheduled_provenance": {"platform_specific": {"task_trigger_kind": "watch", "message_metadata": {}}}}))


def a_letter(db):
    return start_rows(db, ["letter"], said=dict(platform="avibe", author="harness", source="harness", message_type="harness",
                                                author_id="ses_sender", metadata={"scheduled_provenance": {
                                                    "platform_specific": {"task_trigger_kind": "agent_run"}}}))


def in_a_topic(db):
    return start_rows(db, ["topic"], said=dict(platform="avibe", author="user", author_id="workbench", source="user"))


def again_by_hand(db):
    """Retry on a failed Turn: a hidden line of the system."""
    return start_rows(db, ["retry"], said=dict(platform="avibe", author="harness", source="harness", message_type="agent_initiated",
                                               metadata={store.VIBEY_RESUME_METADATA_KEY: True}))


def start_rows(db, ids, said=None, **marks):
    said = said or dict(platform="telegram", author="user", author_id="u1", source="user", message_type="user")
    with db.begin() as conn:
        scope = upsert_scope(conn, platform="telegram", scope_type="channel", native_id="C1", now=NOW)
        _insert_session(conn, SID, scope)
        return start(conn, [dict(store.insert_delivery(
            conn, delivery_id=each, session_id=SID, priority="p3", state="reserved", dispatch_text=each,
            snapshot=store.message_snapshot(scope_id=scope, session_id=SID, text=each, **said)), **marks) for each in ids])


def start(conn, rows):
    store.claim_start_batch(conn, turn_id="turn_on", session_id=SID, backend="vibey", deliveries=rows, dispatch_text="go on")
    ctx = _context("telegram", SID, turn_id="turn_on", delivery_id=rows[0]["id"])
    ctx.user_id = "u1"
    return ctx


@pytest.mark.asyncio
@pytest.mark.parametrize("road", ["sends only what is new", "sends the whole again"])
@pytest.mark.parametrize("kind,shown", [
    (after_quota, False), (after_quota, True), (after_failure, False), (several, False),
    (from_the_page, False), (a_watch, False), (a_letter, False), (in_a_topic, False), (again_by_hand, False),
])
async def test_an_input_keeps_its_right_to_send_however_it_is_written(engine, tmp_path, monkeypatch, kind, shown, road):
    again = road == "sends the whole again"
    async with fixture_hub(tmp_path, monkeypatch, mode="reject" if again else "ok") as hub, aiohttp.ClientSession() as client:
        sent = []

        async def invoke(source_id, model_id, request, stream, origin, *, on_admitted=None):
            if on_admitted:
                on_admitted()
            sent.append(list(request["input"]))
            return LiveInvokeHandle(_outcome(RawOutcomeKind.SUCCESS, status=200, source_id=source_id), ())

        monkeypatch.setattr(hub.service.adapter, "invoke", invoke)
        ctx = kind(engine)
        delivery = ctx.platform_specific["delivery_id"]
        before = read_witness(SID, "turn_on", delivery)
        hop = await launch(hub, ctx)
        accept(engine, "turn_on")
        owners = [before.input_owner, read_witness(SID, "turn_on", delivery).input_owner]
        if kind is after_quota and shown:
            with engine.begin() as conn:
                mid = store.get_delivery(conn, delivery)["message_id"]
                assert conn.scalar(messages.select().with_only_columns(messages.c.type).where(messages.c.id == mid)) == "agent_initiated"
                assert quota_episode._promote(conn, mid)  # It is shown as soon as there is progress, within the same Turn.
            owners.append(read_witness(SID, "turn_on", delivery).input_owner)
        rows = await exchange(client, hop)
        if not again:
            assert rows[-1]["disposition"] == "committed" and len(hub.frames) == 1
            assert len(set(owners)) == 1
            return
        headers = {**hop["request_headers"], "Authorization": "Bearer " + hop["token"],
                   "x-avibe-responses-handback": assert_http_handback(rows[-1])}
        body = {"model": hop["runtime_model"], "input": ["whole history"], "store": False, "stream": True}
        async with client.post(hop["base_url"] + "/responses", headers=headers, json=body) as reply:
            assert reply.status == 200, await reply.text()
        assert sent == [["whole history"]] and len(set(owners)) == 1


@pytest.mark.usefixtures("the_old_way")
@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["after a quota", "its own resend is not recognized once"])
async def test_the_chat_is_answered(engine, tmp_path, tmp_project_folder, monkeypatch, case):  # noqa: F811
    """The whole road: the run, the Hub and the store. A person read "the provider rejected the request", and no answer came."""
    sid, tid, did, req = local_dispatch(engine, tmp_project_folder)
    quota_cut = case == "after a quota"
    async with fixture_hub(tmp_path, monkeypatch, mode="consumer" if quota_cut else "reject") as hub:
        if quota_cut:
            accept(engine, tid)
            with engine.begin() as conn:
                store.terminalize_turn(conn, tid, **CUT)
                owner = quota.pending(conn, sid)
                batch = store.claim_start_batch(conn, turn_id="turn_on", session_id=sid, backend="vibey",
                                                deliveries=[{**owner, **quota.render(conn, owner, "en")}], dispatch_text="go on")
            ctx = _build_session_context(sid)
            SessionTurnManager()._prepare_turn_dispatch(ctx, batch["turn"], batch["deliveries"])
            req = AgentRequest(ctx, "go on", "go on", str(tmp_project_folder), sid, sid, sid,
                               vibe_agent_backend="vibey", vibe_agent_model="menu-alias")
            tid = "turn_on"
        refused, sent = [], []
        native = hub.gateway._native
        take = native.take_handback

        async def once(*args):
            if not quota_cut and not refused:
                refused.append(args)
                return False
            return await take(*args)

        async def invoke(source_id, model_id, request, stream, origin, *, on_admitted=None):
            if on_admitted:
                on_admitted()
            sent.append(request["input"])
            item = {"type": "message", "id": "msg_1", "role": "assistant", "status": "completed",
                    "content": [{"type": "output_text", "text": "violet", "annotations": []}]}
            done = {"id": "resp_1", "object": "response", "status": "completed", "output": [item]}
            events = [{"type": "response.created", "response": {**done, "status": "in_progress", "output": []}},
                      {"type": "response.output_item.added", "output_index": 0, "item": {**item, "status": "in_progress", "content": []}},
                      {"type": "response.output_text.delta", "output_index": 0, "content_index": 0, "item_id": "msg_1", "delta": "violet"},
                      {"type": "response.output_item.done", "output_index": 0, "item": item},
                      {"type": "response.completed", "response": done}]
            body = "".join(f"event: {each['type']}\ndata: {json.dumps(each)}\n\n" for each in events)
            return LiveInvokeHandle(_outcome(RawOutcomeKind.SUCCESS, status=200, source_id=source_id), (body.encode(),))

        monkeypatch.setattr(native, "take_handback", once)
        if not quota_cut:
            monkeypatch.setattr(hub.service.adapter, "invoke", invoke)
        harness = _Harness(engine, tmp_path, "avibe", [], session_id=sid, providers=lambda _: OpenAIResponsesAdapter(gateway=True))
        harness.controller.model_hub_runtime = hub.controller.model_hub_runtime
        sessions = SessionsStore()
        harness.agent.sessions = SessionsFacade(sessions)
        try:
            await harness.agent.handle_message(req)
            rows = await harness.context_rows()
            assert [r.kind for r in rows] == ["input"] * (1 + quota_cut) + ["response"]
            # After a quota nothing is sent twice; the unrecognized resend reached nobody, and the next one is answered.
            assert (len(hub.frames), len(sent), len(refused)) == ((1, 0, 0) if quota_cut else (len(hub.frames), 1, 1))
        finally:
            sessions.close()
