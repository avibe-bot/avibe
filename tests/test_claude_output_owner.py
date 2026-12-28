"""MESSAGE-DELIVERY-002/003: one Claude SDK stream, different delivery owners."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from modules.agents.base import AgentRequest
from modules.im import MessageContext
from tests.test_claude_agent_initiated_turn import (
    _ActivityDeliveryClient,
    _build_agent,
    _install_activity_dispatcher,
)
from tests.test_claude_result_provenance import (
    AssistantMessage,
    ResultMessage,
    TaskNotificationMessage,
    TaskStartedMessage,
    _agent,
    _ToolcallFormatter,
)

HUMAN = ("C", "thread", "person")
POST = ("C", None, "scheduled")
OTHER = ("D", "elsewhere", "scheduled")


def _context(target, number):
    payload = {"agent_session_id": "session", "turn_token": f"turn-{number}"}
    channel, thread, user = target
    if target != HUMAN:
        payload.update(
            turn_source="scheduled",
            task_trigger_kind="scheduled",
            delivery_key_external=f"discord::channel::{channel}",
            delivery_override={"channel_id": channel, "thread_id": thread, "user_id": user},
        )
    return MessageContext(user, "C", "discord", "thread", str(number), payload)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "turns,late",
    [
        ([POST], None),
        ([HUMAN, POST], None),
        ([HUMAN], None),
        ([POST, HUMAN], None),
        ([POST, OTHER], None),
        ([HUMAN, HUMAN], None),
        ([HUMAN, POST], "matched"),
        ([HUMAN, POST], "activity"),
        ([POST, HUMAN], "activity"),
        ([OTHER, POST], "activity"),
        ([POST], "unsolicited"),
        ([POST, HUMAN], "promoted"),
        ([POST, HUMAN], "promoted-wake"),
        ([HUMAN], "backgrounded-wake"),
        ([HUMAN], "marked-program"),
        ([HUMAN], "unmarked-program"),
        ([POST, HUMAN], "failure"),
        ([HUMAN, POST, HUMAN], "quiet"),
        ([POST, HUMAN], "file"),
    ],
)
async def test_output_owner(turns, late, tmp_path):
    agent, service = _build_agent()
    del agent._adopt_pending_turn_token  # Exercise the real receiver's adoption.
    agent._get_formatter = lambda _: _ToolcallFormatter()
    sent = []
    uploads = []
    cleanups = []
    attachment = tmp_path / "answer.txt"
    if late == "file":
        attachment.write_text("details")

    class Transport(_ActivityDeliveryClient):
        async def upload_file_from_path(self, context, *, file_path, title):
            uploads.append((file_path, context.thread_id, context.message_id))
            return "file-id"

        async def send_message(self, context, text, **kwargs):
            if context.platform_specific.get("close_after"):
                cleanups.append(context.platform_specific.get("_close_after_backend_cleanup"))
            sent.append((text, (context.channel_id, context.thread_id, context.user_id), context.message_id))
            return await super().send_message(context, text, **kwargs)

    _install_activity_dispatcher(agent, Transport())
    agent.controller.session_turns.on_terminal_result = lambda *a, **kw: None
    key = "session:/work"
    contexts = [_context(target, i) for i, target in enumerate(turns)]
    if late == "quiet":
        contexts[1].platform_specific["suppress_delivery"] = True
    if late in ("promoted", "promoted-wake"):
        contexts[0].platform_specific["suppress_delivery"] = True
    if late == "marked-program":
        contexts[0].platform_specific.update(speaks_by_send=True, vibe_agent_backend="claude")
    visibility = "background" if late == "backgrounded-wake" else "foreground"
    agent.sessions = SimpleNamespace(get_agent_session_by_id=lambda sid: {"visibility": visibility})

    async def frames():
        for i, context in enumerate(contexts):
            request = AgentRequest(context, "ask", "ask", "/work", "session", key, "discord::C")
            agent._pending_requests.setdefault(key, []).append(request)
            if late == "matched" and i == 1:
                context.platform_specific["close_after"] = True
                yield AssistantMessage(_agent("tool", "check"))
                yield TaskStartedMessage("build", tool_use_id="tool")
                yield TaskNotificationMessage("build", "done")
            if (late == "activity" and i == 0) or (late == "promoted" and i == 1):
                yield AssistantMessage(_agent("tool", "check"))
                yield TaskStartedMessage("background", tool_use_id="tool")
            result = ResultMessage(f"answer {i}", origin={"kind": "human"})
            if late == "file" and i == 1:
                result.result += f"\n[details]({attachment.as_uri()})"
            if late == "failure" and i == 1:
                result.subtype = "error_during_execution"
                result.errors = ["transport failed"]
            yield result
        if late in ("activity", "promoted"):
            yield TaskNotificationMessage("background", "done")
            yield ResultMessage("finished", origin={"kind": "task-notification"})
        if late in ("unsolicited", "promoted-wake", "backgrounded-wake"):
            yield ResultMessage("wake", origin={"kind": "wakeup"})
        if late in ("marked-program", "unmarked-program"):
            yield ResultMessage("program continues")

    with (
        patch("core.message_dispatcher.persist_agent_message", return_value=None) as persist,
        patch("core.message_dispatcher.agent_message_exists", return_value=False),
        patch("core.message_dispatcher.persist_silent_terminal"),
    ):
        await agent._receive_messages(SimpleNamespace(receive_messages=frames), "session", "/work", contexts[0])
    expected = [(f"answer {i}", target, str(i)) for i, target in enumerate(turns)]
    if late == "activity":
        expected.append(("finished", turns[0], "0"))
    if late in ("promoted", "promoted-wake"):
        expected.pop(0)
    if late == "promoted":
        expected.append(("finished", HUMAN, "1"))
    if late in ("unsolicited", "promoted-wake"):
        expected.append(("wake", ("C", "thread", "scheduled"), None))
    if late == "marked-program":
        assert any(call.args[1:3] == ("assistant", "program continues") for call in persist.await_args_list)
        expected.clear()
    if late == "unmarked-program":
        expected.append(("program continues", HUMAN, None))
    if late == "failure":
        expected[-1] = ("❌ Claude error: answer 1", HUMAN, "1")
    if late == "quiet":
        expected.pop(1)
    if late == "file":
        expected[-1] = ("answer 1\ndetails", HUMAN, "1")
        assert uploads == [(str(attachment), "thread", "1")]
    if late == "matched":
        assert len(cleanups) == 1 and cleanups[0].is_set()
        assert not service.activities.has_completed_output("claude", key)
    assert sent == expected
