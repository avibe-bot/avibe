"""An answer that broke off stands in the chat once, however short, and only if its Turn ended on it.

Nothing half stands there after a Stop.
"""

import asyncio
import time
from dataclasses import replace

import pytest

from core.agent_core.ai.provider import Done, ProviderError
from core.agent_core.messages import text
from core.reply_enhancer import strip_cut_controls
from storage import topic_list_setting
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
    from vibe.authorization import instance_owner_context

    with harness.engine.connect() as conn:
        groups = agent_activity_service.list_turn_groups(conn, session_id=harness.session_id)["groups"]
        activity = [row["text"] for group in groups for row in agent_activity_service.get_turn_group(
            conn, session_id=harness.session_id, group_id=group["id"], authorization_context=instance_owner_context())["rows"]]
    rows = [row for kind in ("interim", "result", "notify", "error") for row in harness.rows(kind)]
    chat = [row["type"] if row["type"] == "notify" else row["content_text"]
            for row in sorted(rows, key=lambda row: (row["created_at"], row["id"]))]
    return chat, activity


async def test_marked_half_stays_in_activity(engine, session, tmp_path, published, continuation_policy):  # noqa: F811
    from storage import turn_speech
    from tests.test_vibey_agent import _insert_session, _SCOPES

    with engine.begin() as conn:
        _insert_session(conn, 'ses_main', _SCOPES['avibe'])
        topic_list_setting.update_settings(conn, {'enabled': True})
    continuation_policy(initial_delay_s=0)
    h = _Harness(engine, tmp_path, 'avibe', [_cut('Half.', again=False)], session_id='ses_main')
    await h.agent.handle_message(h.request('write'))
    assert _shown(h) == (['notify'], ['Half.'])


@pytest.mark.usefixtures("the_old_way")
@pytest.mark.parametrize("scripts,chat,activity", [
    ([_cut("Half.", again=False)], ["Half.", "notify"], []),
    ([_cut(LONG, again=False)], [LONG, "notify"], []),
    ([_cut("One."), [Done(assistant("Whole."))]], ["Whole."], ["One."]),
    ([_cut(LONG), _cut("Two."), [Done(assistant("Whole."))]], ["Whole."], [LONG, "Two."]),
    ([_cut(LONG), _cut("Two."), _cut(again=False)], ["Two.", "notify"], [LONG]),
    ([_cut("<silent>priv", again=False)], ["notify"], []),
    ([_cut("Half.\n\n<silent>priv", again=False)], ["Half.", "notify"], []),
    ([_cut('Half.\n<envelope subject="Private', again=False)], ["Half.", "notify"], []),
    ([_cut('<envelope subject="Private', again=False)], ["notify"], []),
    ([_cut("One."), _cut("<sil"), _cut(again=False)], ["One.", "notify"], []),
    ([_cut("One."), _cut('<envelope closes="Ship?"/>'), _cut(again=False)], ["One.", "notify"], []),
], ids=["short", "long", "tried_again", "tried_twice", "last_half", "silent", "ends_silent", "ends_in_envelope",
        "only_envelope", "cut_name_after_a_half", "whole_envelope_after_a_half"])
async def test_only_the_half_the_turn_ended_on(
    engine, session, tmp_path, published, continuation_policy, scripts, chat, activity,  # noqa: F811
):
    continuation_policy(initial_delay_s=0)
    harness = _Harness(engine, tmp_path, "avibe", scripts)
    await harness.agent.handle_message(harness.request("write"))
    assert _shown(harness) == (chat, activity)
    assert len(harness.provider.requests) == len(scripts)


@pytest.mark.parametrize("cut,shown", [
    ("Hi.\n<silent>secret", "Hi."), ("<silent>a</silent>Hi.", "Hi."), ("Hi.\n<silent", "Hi."), ("Hi. <si", "Hi."),
    ("Hi.<silent>a</sil", "Hi."), ("Hi.\n</Silent", "Hi."), ('Hi.\n<envelope subject="a > b', "Hi."),
    ('Hi.\n<envelope subject="a" /', "Hi."), ("Hi.\n<enve", "Hi."), ('<envelope subject="a"', ""),
    ('Hi.\n<silent\nreason="secret', "Hi."), ('Hi.\n<envelope\nsubject="secret', "Hi."),
    ('Hi.\n<envelope subject="one\nsecret', "Hi."), ('Hi.\n<envelope subject="fix /> secret', "Hi."),
    ('Hi.\n<envelope subject="/>" when="secret', "Hi."), ('Hi.\n<ENVELOPE subject="secret', "Hi."),
    # Not well-formed: gone to the end, whatever follows.
    ('Hi.\n<silent x <b secret', "Hi."), ('Hi.\n<envelope subject="a">secret</envelope>\nsecret', "Hi."),
    ("Hi.\n<envelope subject='/> secret'/> secret", "Hi."), ('Hi.\n<envelope>\n\nsecret', "Hi."),
    ('<envelope subject="a"/>\nHi.\n<envelope when="secret', '<envelope subject="a"/>\nHi.'),
    # What a whole envelope quotes opens nothing: cut there, its first words would show.
    ('Hi.\n<envelope subject="secret <envelope x"/>', 'Hi.\n<envelope subject="secret <envelope x"/>'),
    ('Hi.\n<envelope subject="secret <silent"/>\n<silent>b', "Hi."),
    # Not ours, not cut, or code: the text stays as written.
    ("if a < b", "if a < b"), ("if a <b and c", "if a <b and c"), ("if a <s", "if a <s"),
    ("x <e", "x <e"), ("Use <details", "Use <details"),
    ("<envelope-icon> and", "<envelope-icon> and"), ("silent, envelope", "silent, envelope"),
    ('Hi.\n<envelope subject="a"/>', 'Hi.\n<envelope subject="a"/>'), ("Write `<silent>` and", "Write `<silent>` and"),
    ("```\n<envelope subject", "```\n<envelope subject"), ("Hi.", "Hi."), ("", ""),
])
def test_a_control_cut_in_the_middle_is_not_shown(cut, shown):
    assert strip_cut_controls(cut) == shown


