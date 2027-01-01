"""Live recovery changes status only; it never emits a chat notification."""

import asyncio
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import aiohttp
import pytest

from core.handlers.model_hub.adapter import RawOutcomeKind
from core.handlers.model_hub.turn_gateway import ModelHubTurnGateway
from core.model_hub_progress import (
    only_waits_for_the_engine,
    publish_recovery_changed,
    recovery_snapshot,
    recovery_status_text,
    waits_for_the_engine,
)
from core.session_turns import SessionTurnManager, Turn
from tests.test_model_hub_l3 import _outcome
from tests.test_model_hub_retry_policy import clock_service


NOW = datetime(2026, 9, 9, 4, 30, tzinfo=timezone.utc)


def snapshot(**overrides):
    return {
        "request_id": "request-exact",
        "phase": "waiting",
        "attempt_count": 1,
        "started_at": (NOW - timedelta(seconds=5)).isoformat(),
        "window_end": (NOW + timedelta(seconds=115)).isoformat(),
        "source_id": "src_unprinted",
        "reason": "server_error",
        "next_eligible_at": (NOW + timedelta(seconds=25)).isoformat(),
        **overrides,
    }


def controller_for(rows):
    return SimpleNamespace(
        model_hub_turn_gateway=SimpleNamespace(
            correlation=SimpleNamespace(recovery_snapshot=Mock(return_value=rows)),
        ),
    )


@pytest.mark.parametrize("language", ["en", "zh"])
def test_progress_uses_relative_time_after_debounce(language):
    controller = controller_for([snapshot()])
    text = recovery_status_text(controller, "turn-exact", language, now=NOW)
    assert "25" in text
    assert "src_unprinted" not in text and "2026" not in text
    assert recovery_status_text(
        controller, "turn-exact", language, now=NOW - timedelta(milliseconds=1),
    ) is None
    # Reload reads the original start rather than starting a new debounce.
    assert recovery_status_text(
        controller, "turn-exact", language, now=NOW + timedelta(seconds=10),
    ) is not None


@pytest.mark.parametrize("deadline", [None, "invalid", (NOW - timedelta(seconds=1)).isoformat()])
def test_deadline_expiry_is_not_recovery(deadline):
    controller = controller_for([snapshot(next_eligible_at=deadline)])
    text = recovery_status_text(controller, "turn-exact", "en", now=NOW)
    assert text == "Waiting for the next model attempt…"
    assert "recovered" not in text


def test_a_first_engine_that_is_still_fetched_is_told_in_its_own_words():
    controller = controller_for([snapshot(reason="engine_missing", source_id=None, next_eligible_at=None)])
    assert "still downloading" in recovery_status_text(controller, "turn-exact", "en", now=NOW)
    assert "还在下载" in recovery_status_text(controller, "turn-exact", "zh", now=NOW)

    # Just before ten minutes it keeps the initial waiting wording.
    at_9m59s = NOW - timedelta(seconds=5) + timedelta(seconds=599)
    assert recovery_status_text(controller, "turn-exact", "en", now=at_9m59s) == (
        "What the models need is still downloading. This message is answered by itself afterwards."
    )
    assert recovery_status_text(controller, "turn-exact", "zh", now=at_9m59s) == (
        "模型要用的组件还在下载，下载好以后会自动回复这条消息。"
    )

    # At ten minutes it switches to the longer-than-usual wording while still waiting.
    at_10m = NOW - timedelta(seconds=5) + timedelta(minutes=10)
    assert recovery_status_text(controller, "turn-exact", "en", now=at_10m) == (
        "The download is taking longer than usual and is still being retried. You can check your connection, or stop this message."
    )
    assert recovery_status_text(controller, "turn-exact", "zh", now=at_10m) == (
        "下载比平时久，还在自动重试。可以检查一下网络，也可以先停止这条消息。"
    )


