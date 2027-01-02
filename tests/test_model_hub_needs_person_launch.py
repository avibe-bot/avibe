"""A chat whose only provider needs the person hears it once and stays free for the next message.

The Turn owner, Agent service, Vibey, the dispatcher, the launch router, the gateway and its HTTP are real.
Only the engine behind the gateway and the message handler's prompt preparation are fixtures.
"""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from datetime import timedelta
from types import MethodType, SimpleNamespace

import aiohttp
import pytest
from sqlalchemy import select

from config.v2_config import ModelHubRouteConfig, ModelHubSourceStateConfig
from core.backend_failure_retry import notice_retryable
from core.controller import Controller
from core.handlers.model_hub.adapter import RawOutcomeKind
from core.handlers.model_hub.service import ModelHubError
from core.handlers.model_hub.turn_gateway import ModelHubTurnGateway
from core.native_dispatch_phase import DISPATCH_PHASE_PREWRITE, set_dispatch_phase
from core.presentation import _web_push
from core.runtime_recovery import SessionDeliveryRecoveryHandler
from core.scheduled_tasks import ScheduledTaskStore, TaskExecutionStore
from core.session_turns import DeliveryRequest, SessionTurnManager
from modules.agents.base import AgentRequest
from modules.agents.model_hub import ModelHubRuntimeRouter
from modules.agents.service import AgentService
from modules.agents.vibey import VibeyAgent
from modules.agents.vibey.tools import ToolSuite
from storage import message_deliveries
from storage.models import agent_runs, message_deliveries as deliveries_table, messages
from tests.agent_core.fakes import FakeJobHost
from tests.test_delegation_safety_net import _accept
from tests.test_partner_topic_talk import create, local_owner, send, talk  # noqa: F401
from tests.test_partner_topics import management_http, partner  # noqa: F401
from tests.test_rooms import PERSON, page
from tests.test_model_hub_l3 import NOW, LiveInvokeHandle, _canonicalize_fixed_test_routes, _outcome, _service, _source
from tests.test_model_hub_vibey_consumer import _body, _vibey_service
from tests.test_scheduled_tasks import _callback_service
from tests.test_vibey_agent import SESSION, _context, _Controller, _insert_session, engine, session  # noqa: F401

NEEDS_PERSON = {
    "oauth_expired": "credential expired",
    "credential_revoked": "credential invalid or lacks permission",
    "balance_exhausted": "balance exhausted",
}


class _Chat:
    """One Session of a running Avibe, from an admitted message to its stored rows."""

    def __init__(self, engine, tmp_path, service, session_id=SESSION):  # noqa: F811
        self.engine, self.service, self.session_id = engine, service, session_id
        self.controller = controller = _Controller(engine, "avibe")
        for name in (
            "register_turn_sink", "pop_turn_sink", "get_turn_sink", "bind_context_to_turn_sink",
            "settle_bound_turn_sink", "mark_turn_complete", "_get_turn_sink_key",
        ):
            setattr(controller, name, MethodType(getattr(Controller, name), controller))
        controller._session_id_from_context = Controller._session_id_from_context
        controller.resolve_agent_for_context = lambda _context: "vibey"
        controller.set_agent_status = lambda *_args, **_kwargs: None
        self.gateway = ModelHubTurnGateway(service)
        controller.model_hub_turn_gateway = self.gateway
        controller.model_hub_runtime = ModelHubRuntimeRouter(service=service, turn_gateway=self.gateway)
        controller.model_hub_service = service
        controller.agent_service = AgentService(controller)
        self.turns = controller.session_turns = SessionTurnManager(controller, build_context=self.context)
        self.turns._engine = engine
        controller.agent_service.register(VibeyAgent(
            controller, engine=engine, state_dir=tmp_path / "agent_core",
            tool_suite=ToolSuite(jobs=FakeJobHost(), create_tools=lambda jobs, sink: [], render_recovered=None,
                                 find_job=lambda call: None),
        ))
        self.starts = []

        async def handle(context, body, *, lifecycle_snapshot=None):
            self.starts.append(body)
            set_dispatch_phase(context, DISPATCH_PHASE_PREWRITE)
            await controller.agent_service.handle_message("vibey", AgentRequest(
                context=context, message=body, user_message=body, working_path=str(tmp_path),
                base_session_id=session_id, composite_session_id=session_id, session_key=f"avibe::{session_id}",
                vibe_agent_model="menu-alias",
            ))

        controller.message_handler = SimpleNamespace(handle_user_message=handle, handle_scheduled_message=handle)

    def context(self, session_id=None):
        return _context("avibe", session_id or self.session_id, turn_id="", delivery_id="")

    async def say(self, body, **request):
        admitted = await self.turns.deliver(
            DeliveryRequest(session_id=self.session_id, priority="p3", content=body, **request), context=self.context(),
        )
        await self.settled()
        return admitted

    async def settled(self):
        """Nothing runs, and the service's delivery recovery finds nothing more to start by itself."""
        recovery, quiet = SessionDeliveryRecoveryHandler(self.turns), 0
        for _ in range(600):
            quiet = quiet + 1 if not self.turns.in_flight else 0
            if quiet >= 5:
                due = [item for item in recovery.scan(limit=8, occupied=frozenset())[0] if not item.cursor_only]
                if not due:
                    return
                quiet = 0
                await recovery.process(due[0])
            await asyncio.sleep(0.01)
        pytest.fail(f"the chat never settled: {self.starts}")

    def notices(self):
        with self.engine.connect() as conn:
            return [dict(row) for row in conn.execute(
                select(messages).where(messages.c.session_id == self.session_id, messages.c.type == "notify")
                .order_by(messages.c.created_at)
            ).mappings()]

    def answers(self):
        with self.engine.connect() as conn:
            return list(conn.execute(select(messages.c.content_text).where(
                messages.c.session_id == self.session_id, messages.c.type == "result")).scalars())

    def delivery(self, admitted):
        with self.engine.connect() as conn:
            return message_deliveries.get_delivery(conn, admitted.delivery_id)

    def held(self):
        with self.engine.connect() as conn:
            return [
                (row["dispatch_text"], message_deliveries.requires_explicit_start_retry(dict(row)))
                for row in conn.execute(select(deliveries_table).where(
                    deliveries_table.c.session_id == self.session_id, deliveries_table.c.state == "queued",
                ).order_by(deliveries_table.c.submitted_at)).mappings()
            ]


