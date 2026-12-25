"""An answer that broke off stands in the chat once, however short, and only if its Turn ended on it."""

import asyncio

import pytest

from core.agent_core.ai.provider import Done, ProviderError
from core.agent_core.messages import text
from storage import agent_activity_service
from tests.agent_core.fakes import assistant
from tests.test_vibey_agent import (  # noqa: F401
    ORIGIN, SESSION, AssistantMessage, _Harness, continuation_policy, engine, published, session,
)

LONG = "\n".join(f"Point {n}." for n in range(1, 8))


def _cut(half=None, *, again=True):
    partial = AssistantMessage((text(half),), ORIGIN, "error") if half else None
    return [ProviderError("network", "connection lost", False, partial=partial, continuable=again)]


def _shown(harness):
    """The chat's own rows of the Turn, in order, and what Activity shows after a reload."""
    with harness.engine.connect() as conn:
        groups = agent_activity_service.list_turn_groups(conn, session_id=SESSION)["groups"]
        activity = [row["text"] for group in groups for row in agent_activity_service.get_turn_group(
            conn, session_id=SESSION, group_id=group["id"])["rows"]]
    rows = [row for kind in ("interim", "result", "notify", "error") for row in harness.rows(kind)]
    chat = [row["type"] if row["type"] == "notify" else row["content_text"]
            for row in sorted(rows, key=lambda row: (row["created_at"], row["id"]))]
    return chat, activity


@pytest.mark.parametrize("scripts,chat,activity", [
    ([_cut("Half.", again=False)], ["Half.", "notify"], []),
    ([_cut(LONG, again=False)], [LONG, "notify"], []),
    ([_cut("One."), [Done(assistant("Whole."))]], ["Whole."], ["One."]),
    ([_cut(LONG), _cut("Two."), [Done(assistant("Whole."))]], ["Whole."], [LONG, "Two."]),
    ([_cut(LONG), _cut("Two."), _cut(again=False)], ["Two.", "notify"], [LONG]),
    ([_cut("<silent>priv", again=False)], ["notify"], []),
], ids=["short", "long", "tried_again", "tried_twice", "last_half", "silent"])
async def test_only_the_half_the_turn_ended_on(
    engine, session, tmp_path, published, continuation_policy, scripts, chat, activity,  # noqa: F811
):
    continuation_policy(initial_delay_s=0)
    harness = _Harness(engine, tmp_path, "avibe", scripts)
    await harness.agent.handle_message(harness.request("write"))
    assert _shown(harness) == (chat, activity)
    assert len(harness.provider.requests) == len(scripts)


async def test_a_stop_while_waiting_to_try_again_keeps_the_half(
    engine, session, tmp_path, published, continuation_policy,  # noqa: F811
):
    continuation_policy(initial_delay_s=60, max_delay_s=60, max_elapsed_s=120)
    harness = _Harness(engine, tmp_path, "avibe", [_cut("Half.")])
    request = harness.request("write")
    running = asyncio.create_task(harness.agent.handle_message(request))
    while not harness.rows("assistant"):
        await asyncio.sleep(0.01)
    assert await harness.agent.handle_stop(request)
    await asyncio.wait_for(running, 5)
    assert _shown(harness) == (["Half."], []) and harness.controller.terminals[0]["settled_by"] == "stopped"


async def test_a_room_still_gets_each_text_once(
    engine, session, tmp_path, published, continuation_policy,  # noqa: F811
):
    continuation_policy(initial_delay_s=0)
    harness = _Harness(engine, tmp_path, "telegram", [_cut("One."), _cut("Two."), [Done(assistant("Whole."))]])
    harness.controller.im_client.supports_message_editing = lambda context=None: False
    await harness.agent.handle_message(harness.request("write"))
    assert harness.controller.im_client.sent == ["One.", "Two.", "Whole."] and not harness.rows("interim")
