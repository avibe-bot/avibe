"""A Codex chat its own sign-in cannot read any more goes on through the Hub, and only that chat (openai/codex#13724)."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from core.handlers.model_hub.turn_gateway import ModelHubTurnGateway
from modules.agents.codex.event_handler import CodexEventHandler
from modules.agents.model_hub import ModelHubLaunch, ModelHubRuntimeRouter
from modules.agents.native_failure import codex_history_refused
from tests.test_codex_provider_change import HUB, OWN, codex_chat  # noqa: F401
from tests.test_model_hub_l3 import _canonicalize_fixed_test_routes, _service, _source
from tests.test_model_hub_needs_person_launch import _needs
from tests.test_vibey_agent import engine, session  # noqa: F401


def _refusal(code="invalid_encrypted_content"):
    return {"message": json.dumps({"error": {
        "message": "Encrypted content organization_id did not match the target organization.", "code": code}})}


@pytest.fixture
def returning_chat(codex_chat):  # noqa: F811
    """The own sign-in is well again, so the route goes back to it, and it refuses what the Hub added."""

    def build(*, refusal=None, mode="hub", hub_serves=True):
        chat, agent, _store = codex_chat(began_on=HUB, now_on=OWN)
        handler, answer, chat.preferred = CodexEventHandler(agent), agent._start_turn, []

        async def resolve(_backend, model, *, prefer_hub=False, **_kwargs):
            chat.preferred.append(prefer_hub)
            on_hub = mode == "hub" and prefer_hub and hub_serves
            chat.now_on = HUB if on_hub else OWN
            return ModelHubLaunch(backend="codex", channel="hub" if on_hub else "native_cli" if mode == "hub" else "direct",
                                  requested_model=model, target_model=model, runtime_model=model, source_id="src_one00001")

        async def start_turn(transport, request, thread_id, *, developer_instructions=None):
            if chat.now_on == OWN:
                error = refusal or _refusal()
                await handler._record_model_hub_native_failure(request.context, error["message"], error, thread_id)
            return await answer(transport, request, thread_id)

        chat.controller.model_hub_runtime = SimpleNamespace(resolve=resolve)
        agent._start_turn = start_turn
        return chat, agent

    return build


def _say(chat, *words):
    async def scenario():
        for text in words:
            await chat.say(text)
        await chat.gateway.close()

    asyncio.run(scenario())
    return [chat.threads[thread] for thread in chat.turns_on]


@pytest.mark.usefixtures("the_old_way")
def test_after_one_refusal_the_chat_goes_on_through_the_hub_and_stays(returning_chat):
    """MH-CODEX-MOVE-003."""
    chat, agent = returning_chat()
    assert _say(chat, "refused", "answered", "answered too") == [OWN, HUB, HUB]
    assert chat.preferred == [False, True, True] and len(chat.forks) == 2
    # The other chats keep the own sign-in: what is remembered is this chat's thread and the copy made of it.
    assert agent._hub_only_threads == {"thread-1", "thread-2"}


@pytest.mark.usefixtures("the_old_way")
@pytest.mark.parametrize("refusal", [_refusal("invalid_value"), {"message": "invalid_encrypted_content"}, {}])
def test_another_error_never_moves_a_chat_off_the_own_sign_in(returning_chat, refusal):
    if not refusal:
        assert not codex_history_refused({}) and not codex_history_refused(None)
        return
    chat, agent = returning_chat(refusal=refusal)
    assert _say(chat, "one", "two") == [OWN, OWN]
    assert not agent._hub_only_threads


@pytest.mark.usefixtures("the_old_way")
def test_a_person_who_chose_the_own_sign_in_is_not_overruled(returning_chat):
    chat, agent = returning_chat(mode="direct")
    assert _say(chat, "one", "two") == [OWN, OWN]
    assert not agent._hub_only_threads


@pytest.mark.parametrize("case, channel", [
    ("a hub source serves", "hub"), ("it needs the person", "native_cli"), ("none on the route", "native_cli"),
    ("codex uses its own sign-in", "direct"),
])
def test_the_hub_is_preferred_only_where_a_source_of_the_route_can_serve(tmp_path, case, channel):
    own = _source("src_native001", "Own sign-in", channel="native_cli")
    beside = _source("src_beside001", "Work account")
    if case == "it needs the person":
        _needs(beside, "oauth_expired")
    service = _service(tmp_path, sources=[own] if case == "none on the route" else [own, beside])
    model = _canonicalize_fixed_test_routes(service)["codex"]
    if channel == "direct":
        service.store.config.agents["codex"].mode = "direct"

    async def scenario():
        gateway = ModelHubTurnGateway(service)
        router = ModelHubRuntimeRouter(service=service, turn_gateway=gateway, native_cli_ready=lambda _backend: True)
        try:
            other = await router.resolve("codex", model, process_scope="one", turn_id="turn-other")
            this = await router.resolve("codex", model, process_scope="two", turn_id="turn-this", prefer_hub=True)
            return other.channel, this.channel
        finally:
            await gateway.close()

    # Another chat at the same moment stays on the own sign-in.
    assert asyncio.run(scenario()) == ("direct" if channel == "direct" else "native_cli", channel)