@pytest.fixture
def chat(engine, session, tmp_path):  # noqa: F811
    made = []

    def build(*sources):
        made.append(_Chat(engine, tmp_path, _vibey_service(tmp_path, list(sources))))
        return made[-1]

    yield build


def _needs(source, cause):
    source.state = ModelHubSourceStateConfig(status="needs_action", detail_key=f"models.source.needs_action.{cause}")
    return source


def _answers(service, source):
    service.adapter.live_handles.append(LiveInvokeHandle(
        _outcome(RawOutcomeKind.SUCCESS, status=200, source_id=source.id), (_body("openai_chat", True),)
    ))


def _sentence(cause):
    return f"Model menu-alias is unavailable: Work account: {NEEDS_PERSON[cause]}. Open Models to resolve it."


def _heard(notice):
    """What one stored notice gives the person: the words, the step, Retry, and a push."""
    metadata = json.loads(notice["metadata_json"])
    assert metadata["failure_next_step"] == "models"
    assert notice_retryable({**notice, "metadata": metadata}) and _web_push("notify", metadata)
    return notice["content_text"]


@pytest.mark.usefixtures("the_old_way")
@pytest.mark.parametrize("cause", NEEDS_PERSON)
def test_a_chat_whose_only_provider_needs_the_person_hears_it_once_and_stays_free(chat, cause):
    """MH-VIBEY-013."""
    source = _needs(_source("src_needsyou1", "Work account", protocol="openai_chat"), cause)
    talked = chat(source)
    sentence = _sentence(cause)

    async def scenario():
        first = await talked.say("first")
        assert (talked.starts, talked.held()) == (["first"], [])
        assert [_heard(row) for row in talked.notices()] == [sentence]
        with talked.engine.connect() as conn:
            row = message_deliveries.get_delivery(conn, first.delivery_id)
            assert message_deliveries.get_turn(conn, row["turn_id"])["terminal_outcome"] == "failed"
        await talked.say("second")
        assert (talked.starts, talked.held()) == (["first", "second"], [])
        assert [_heard(row) for row in talked.notices()] == [sentence] * 2
        assert not talked.service.adapter.requests  # Its provider was never asked.
        source.state = ModelHubSourceStateConfig(status="standby")
        _answers(talked.service, source)
        await talked.say("after signing in")
        assert talked.starts == ["first", "second", "after signing in"]
        assert len(talked.service.adapter.requests) == 1 and not talked.held()
        await talked.gateway.close()

    asyncio.run(scenario())


