"""Focused contract tests for demoted high-frequency heartbeat and skip logs."""

from __future__ import annotations

import logging
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from core import scheduled_tasks
from vibe import tunnel_quality
from vibe.direct_transport import DirectEndpoint, DirectTransportSupervisor, _StreamLogBudget


def _path_report_rows(ipv6_rx_bytes: int = 0) -> list[dict[str, int]]:
    fields = ("open", "rx_bytes", "tx_bytes", "challenge_tx", "challenge_rx", "response_tx", "response_rx")
    rows = [dict.fromkeys(fields, 0) for _ in range(4)]
    rows[2]["rx_bytes"] = ipv6_rx_bytes
    return rows


@pytest.mark.asyncio
async def test_direct_stream_open_close_are_debug_while_summary_stays_info(caplog):
    budget = _StreamLogBudget()

    with caplog.at_level(logging.INFO, logger="vibe.direct_transport"):
        decisions = [budget.open(i) for i in range(1, 23)]
        for i in range(1, 23):
            budget.close(decisions[i - 1], i, 10, 4, 6)
        budget.flush()

    info_records = [r for r in caplog.records if r.name == "vibe.direct_transport" and r.levelno == logging.INFO]
    assert not any(r.getMessage().startswith("direct stream open ") for r in info_records)
    assert not any(r.getMessage().startswith("direct stream close ") for r in info_records)
    assert [r.getMessage() for r in info_records] == [
        "direct stream summary opened=2 closed=2 bytes_in=8 bytes_out=12 max_duration_ms=10"
    ]

    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger="vibe.direct_transport"):
        sampled = budget.open(100)
        budget.close(sampled, 100, 12, 5, 7)
        budget.flush()

    debug_messages = [
        r.getMessage() for r in caplog.records if r.name == "vibe.direct_transport" and r.levelno == logging.DEBUG
    ]
    assert debug_messages == [
        "direct stream open stream=100",
        "direct stream close stream=100 duration_ms=12 bytes_in=5 bytes_out=7",
    ]


@pytest.mark.asyncio
async def test_direct_path_steady_change_is_debug_while_transitions_stay_info(caplog):
    from tests.test_direct_transport import ENDPOINT_ONE, PEER, RecordingIngress, RecordingRendezvous

    rv = RecordingRendezvous()
    rv.publish(DirectEndpoint(ENDPOINT_ONE, ("192.168.1.2:3210",)))
    epochs: list[int] = []
    rv.set_admission_listener(lambda _peer, _ttl, epoch: epochs.append(epoch))
    rv.offer(
        instance_id="instance",
        hostname="test",
        subject="owner",
        client_endpoint_id=PEER,
        session=("binding", "sid"),
        session_kind="desktop_app",
    )
    supervisor = DirectTransportSupervisor("unused", RecordingIngress(), rv)
    supervisor._endpoint_id = ENDPOINT_ONE
    supervisor._path_reports = supervisor._device_reports = True

    base = dict(
        type="path_report",
        ordinal=1,
        phase="open",
        selected="relay",
        partial=False,
        peer=PEER,
        epoch=epochs[-1],
        scope=None,
        rtt_ms=15,
    )

    with caplog.at_level(logging.INFO, logger="vibe.direct_transport"):
        supervisor._handle_path_report({**base, "families": _path_report_rows(0)})
        # Even >60 steady-state byte-counter ticks must neither log at INFO nor starve real transitions.
        for tick in range(1, 70):
            supervisor._handle_path_report({**base, "phase": "change", "families": _path_report_rows(tick * 100)})
        supervisor._handle_path_report(
            {**base, "phase": "change", "selected": "ipv6", "scope": "global", "families": _path_report_rows(7000)}
        )
        supervisor._handle_path_report(
            {**base, "phase": "change", "selected": "ipv6", "scope": "global", "families": _path_report_rows(8000)}
        )
        supervisor._handle_path_report(
            {**base, "phase": "close", "selected": "ipv6", "scope": "global", "families": _path_report_rows(9000)}
        )

    info_lines = [
        r.getMessage() for r in caplog.records if r.name == "vibe.direct_transport" and r.levelno == logging.INFO
    ]
    assert len(info_lines) == 3
    assert "phase=open selected=relay scope=none" in info_lines[0]
    assert "phase=change selected=ipv6 scope=global" in info_lines[1]
    assert "suppressed=0" in info_lines[1]
    assert "phase=close selected=ipv6 scope=global" in info_lines[2]

    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger="vibe.direct_transport"):
        supervisor._handle_path_report({**base, "ordinal": 2, "phase": "open", "families": _path_report_rows(0)})
        supervisor._handle_path_report({**base, "ordinal": 2, "phase": "change", "families": _path_report_rows(50)})
        supervisor._handle_path_report({**base, "ordinal": 2, "phase": "close", "families": _path_report_rows(60)})

    records = [r for r in caplog.records if r.name == "vibe.direct_transport"]
    assert [
        (r.levelno, "phase=open" in r.getMessage(), "phase=change" in r.getMessage(), "phase=close" in r.getMessage())
        for r in records
    ] == [
        (logging.INFO, True, False, False),
        (logging.DEBUG, False, True, False),
        (logging.INFO, False, False, True),
    ]