def test_an_engine_that_is_replaced_is_told_in_its_own_words():
    controller = controller_for([snapshot(reason="engine_is_replaced", source_id=None, next_eligible_at=None)])
    assert recovery_status_text(controller, "turn-exact", "zh", now=NOW) == "正在更换模型要用的组件，一般几分钟，换好以后会自动回复这条消息。"
    assert "is replacing a component" in recovery_status_text(controller, "turn-exact", "en", now=NOW)
    assert "比平时久" in recovery_status_text(controller, "turn-exact", "zh", now=NOW + timedelta(minutes=10))


@pytest.mark.parametrize("seconds,in_chinese,in_english", [
    (1190, "20 分钟后再试。", "tried again in 20 min,"), (86400, "24 小时内会再试。", "within 24 hours"),
    (-1, "很快会再试。", "tried again soon"),
])
def test_an_engine_that_does_not_start_is_told_with_its_next_try(seconds, in_chinese, in_english):
    at = (NOW + timedelta(seconds=seconds)).isoformat()
    controller = controller_for([snapshot(reason="engine_does_not_start", source_id=None, next_eligible_at=at)])
    assert in_chinese in recovery_status_text(controller, "turn-exact", "zh", now=NOW)
    assert in_english in recovery_status_text(controller, "turn-exact", "en", now=NOW)


@pytest.mark.parametrize("reason,only", [("engine_does_not_start", True), ("rate_limited", False), (None, False)])
def test_a_try_that_could_take_avibe_down_sees_whose_work_it_would_interrupt(reason, only):
    from core.update_checker import UpdateChecker

    controller = controller_for([snapshot(reason=reason)] if reason else [])
    checker = SimpleNamespace(controller=controller)
    assert waits_for_the_engine(controller) == {}  # Nobody works.
    assert not UpdateChecker._waits_for_the_engine(checker)
    turn = SimpleNamespace(
        task=SimpleNamespace(done=lambda: False), context=SimpleNamespace(platform_specific={"turn_token": "turn-exact"}),
    )
    controller.session_turns = SimpleNamespace(in_flight={"ses-1": turn})
    assert waits_for_the_engine(controller) == {"ses-1": only}
    assert UpdateChecker._waits_for_the_engine(checker) is only  # The new version may bring an engine that starts.
    controller.scheduled_task_service = SimpleNamespace(commands_running=1)  # A backup.
    assert not UpdateChecker._waits_for_the_engine(checker) and not only_waits_for_the_engine(controller)
    controller.scheduled_task_service.commands_running = 0
    assert only_waits_for_the_engine(controller) is only
    turn.task.done = lambda: True
    assert waits_for_the_engine(controller) == {}


@pytest.mark.parametrize("minutes", [0, 11])
def test_a_full_disk_is_named_and_not_the_connection(minutes):
    controller = controller_for([snapshot(reason="engine_has_no_room", source_id=None, next_eligible_at=None)])
    now = NOW + timedelta(minutes=minutes)
    assert recovery_status_text(controller, "turn-exact", "en", now=now) == (
        "This computer's disk is full, so what the models need does not fit. Free some space and the answer goes on by itself."
    )
    assert recovery_status_text(controller, "turn-exact", "zh", now=now) == (
        "这台电脑的磁盘满了，模型要用的组件装不下。腾出一些空间，会自动接着回答。"
    )


def test_attempting_and_cleared_progress():
    controller = controller_for([snapshot(phase="attempting", next_eligible_at=None)])
    assert recovery_status_text(controller, "turn-exact", "en", now=NOW) == (
        "Retrying the model request…"
    )
    controller.model_hub_turn_gateway.correlation.recovery_snapshot.return_value = []
    assert recovery_status_text(controller, "turn-exact", "en", now=NOW) is None


@pytest.mark.parametrize("row", [
    snapshot(started_at="invalid"),
    snapshot(started_at=None),
    snapshot(started_at=(NOW + timedelta(seconds=30)).isoformat()),
    snapshot(phase="unknown"),
])
def test_unusable_progress_keeps_normal_working_indicator(row):
    assert recovery_status_text(controller_for([row]), "turn-exact", "en", now=NOW) is None