@pytest.mark.parametrize("opening", ["it`s done. ", "See `x ", "Use `"])
def test_a_stray_backtick_never_discloses_private_attributes_or_body(opening):
    assert strip_cut_controls(opening + '<envelope to="bob" subject="hidden">secret') == opening.rstrip()


def test_no_cut_shows_a_word_from_inside_a_control():
    for control in ('<silent>secret</silent>', '<silent\nreason="secret">secret</silent>',
                    '<envelope subject="fix /> secret" when="secret"/>', '<envelope\nsubject="secret"/>'):
        whole = f"Hi.\n{control}"
        for end in range(len("Hi.\n<") + 2, len(whole)):
            assert strip_cut_controls(whole[:end]) == "Hi.", whole[:end]
    # Many beginnings cost no more than their length.
    started = time.monotonic()
    whole = '<envelope subject="a"/> ' * 20_000
    assert strip_cut_controls(whole + "<envelope x") == whole.rstrip() and time.monotonic() - started < 10


@pytest.mark.parametrize("half", ["Half.", LONG], ids=["short", "long"])
async def test_a_stop_in_the_middle_of_an_answer_leaves_no_half(
    engine, session, tmp_path, published, half,  # noqa: F811
):
    writing = asyncio.Event()

    async def until_stopped(request, cancel):
        writing.set()
        await cancel.wait()
        yield ProviderError("aborted", "stopped", False, partial=AssistantMessage((text(half),), ORIGIN, "aborted"))

    harness = _Harness(engine, tmp_path, "avibe", [until_stopped])
    request = harness.request("write")
    running = asyncio.create_task(harness.agent.handle_message(request))
    await asyncio.wait_for(writing.wait(), 5)
    assert await harness.agent.handle_stop(request)
    await asyncio.wait_for(running, 5)
    # The loop hands over no answer that a Stop cut, so the steps hold none either.
    assert _shown(harness) == ([], []) and harness.controller.terminals[0]["settled_by"] == "stopped"


@pytest.mark.parametrize("half", ["Half.", LONG], ids=["short", "long"])
async def test_a_stop_while_waiting_to_try_again_leaves_no_half(
    engine, session, tmp_path, published, continuation_policy, half,  # noqa: F811
):
    continuation_policy(initial_delay_s=60, max_delay_s=60, max_elapsed_s=120)
    harness = _Harness(engine, tmp_path, "avibe", [_cut(half)])
    request = harness.request("write")
    running = asyncio.create_task(harness.agent.handle_message(request))
    run = None
    while run is None or run.continuation_started_at is None:  # Waiting to try again, not still breaking off.
        await asyncio.sleep(0.01)
        run = getattr(harness.agent._runtimes.get(SESSION), "run", None)
    assert await harness.agent.handle_stop(request)
    await asyncio.wait_for(running, 5)
    assert _shown(harness) == ([], [half]) and harness.controller.terminals[0]["settled_by"] == "stopped"


async def test_a_clean_end_without_an_answer_leaves_the_half_in_activity(
    engine, session, tmp_path, published, continuation_policy, monkeypatch,  # noqa: F811
):
    from core.agent_core.agent.events import RunEnded
    from core.agent_core.agent.loop import Agent

    resume = Agent.resume

    async def ends_by_design(self, *args, **kwargs):
        async for event in resume(self, *args, **kwargs):
            yield replace(event, reason="ended_by_hook", cause=None) if isinstance(event, RunEnded) else event

    monkeypatch.setattr(Agent, "resume", ends_by_design)
    continuation_policy(initial_delay_s=0)
    harness = _Harness(engine, tmp_path, "avibe", [_cut("Half."), _cut(again=False)])
    await harness.agent.handle_message(harness.request("write"))
    assert _shown(harness) == ([], ["Half."]) and not harness.controller.terminals[0]["is_error"]


@pytest.mark.usefixtures("the_old_way")
async def test_a_room_still_gets_each_text_once(
    engine, session, tmp_path, published, continuation_policy,  # noqa: F811
):
    continuation_policy(initial_delay_s=0)
    harness = _Harness(engine, tmp_path, "telegram", [_cut("One."), _cut("Two."), [Done(assistant("Whole."))]])
    harness.controller.im_client.supports_message_editing = lambda context=None: False
    await harness.agent.handle_message(harness.request("write"))
    assert harness.controller.im_client.sent == ["One.", "Two.", "Whole."] and not harness.rows("interim")