def _poll_until_settled(
    probe: tunnel_quality.BackgroundRequestPathProbe,
    *,
    context: object,
    url: str | None,
) -> tunnel_quality.RequestPathSample | None:
    """Poll once and wait for any newly spawned worker thread to finish."""
    sample = probe.poll(context, url, window_start=time.monotonic())
    thread = probe._thread
    if thread is not None:
        thread.join(timeout=2.0)
        assert not thread.is_alive()
    return sample


def test_tunnel_health_probe_demotes_steady_healthy_ticks_and_logs_transitions(caplog):
    class _StubResponse:
        def __init__(self, status_code: int) -> None:
            self.status_code = status_code
            self.raw = None

        def close(self) -> None:
            pass

    next_status = [200]

    class _StubSession:
        def get(self, _url, **_kwargs):
            return _StubResponse(next_status[0])

        def close(self) -> None:
            pass

    probe = tunnel_quality.BackgroundRequestPathProbe(_StubSession, attempts=1, timeout=1.0)
    url = "https://example.test/health"
    ctx_a = ("pid1", "http2")
    ctx_b = ("pid2", "quic")
    try:
        with caplog.at_level(logging.DEBUG, logger="vibe.tunnel_quality"):
            # Start worker 1 (200)
            assert _poll_until_settled(probe, context=ctx_a, url=url) is None
            # Collect 1 (initial healthy -> INFO), start worker 2 (200)
            assert _poll_until_settled(probe, context=ctx_a, url=url) is not None
            # Collect 2 (steady healthy -> DEBUG), start worker 3 (200)
            assert _poll_until_settled(probe, context=ctx_a, url=url) is not None
            # Collect 3 (steady healthy -> DEBUG), start worker 4 (503)
            next_status[0] = 503
            assert _poll_until_settled(probe, context=ctx_a, url=url) is not None
            # Collect 4 (failure #1 -> INFO), start worker 5 (503)
            assert _poll_until_settled(probe, context=ctx_a, url=url) is not None
            # Collect 5 (failure #2 -> INFO), start worker 6 (200)
            next_status[0] = 200
            assert _poll_until_settled(probe, context=ctx_a, url=url) is not None
            # Collect 6 (recovery -> INFO), start worker 7 (200)
            assert _poll_until_settled(probe, context=ctx_a, url=url) is not None
            # Collect 7 (steady healthy -> DEBUG), start worker 8 (200)
            assert _poll_until_settled(probe, context=ctx_a, url=url) is not None
            # Switch context to ctx_b: invalidates worker 8 and starts worker 9 (200)
            assert _poll_until_settled(probe, context=ctx_b, url=url) is None
            # Collect 9 (new context -> INFO), start worker 10 (200)
            assert _poll_until_settled(probe, context=ctx_b, url=url) is not None
            # Collect 10 (steady healthy on ctx_b -> DEBUG), start worker 11 (200)
            assert _poll_until_settled(probe, context=ctx_b, url=url) is not None
            # Pause probing (url=None) -> invalidates worker 11 and clears steady state
            assert _poll_until_settled(probe, context=ctx_b, url=None) is None
            # Resume probing -> start worker 12 (200), then collect (INFO)
            assert _poll_until_settled(probe, context=ctx_b, url=url) is None
            assert _poll_until_settled(probe, context=ctx_b, url=url) is not None

        probe_records = [
            (r.levelno, r.getMessage())
            for r in caplog.records
            if r.name == "vibe.tunnel_quality" and "Tunnel public health probe" in r.getMessage()
        ]
        assert [level for level, _ in probe_records] == [
            logging.INFO,   # 1. initial success
            logging.DEBUG,  # 2. steady success
            logging.DEBUG,  # 3. steady success
            logging.INFO,   # 4. failure #1
            logging.INFO,   # 5. failure #2
            logging.INFO,   # 6. recovery success
            logging.DEBUG,  # 7. steady success after recovery
            logging.INFO,   # 8. new context success
            logging.DEBUG,  # 9. steady success on new context
            logging.INFO,   # 10. resumed success after pause
        ]
        assert "result=failed" in probe_records[3][1]
        assert "result=failed" in probe_records[4][1]
        assert "result=success" in probe_records[5][1]
    finally:
        probe.close()