def test_no_turn_or_gateway_has_no_snapshot():
    controller = controller_for([snapshot()])
    assert recovery_snapshot(controller, None) == []
    controller.model_hub_turn_gateway.correlation.recovery_snapshot.assert_not_called()
    assert recovery_snapshot(SimpleNamespace(), "turn-exact") == []


def test_only_the_exact_live_session_gets_read_invalidation():
    """MH-RETRY-PROGRESS-001: material recovery updates invalidate only their live Session."""
    def entry(turn_id, done=False):
        return SimpleNamespace(
            context=SimpleNamespace(platform_specific={"turn_token": turn_id}),
            task=SimpleNamespace(done=lambda: done),
        )

    controller = SimpleNamespace(session_turns=SimpleNamespace(in_flight={
        "ses-live": entry("turn-exact"),
        "ses-peer": entry("turn-peer"),
        "ses-old": entry("turn-exact", done=True),
    }))
    with patch("core.inbox_events.bus.publish") as publish:
        publish_recovery_changed(controller, "turn-exact")
    publish.assert_called_once_with(
        "session.activity", {"session_id": "ses-live", "event": "model_recovery"},
    )


def _empty_turn_state_engine():
    conn = Mock()
    conn.dialect.has_table.return_value = False
    conn.execute.return_value.mappings.return_value.all.return_value = []
    return SimpleNamespace(connect=lambda: nullcontext(conn))


def test_turn_state_reads_recovery_only_for_its_current_live_owner():
    rows = [snapshot()]
    controller = controller_for(rows)
    context = SimpleNamespace(platform_specific={
        "turn_token": "turn-exact",
        "agent_session_target": {"agent_backend": "codex"},
    })
    manager = SessionTurnManager(controller=controller)
    manager._engine = _empty_turn_state_engine()
    manager.in_flight["ses-live"] = Turn(
        task=SimpleNamespace(done=lambda: False), context=context,
    )
    with patch("core.session_turns.delivery_store.count_queued", return_value=0) as count:
        state = manager.turn_state("ses-live")
    count.assert_called_once()
    assert state["in_flight"] is True
    assert state["model_recovery"] == rows
    reader = controller.model_hub_turn_gateway.correlation.recovery_snapshot
    reader.assert_called_once_with("turn-exact")

    manager.in_flight.clear()
    reader.reset_mock()
    with patch("core.session_turns.delivery_store.count_queued", return_value=0) as count:
        state = manager.turn_state("ses-live")
    count.assert_called_once()
    assert "model_recovery" not in state
    reader.assert_not_called()


