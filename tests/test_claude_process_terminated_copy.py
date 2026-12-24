"""Localized Claude process-termination copy across page and room renderers."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from core.handlers.session_handler import SessionHandler
from core.resource_governance import AgentResourceFailure
from modules.agents.claude_agent import ClaudeAgent
from modules.im import MessageContext
from vibe.i18n import get_translator, t

_REASON = {
    "en": "SIGKILL (signal 9)",
    "zh": "SIGKILL（信号 9）",
}

_EXPECTED = {
    ("en", "page", True): (
        "Claude Code quit unexpectedly (SIGKILL (signal 9)). "
        "The conversation is still here; you can retry."
    ),
    ("zh", "page", True): "Claude Code 意外退出了（SIGKILL（信号 9））。对话还在，可以重试。",
    ("en", "room", True): (
        "Claude Code quit unexpectedly (SIGKILL (signal 9)). "
        "The conversation is still here."
    ),
    ("zh", "room", True): "Claude Code 意外退出了（SIGKILL（信号 9））。对话还在。",
    ("en", "page", False): (
        "Claude Code quit unexpectedly (SIGKILL (signal 9)). "
        "It may not remember what was said before; please send your message again."
    ),
    ("zh", "page", False): (
        "Claude Code 意外退出了（SIGKILL（信号 9））。"
        "它可能不记得前面说过的话，请再发一次消息。"
    ),
    ("en", "room", False): (
        "Claude Code quit unexpectedly (SIGKILL (signal 9)). "
        "It may not remember what was said before; please send your message again."
    ),
    ("zh", "room", False): (
        "Claude Code 意外退出了（SIGKILL（信号 9））。"
        "它可能不记得前面说过的话，请再发一次消息。"
    ),
}

_ABSENT = object()


def _make_client(*, resumable: object = _ABSENT, resource_failure=None):
    attrs: dict[str, object] = {
        "_transport": SimpleNamespace(_process=SimpleNamespace(returncode=-9)),
    }
    if resumable is not _ABSENT:
        attrs["_vibe_claude_resumable"] = resumable
    if resource_failure is not None:
        attrs["_vibe_resource_failure"] = resource_failure
    return SimpleNamespace(**attrs)


def _render_page(lang: str, client) -> str:
    translator = get_translator(lang)
    controller = SimpleNamespace(
        config=SimpleNamespace(language=lang, platform="avibe"),
        claude_sessions={},
        session_handler=SimpleNamespace(_t=translator),
        _t=translator,
    )
    agent = ClaudeAgent.__new__(ClaudeAgent)
    agent.controller = controller
    agent.session_handler = controller.session_handler
    agent.claude_sessions = controller.claude_sessions
    return agent._format_error_notify(
        RuntimeError("Claude process exited"),
        composite_key="ses_1:/tmp",
        client=client,
    )


async def _render_room(lang: str, client, monkeypatch) -> str:
    sent: list[str] = []
    im_client = SimpleNamespace(
        send_message=AsyncMock(side_effect=lambda _ctx, text: sent.append(text)),
        formatter=SimpleNamespace(format_error=lambda text: text),
    )
    controller = SimpleNamespace(
        config=SimpleNamespace(language=lang, platform="slack"),
        im_client=im_client,
        settings_manager=SimpleNamespace(sessions=None),
        session_manager=SimpleNamespace(),
        claude_sessions={"slack_C1:/tmp": client},
        receiver_tasks={},
        stored_session_mappings={},
    )
    handler = SessionHandler(controller)
    handler.cleanup_session = AsyncMock()
    resource_failure = getattr(client, "_vibe_resource_failure", None)
    monkeypatch.setattr(
        "core.handlers.session_handler.observe_agent_resource_pressure",
        lambda _ctrl: resource_failure,
    )
    ctx = MessageContext(user_id="U1", channel_id="C1", platform="slack")
    await handler.handle_session_error(
        "slack_C1:/tmp",
        ctx,
        RuntimeError("Claude process exited"),
        client=client,
    )
    assert len(sent) == 1
    return sent[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("lang", ["en", "zh"])
@pytest.mark.parametrize("surface", ["page", "room"])
@pytest.mark.parametrize("resumable", [True, False])
async def test_claude_process_terminated_three_sentences_both_languages(
    lang: str,
    surface: str,
    resumable: bool,
    monkeypatch,
) -> None:
    client = _make_client(resumable=resumable)
    expected = _EXPECTED[(lang, surface, resumable)]
    if surface == "page":
        assert _render_page(lang, client) == f"❌ {expected}"
    else:
        assert await _render_room(lang, client, monkeypatch) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("lang", ["en", "zh"])
@pytest.mark.parametrize("surface", ["page", "room"])
@pytest.mark.parametrize("flag", [_ABSENT, False, None, "true", 1])
async def test_claude_process_terminated_requires_strict_true_resumable(
    lang: str,
    surface: str,
    flag: object,
    monkeypatch,
) -> None:
    client = _make_client(resumable=flag)
    expected = _EXPECTED[(lang, surface, False)]
    if surface == "page":
        assert _render_page(lang, client) == f"❌ {expected}"
    else:
        assert await _render_room(lang, client, monkeypatch) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("lang", ["en", "zh"])
@pytest.mark.parametrize("surface", ["page", "room"])
@pytest.mark.parametrize("resumable", [True, False])
@pytest.mark.parametrize("kind", ["pids", "memory"])
async def test_claude_process_terminated_keeps_resource_limit_suffix(
    lang: str,
    surface: str,
    resumable: bool,
    kind: str,
    monkeypatch,
) -> None:
    if kind == "pids":
        failure = AgentResourceFailure(kind="pids", message="pids limit", pids_current=12, pids_max=64)
        suffix = t("error.agentPidsLimit", lang, current="12", limit="64")
    else:
        failure = AgentResourceFailure(kind="memory", message="memory limit")
        suffix = t("error.agentMemoryLimit", lang)

    client = _make_client(resumable=resumable, resource_failure=failure)
    base = _EXPECTED[(lang, surface, resumable)]
    if surface == "page":
        assert _render_page(lang, client) == f"❌ {base} {suffix}"
    else:
        assert await _render_room(lang, client, monkeypatch) == f"{base} {suffix}"


def test_old_claude_process_terminated_key_is_removed() -> None:
    for lang in ("en", "zh"):
        assert t("error.claudeProcessTerminated", lang, reason=_REASON[lang]) == "error.claudeProcessTerminated"