def test_a_topic_gives_the_message_back_after_one_try(talk, tmp_path):  # noqa: F811
    """A topic shows no failure of a Turn, so a launch there would leave the person with silence."""
    engine, _remote, _wakes = talk
    owner = local_owner()
    source = _needs(_source("src_needsyou1", "Work account"), "oauth_expired")
    talked = _Chat(engine, tmp_path, _vibey_service(tmp_path, [source]), PERSON)
    room = create(owner, "main")
    send(owner, room, "Asked in the topic")

    async def scenario():
        await talked.settled()
        await talked.gateway.close()

    asyncio.run(scenario())
    assert talked.starts == ["Asked in the topic"]
    assert [(row["text"], row["unsent"]) for row in page(owner, room, "queue")["queued"]] == [("Asked in the topic", True)]
    [told] = [m for m in page(owner, PERSON)["messages"] if m["metadata"].get("event") != "topic_opened"]
    assert told["text"] == "Couldn't start. A message in a topic was not sent."
    assert told["metadata"]["failure_next_step"] == "models"


@pytest.mark.parametrize("kind", ["task", "letter"])
def test_work_nobody_watches_fails_once_for_its_sender(chat, engine, tmp_path, kind):  # noqa: F811
    source = _needs(_source("src_needsyou1", "Work account"), "oauth_expired")
    talked = chat(source)
    requests = TaskExecutionStore()
    with engine.begin() as conn:
        _insert_session(conn, "ses_sender", None)
    if kind == "task":
        tasks = ScheduledTaskStore()
        task = tasks.add_task(session_key="", prompt="work", schedule_type="cron", cron="* * * * *",
                              timezone_name="UTC", session_id=SESSION, session_policy="existing")
        run = requests.enqueue_task_run(task.id, task=task)
    else:
        run = requests.enqueue_agent_run(
            session_id=SESSION, session_policy="existing", message="work", agent_backend="vibey", source_kind="agent",
            source_actor="ses_sender", callback_session_id="ses_sender", metadata={"callback_mode": "failure"})
    _accept(SimpleNamespace(engine=engine), run, queue_only=True)

    async def scenario():
        await talked.settled()
        await talked.gateway.close()

    asyncio.run(scenario())
    talked.turns._reconcile_terminal_agent_runs()
    # The Run callback lane, twice: what is owed to the sender goes out once.
    lane = _callback_service(tmp_path=tmp_path, request_store=requests)
    for _ in range(2):
        asyncio.run(lane._drain_callbacks())
    settled = requests.get_run(run.id)
    sentence = _sentence("oauth_expired")
    with engine.connect() as conn:
        told = list(conn.execute(select(agent_runs.c.prompt).where(agent_runs.c.session_id == "ses_sender")).scalars())
    assert (talked.starts, talked.held()) == (["work"], [])
    assert (settled["status"], settled["error"]) == ("failed", sentence)
    assert told == ([f"Error: {sentence}"] if kind == "letter" else [])
    assert [row["content_text"] for row in talked.notices()] == ([] if kind == 'letter' else [sentence])


BODIES = {
    "claude": ("messages", {"max_tokens": 8, "messages": [{"role": "user", "content": "hi"}]}),
    "codex": ("responses", {"input": "hi"}),
    "opencode": ("chat/completions", {"messages": [{"role": "user", "content": "hi"}]}),
}


@asynccontextmanager
async def _asked(service, backend, **gateway_options):
    """The first model request of a program launched through the real router."""
    model = _canonicalize_fixed_test_routes(service).get(backend, "shared-model")
    gateway = ModelHubTurnGateway(service, **gateway_options)
    router = ModelHubRuntimeRouter(service=service, turn_gateway=gateway)
    path, body = BODIES[backend]
    try:
        launch = await router.resolve(backend, model, process_scope="fixture", turn_id="turn-one")
        headers = {"Authorization": f"Bearer {launch.gateway_token}"}
        if backend != "claude":
            carrier = "x-codex-turn-metadata" if backend == "codex" else "x-avibe-opencode-route"
            headers[carrier] = json.dumps(launch.gateway_request_metadata)
        async with aiohttp.ClientSession() as client, client.post(
            f"{launch.gateway_base_url.removesuffix('/v1')}/v1/{path}", headers=headers,
            json={"model": launch.runtime_model, **body},
        ) as response:
            yield response
    finally:
        await gateway.close()


@pytest.mark.parametrize("cause", NEEDS_PERSON)
@pytest.mark.parametrize("backend, protocol, status", [
    ("claude", "anthropic", 424), ("codex", "openai_responses", 400), ("opencode", "openai_chat", 424),
])
def test_every_client_starts_and_gets_the_sentence_with_a_status_it_does_not_replay(
    tmp_path, cause, backend, protocol, status,
):
    """All of them replay a 409: the person would wait for the same sentence."""
    source = _needs(_source("src_needsyou1", "Work account", protocol=protocol,
                            vendor="anthropic" if backend == "claude" else "openai"), cause)
    service = _service(tmp_path, sources=[source])

    async def scenario():
        async with _asked(service, backend) as response:
            heard = (await response.json(content_type=None))["error"]["message"]
            assert (response.status, f"Work account: {NEEDS_PERSON[cause]}" in heard) == (status, True), heard
        assert not service.adapter.requests

    asyncio.run(scenario())