@pytest.mark.parametrize("ending", ["success", "stop"])
async def test_http_recovery_reaches_live_turn_state_and_clears_without_chat(tmp_path, ending):
    """MH-RETRY-PROGRESS-001: gateway producer -> registry callback -> Session read."""
    service, clock = clock_service(tmp_path, outcomes=[
        _outcome(RawOutcomeKind.HTTP_ERROR, source_id="src_recovery01", status=503),
        _outcome(RawOutcomeKind.SUCCESS, source_id="src_recovery01"),
    ])
    waiting, release = asyncio.Event(), asyncio.Event()

    async def controlled_wait(delay):
        clock.advance(5)
        waiting.set()
        await release.wait()
        clock.advance(delay - 5)

    service.recovery.sleep = controlled_wait
    gateway = ModelHubTurnGateway(service)
    controller = SimpleNamespace(model_hub_turn_gateway=gateway, emit_agent_message=AsyncMock())
    manager = SessionTurnManager(controller=controller)
    controller.session_turns = manager
    manager._engine = _empty_turn_state_engine()
    context = SimpleNamespace(platform_specific={
        "turn_token": "turn-progress", "agent_session_target": {"agent_backend": "codex"},
    })
    gateway.correlation.on_recovery_changed = lambda turn: publish_recovery_changed(controller, turn)
    base, token = await gateway.endpoint(
        "codex", process_scope="fixture-progress", turn_id="turn-progress",
        requested_model_id="shared-model", resolved_model_id="shared-model", source_id="src_recovery01",
    )
    request_task = None
    try:
        with (
            patch("core.inbox_events.bus.publish") as publish,
            patch("core.session_turns.delivery_store.count_queued", return_value=0) as count,
        ):
            async with aiohttp.ClientSession(trust_env=False, timeout=aiohttp.ClientTimeout(total=5)) as client:
                async def post():
                    async with client.post(
                        f"{base}/v1/responses", headers={"Authorization": f"Bearer {token}"},
                        json={"model": "shared-model", "stream": False},
                    ) as response:
                        await response.read()
                        return response.status

                request_task = asyncio.create_task(post())
                manager.in_flight["ses-live"] = Turn(task=request_task, context=context)
                await asyncio.wait_for(waiting.wait(), 2)
                row, = manager.turn_state("ses-live")["model_recovery"]
                count.assert_called_once()
                assert row["phase"] == "waiting" and row["attempt_count"] == 1
                assert row["request_id"] and row["source_id"] == "src_recovery01"
                assert recovery_status_text(controller, "turn-progress", "en", now=clock.now()) == (
                    "Waiting to retry the model request in about 25s"
                )
                assert not request_task.done() and len(service.adapter.invocations) == 1
                if ending == "success":
                    release.set()
                    assert await asyncio.wait_for(request_task, 2) == 200
                else:
                    drain = gateway.finalize_turn("turn-progress", settled_by="stopped", finish=lambda: None)
                    assert drain is not None
                    await asyncio.wait_for(drain, 2)
                    assert len(service.adapter.invocations) == 1
                    await asyncio.gather(request_task, return_exceptions=True)
                assert gateway.correlation.recovery_snapshot("turn-progress") == []
                assert len(publish.call_args_list) >= 2
                for call in publish.call_args_list:
                    assert call.args == (
                        "session.activity", {"session_id": "ses-live", "event": "model_recovery"},
                    )
                controller.emit_agent_message.assert_not_awaited()
    finally:
        if request_task is not None:
            if not request_task.done():
                request_task.cancel()
            await asyncio.gather(request_task, return_exceptions=True)
        await gateway.close()


def test_the_page_is_given_the_wait_without_the_provider_behind_it():
    from vibe.ui_server import _session_runtime_projection

    body = {"foreground": "running", "in_flight": True, "model_recovery": [snapshot()]}
    assert _session_runtime_projection(body)["model_recovery"] == [snapshot(source_id=None, reason=None)]
    for reason in ("engine_missing", "engine_is_replaced", "engine_does_not_start"):
        ours = {**body, "model_recovery": [snapshot(reason=reason)]}
        assert _session_runtime_projection(ours)["model_recovery"] == [snapshot(source_id=None, reason=reason)]
    # A partner's work may be in a room this guest cannot see.
    assert "model_recovery" not in _session_runtime_projection(body, shared_bot=True)
    assert "model_recovery" not in _session_runtime_projection({**body, "foreground": "idle"})


@pytest.mark.parametrize("seconds, in_english, in_chinese", [
    (0, "Waiting for the next model attempt…", "正在等待下一次模型请求…"),
    (89, "Waiting to retry the model request in about 89s", "正在等待重试模型请求，预计 89 秒后再次尝试"),
    (90, "Waiting to retry the model request in about 2 minutes", "正在等待重试模型请求，预计 2 分钟后再次尝试"),
    (91, "Waiting to retry the model request in about 2 minutes", "正在等待重试模型请求，预计 2 分钟后再次尝试"),
])
def test_a_chat_app_says_minutes_from_90_seconds_on_and_never_too_early(seconds, in_english, in_chinese):
    controller = controller_for([snapshot(next_eligible_at=(NOW + timedelta(seconds=seconds)).isoformat())])
    assert recovery_status_text(controller, "turn-exact", "en", now=NOW) == in_english
    assert recovery_status_text(controller, "turn-exact", "zh", now=NOW) == in_chinese