def test_tunnel_health_probe_timeout_stays_info_and_resets_steady_state(caplog):
    class _StubSession:
        def get(self, _url, **_kwargs):
            return SimpleNamespace(status_code=200, raw=None, close=lambda: None)

        def close(self) -> None:
            pass

    probe = tunnel_quality.BackgroundRequestPathProbe(_StubSession, attempts=1, timeout=0.05)
    url = "https://example.test/health"
    ctx = ("pid1", "http2")
    try:
        with caplog.at_level(logging.DEBUG, logger="vibe.tunnel_quality"):
            # Establish steady healthy state (initial INFO, second DEBUG).
            assert _poll_until_settled(probe, context=ctx, url=url) is None
            assert _poll_until_settled(probe, context=ctx, url=url) is not None
            assert _poll_until_settled(probe, context=ctx, url=url) is not None
            # Force the pending window to exceed budget so poll() reports result=timeout.
            with probe._lock:
                probe._started_at = time.monotonic() - (probe._budget + 1.0)
                probe._finished_at = None
                probe._reported = False
            assert _poll_until_settled(probe, context=ctx, url=url) is not None
            # Collect the recovery healthy tick -> INFO again.
            assert _poll_until_settled(probe, context=ctx, url=url) is not None

        probe_records = [
            (r.levelno, r.getMessage())
            for r in caplog.records
            if r.name == "vibe.tunnel_quality" and "Tunnel public health probe" in r.getMessage()
        ]
        assert [level for level, _ in probe_records] == [
            logging.INFO,
            logging.DEBUG,
            logging.INFO,
            logging.INFO,
        ]
        assert "result=timeout" in probe_records[2][1]
        assert "result=success" in probe_records[3][1]
    finally:
        probe.close()


@pytest.mark.asyncio
async def test_hidden_message_skip_is_debug_not_info(caplog, monkeypatch):
    from tests.test_message_dispatcher_status_bubble import _StubController, _ctx, _dispatcher

    controller = _StubController(progress_style="verbose", hidden_types={"toolcall"})
    dispatcher = _dispatcher(controller)
    monkeypatch.setattr("core.message_dispatcher.persist_agent_message", AsyncMock())

    with caplog.at_level(logging.INFO, logger="core.message_dispatcher"):
        assert await dispatcher.emit_agent_message(_ctx(), "toolcall", "bash ls") is None

    assert not any(
        "Skipping toolcall message" in r.getMessage()
        for r in caplog.records
        if r.name == "core.message_dispatcher" and r.levelno >= logging.INFO
    )

    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger="core.message_dispatcher"):
        assert await dispatcher.emit_agent_message(_ctx(), "toolcall", "bash ls") is None

    debug_skips = [
        r
        for r in caplog.records
        if r.name == "core.message_dispatcher" and "Skipping toolcall message" in r.getMessage()
    ]
    assert len(debug_skips) == 1
    assert debug_skips[0].levelno == logging.DEBUG


def test_apscheduler_loggers_quieted_to_warning_and_respect_overrides(tmp_path, caplog):
    logger_names = ("apscheduler", "apscheduler.executors.default", "apscheduler.scheduler")
    saved_levels = {name: logging.getLogger(name).level for name in logger_names}
    try:
        for name in logger_names:
            logging.getLogger(name).setLevel(logging.NOTSET)

        controller = SimpleNamespace(config=None)
        store = scheduled_tasks.ScheduledTaskStore(tmp_path / "tasks.json")
        request_store = scheduled_tasks.TaskExecutionStore(tmp_path / "requests")
        scheduled_tasks.ScheduledTaskService(controller, store=store, request_store=request_store)

        exec_logger = logging.getLogger("apscheduler.executors.default")
        sched_logger = logging.getLogger("apscheduler.scheduler")
        assert exec_logger.level == logging.WARNING
        assert sched_logger.level == logging.WARNING

        # Routine INFO ticks are suppressed while WARNING/ERROR still propagate.
        with caplog.at_level(logging.INFO):
            exec_logger.info("Running job routine tick")
            sched_logger.info("Added job routine")
            sched_logger.warning("Run time of job was missed")
            exec_logger.error("Job raised an exception")

        captured = [(r.name, r.levelno, r.getMessage()) for r in caplog.records if r.name.startswith("apscheduler.")]
        assert captured == [
            ("apscheduler.scheduler", logging.WARNING, "Run time of job was missed"),
            ("apscheduler.executors.default", logging.ERROR, "Job raised an exception"),
        ]

        # Explicit child override (e.g. operator DEBUG) must be preserved.
        exec_logger.setLevel(logging.DEBUG)
        sched_logger.setLevel(logging.NOTSET)
        scheduled_tasks._quiet_apscheduler_loggers()
        assert exec_logger.level == logging.DEBUG
        assert sched_logger.level == logging.WARNING

        # Explicit parent "apscheduler" override must also be respected.
        logging.getLogger("apscheduler").setLevel(logging.DEBUG)
        exec_logger.setLevel(logging.NOTSET)
        sched_logger.setLevel(logging.NOTSET)
        scheduled_tasks._quiet_apscheduler_loggers()
        assert exec_logger.level == logging.NOTSET
        assert sched_logger.level == logging.NOTSET
    finally:
        for name, level in saved_levels.items():
            logging.getLogger(name).setLevel(level)