def _no_source(service):
    service.store.config.agents["vibey"].routes["menu-alias"] = ModelHubRouteConfig()


def _unlisted(service):
    agent = service.store.config.agents["vibey"]
    agent.models, agent.routes = [], {}


def _hub_off(service):
    service.store.config.agents["vibey"].mode = "direct"


@pytest.mark.parametrize("change", [_no_source, _unlisted, _hub_off])
def test_what_only_a_models_change_can_run_is_still_refused_before_the_launch(tmp_path, change):
    service = _vibey_service(tmp_path, [_needs(_source("src_needsyou1", "Work account"), "oauth_expired")])
    change(service)

    async def scenario():
        gateway = ModelHubTurnGateway(service)
        router = ModelHubRuntimeRouter(service=service, turn_gateway=gateway)
        try:
            with pytest.raises(ModelHubError):
                await router.resolve("vibey", "menu-alias", process_scope="fixture", turn_id="turn-one")
        finally:
            await gateway.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("own_sign_in", ["needs_the_person", "cools_first", "cools_last"])
def test_a_programs_own_sign_in_is_never_passed_over_for_a_hub_provider_that_needs_the_person(tmp_path, own_sign_in):
    """Launched on the Hub provider, the program could not use its own sign-in once that has cooled down."""
    cools = own_sign_in != "needs_the_person"
    own = _source("src_native001", "Own sign-in", channel="native_cli", status="cooldown" if cools else "standby",
                  retry_at=(NOW + timedelta(seconds=30)).isoformat().replace("+00:00", "Z") if cools else None)
    broken = _needs(_source("src_needsyou1", "Work account"), "oauth_expired")
    sources = {"needs_the_person": [own], "cools_first": [own, broken], "cools_last": [broken, own]}[own_sign_in]
    if not cools:
        _needs(own, "oauth_expired")
    service = _service(tmp_path, sources=sources)
    service.now = lambda: NOW
    model = _canonicalize_fixed_test_routes(service)["codex"]

    async def scenario():
        gateway = ModelHubTurnGateway(service, now=lambda: NOW)
        router = ModelHubRuntimeRouter(service=service, turn_gateway=gateway, native_cli_ready=lambda _backend: True)
        try:
            with pytest.raises(ModelHubError):
                await router.resolve("codex", model, process_scope="fixture", turn_id="turn-one")
        finally:
            await gateway.close()

    asyncio.run(scenario())


def test_an_opencode_model_outside_the_running_overlay_keeps_its_sentence(tmp_path):
    source = _needs(_source("src_needsyou1", "Work account", protocol="openai_chat"), "oauth_expired")
    service = _service(tmp_path, sources=[source])
    service.store.config.agents["opencode"].menu.checked = []

    async def scenario():
        gateway = ModelHubTurnGateway(service)
        router = ModelHubRuntimeRouter(service=service, turn_gateway=gateway)
        try:
            with pytest.raises(ModelHubError) as refused:
                await router.resolve_opencode_overlay_launch(SimpleNamespace(launches=()), "shared-model")
        finally:
            await gateway.close()
        assert [blocker.reason for blocker in refused.value.turn_outcome.supply_facts.blockers] == ["credential_expired"]

    asyncio.run(scenario())


@pytest.mark.parametrize("beside_a_broken_one, status, retry_after", [(False, 503, "30"), (True, 409, None)])
def test_a_provider_that_heals_by_itself_keeps_a_status_the_client_replays(
    tmp_path, beside_a_broken_one, status, retry_after,
):
    cooling = _source("src_cooling01", "Cooling", status="cooldown", protocol="anthropic", vendor="anthropic",
                      retry_at=(NOW + timedelta(seconds=30)).isoformat().replace("+00:00", "Z"))
    broken = _needs(_source("src_needsyou1", "Work account", protocol="anthropic", vendor="anthropic"), "oauth_expired")
    service = _service(tmp_path, sources=[broken, cooling] if beside_a_broken_one else [cooling])
    service.now = lambda: NOW

    async def scenario():
        async with _asked(service, "claude", now=lambda: NOW) as response:
            assert (response.status, response.headers.get("Retry-After")) == (status, retry_after)

    asyncio.run(scenario())
