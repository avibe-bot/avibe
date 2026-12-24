"""Localized Claude interrupt-failure notices in handle_stop."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from modules.agents.base import AgentRequest
from tests.test_claude_receiver_result_settle import _build_agent
from vibe.i18n import get_translator

EXPECTED = {
    "en": "Claude couldn't be interrupted; it is still on the earlier work.",
    "zh": "没能打断 Claude，它还在做前一件事。",
}


def _make_request(key: str, platform_specific=None):
    context = SimpleNamespace(
        user_id="U1",
        channel_id="C1",
        platform_specific=platform_specific if platform_specific is not None else {},
    )
    return AgentRequest(
        context=context,
        message="",
        user_message="",
        working_path="/tmp",
        base_session_id="ses_claude",
        composite_session_id=key,
        session_key="ses_claude",
    )


def _client_for(mode: str):
    if mode == "unsupported":
        return SimpleNamespace()
    return SimpleNamespace(interrupt=AsyncMock(side_effect=TimeoutError("interrupt timeout")))


def _emitted_notice_text(agent) -> str:
    agent.controller.emit_agent_message.assert_awaited_once()
    call = agent.controller.emit_agent_message.await_args
    assert call.args[1] == "notify"
    return call.args[2]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["interrupt_failed", "unsupported"])
@pytest.mark.parametrize("lang", ["en", "zh"])
@pytest.mark.parametrize("source", ["session_handler_t", "controller_t", "config_language"])
async def test_claude_interrupt_failure_notice_localized(
    mode: str,
    lang: str,
    source: str,
) -> None:
    agent = _build_agent([])
    if source == "session_handler_t":
        agent.session_handler._t = get_translator(lang)
    elif source == "controller_t":
        agent.controller._t = get_translator(lang)
    else:
        agent.controller.config.language = lang

    key = "ses_claude:/tmp"
    agent.claude_sessions[key] = _client_for(mode)
    request = _make_request(key)

    assert await agent.handle_stop(request) is False
    assert request.stop_failure_reason == mode
    assert _emitted_notice_text(agent) == EXPECTED[lang]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["interrupt_failed", "unsupported"])
async def test_claude_interrupt_failure_falls_back_to_english_when_language_lookup_fails(
    mode: str,
) -> None:
    agent = _build_agent([])

    def _boom(*_args, **_kwargs):
        raise RuntimeError("language config unreadable")

    class _BrokenConfig:
        @property
        def language(self):
            raise RuntimeError("broken language property")

    agent.session_handler._t = _boom
    agent.controller._t = _boom
    agent.controller.config = _BrokenConfig()

    key = "ses_claude:/tmp"
    agent.claude_sessions[key] = _client_for(mode)
    request = _make_request(key)

    assert await agent.handle_stop(request) is False
    assert request.stop_failure_reason == mode
    assert _emitted_notice_text(agent) == EXPECTED["en"]
