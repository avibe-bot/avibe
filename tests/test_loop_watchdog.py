from __future__ import annotations

import asyncio
import gc
import json
import logging
import sys
import threading
import time
import weakref
from types import SimpleNamespace

import pytest

import core.loop_watchdog as watchdog_module
from core.loop_watchdog import EventLoopWatchdog
from core.loop_watchdog_events import EVENT_MARKER, MAX_EVENT_BYTES, MAX_STACK_FRAMES, parse_watchdog_event
from vibe.logging_config import APPLICATION_LOG_FORMAT, RedactingFormatter


def test_gc_observation_is_thresholded_bounded_and_removed_on_stop(caplog, monkeypatch) -> None:
    # Existing loop tests cannot see GC callbacks. This protects the diagnostic
    # contract without a heap load or an actual slow collection on the host.
    caplog.set_level(logging.WARNING, logger="core.loop_watchdog")
    unrelated_callback = lambda phase, info: None
    callbacks = [unrelated_callback]
    monkeypatch.setattr(gc, "callbacks", callbacks)
    now = [0.0]
    loop = asyncio.new_event_loop()
    watchdog = EventLoopWatchdog(loop, poll_seconds=60, monotonic=lambda: now[0])
    info = {"generation": 2, "collected": 17, "uncollectable": 3}
    try:
        watchdog.start()
        watchdog.start()
        assert len(callbacks) == 2
        callback = callbacks[1]
        callback("stop", info)  # attached during a collection: no start to time
        for duration in (0.1, 0.2):
            now[0] = 0.0
            callback("start", info)
            now[0] = duration
            callback("stop", info)
        watchdog._report_gc()
        assert not _messages(caplog, logging.WARNING)

        info["candidates"] = 4321
        callback("start", info)
        now[0] = 0.45
        callback("stop", info)
        assert not _messages(caplog, logging.WARNING)  # no logging on collector thread
        watchdog._report_gc()
        (message,) = _messages(caplog, logging.WARNING)
        assert "duration_ms=250.0 generation=2 collected=17 uncollectable=3" in message
        assert f"thread_id={threading.get_ident()} ended_at_unix=" in message
        assert "candidates=4321 active_requests=0" in message
        assert parse_watchdog_event(RedactingFormatter(APPLICATION_LOG_FORMAT).format(caplog.records[-1])) is None

        for _ in range(100):
            callback("start", info)
            now[0] += 0.3
            callback("stop", info)
        assert len(watchdog._gc_reports) == 64
    finally:
        watchdog.stop()
        watchdog.stop()
        loop.close()
    assert callbacks == [unrelated_callback]


def test_initial_index_drains_before_warm_freeze_but_yields_after_slow_module(monkeypatch):
    clock = 0.0
    watchdog = EventLoopWatchdog(SimpleNamespace(), monotonic=lambda: clock)
    watchdog._own_queue = [f"core.synthetic_{i}" for i in range(400)]
    watchdog._index_own_step()
    assert len(watchdog._own_queue) == 395
    for _ in range(1, 100):
        if not watchdog._own_queue:
            break
        watchdog._index_own_step()
    assert not watchdog._own_queue

    def slow_index(name):
        nonlocal clock
        clock += 0.011

    monkeypatch.setattr(watchdog, "_index_own_module", slow_index)
    watchdog._own_queue = ["core.a", "core.b"]
    watchdog._index_own_step()
    assert watchdog._own_queue == ["core.a"]


def test_startup_index_fits_warmup_even_at_one_module_per_healthy_poll(monkeypatch):
    now = 0.0
    loop = SimpleNamespace(call_soon_threadsafe=lambda answer: answer())
    watchdog = EventLoopWatchdog(loop, monotonic=lambda: now)
    watchdog._own_queue = [f"core.synthetic_{i}" for i in range(1000)]

    def wait(timeout):
        nonlocal now
        now += timeout
        return not watchdog._own_queue or now >= watchdog_module.WARM_FREEZE_AFTER_SECONDS

    def index(name):
        nonlocal now
        now += 0.011  # end this slice after one module, without any real I/O

    monkeypatch.setattr(watchdog._stopped, "wait", wait)
    monkeypatch.setattr(watchdog, "_index_own_module", index)
    watchdog._run()
    assert not watchdog._own_queue
    assert watchdog._answered_at < watchdog_module.WARM_FREEZE_AFTER_SECONDS


@pytest.mark.parametrize("outcome", ["drain", "deadline", "rollback"])
def test_warm_freeze_allows_bounded_grace_for_the_last_label(monkeypatch, outcome):
    now = 0.0
    watchdog = EventLoopWatchdog(SimpleNamespace(), monotonic=lambda: now)
    calls = []
    monkeypatch.setattr(watchdog_module, "can_freeze", lambda: True)
    monkeypatch.setattr(gc, "freeze", lambda: calls.append(len(watchdog._code_labels)))
    monkeypatch.setattr(gc, "unfreeze", lambda: calls.append("unfreeze"))
    assert watchdog.arm_warm_freeze() == "armed"
    watchdog._own_queue = ["core.last"]
    now = watchdog_module.WARM_FREEZE_AFTER_SECONDS
    assert watchdog._freeze_since == now
    info = {"generation": 2, "collected": 0, "uncollectable": 0}
    watchdog._observe_gc("start", info)
    watchdog._observe_gc("stop", info)
    watchdog._answer()
    assert not calls and watchdog._answered_at == now

    if outcome == "drain":
        def index(name):
            watchdog._answer()  # loop runs while the watchdog is still reading the last file
            code = index.__code__
            watchdog._code_labels[id(code)] = (code, (name, "index"))

        monkeypatch.setattr(watchdog, "_index_own_module", index)
        watchdog._index_own_step()
        assert not watchdog._own_queue and not calls
    else:
        now += 29.9
        watchdog._answer()
        assert not calls
        if outcome == "rollback":
            assert watchdog.rollback_warm_freeze() == "retired"
        now = watchdog_module.WARM_FREEZE_AFTER_SECONDS + 30.0
    watchdog._answer()  # no second collection required
    assert calls == {"drain": [1], "deadline": [0], "rollback": []}[outcome]
    assert watchdog.rollback_warm_freeze() == "retired"
    assert calls.count("unfreeze") == (outcome != "rollback")


def test_restart_reindexes_even_when_no_modules_loaded():
    loop = asyncio.new_event_loop()
    watchdog = EventLoopWatchdog(loop, poll_seconds=60)
    try:
        watchdog.start()
        watchdog._index_own_step()
        assert "core.loop_watchdog" in watchdog._own_queue
        count = watchdog._own_seen_count
        watchdog.stop()
        assert not watchdog._own_queue
        watchdog.start()
        assert len(sys.modules) == count
        watchdog._index_own_step()
        assert "core.loop_watchdog" in watchdog._own_queue
    finally:
        watchdog.stop()
        loop.close()


def test_turn_end_and_job_start_stack_labels_resolve_real_code():
    from core.agent_core.tools.jobs import LocalJobHost
    from core.session_turns import SessionTurnManager

    loop = asyncio.new_event_loop()
    try:
        watchdog = EventLoopWatchdog(loop)
        watchdog._refresh_code_labels()
        for fn in (LocalJobHost.start, LocalJobHost._spawn, SessionTurnManager._resume_linked_control_successor):
            assert watchdog._code_labels[id(fn.__code__)][1][1] == fn.__qualname__
        watchdog.stop()
        assert not watchdog._code_labels
        assert not watchdog._unresolved_targets
    finally:
        loop.close()


def _wait_for(condition, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("condition not reached")
        time.sleep(0.01)


def _block_loop_until(released: threading.Event) -> None:
    # The name is what the report has to show.
    released.wait(10)


def _messages(caplog, level: int) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.levelno == level and record.name == "core.loop_watchdog"]


def test_a_blocked_loop_is_reported_once_with_the_blocking_stack_and_its_length(caplog) -> None:
    caplog.set_level(logging.INFO, logger="core.loop_watchdog")
    loop = asyncio.new_event_loop()
    runner = threading.Thread(target=loop.run_forever, daemon=True)
    runner.start()
    watchdog = EventLoopWatchdog(loop, stall_seconds=0.15, poll_seconds=0.025)
    released, second = threading.Event(), threading.Event()
    try:
        watchdog.start()
        loop.call_soon_threadsafe(_block_loop_until, released)
        _wait_for(lambda: _messages(caplog, logging.WARNING))
        # A stall keeps being one report, however long it lasts.
        time.sleep(0.5)
        released.set()
        _wait_for(lambda: _messages(caplog, logging.INFO))

        # A second, independent stall inside the former 300s interval gets its
        # own sample; a prolonged stall above still gets only one.
        loop.call_soon_threadsafe(_block_loop_until, second)
        _wait_for(lambda: len(_messages(caplog, logging.WARNING)) == 2)
        second.set()
        _wait_for(lambda: len(_messages(caplog, logging.INFO)) == 2)
    finally:
        released.set()
        second.set()
        watchdog.stop()
        loop.call_soon_threadsafe(loop.stop)
        runner.join(5)
        loop.close()

    warnings = _messages(caplog, logging.WARNING)
    assert len(warnings) == 2
    for warning in warnings:
        event = json.loads(warning.split(EVENT_MARKER)[1])
        assert event["sample_status"] == "ok"
        assert event["loop_id"] == id(loop)
        assert event["loop_thread_id"] == runner.ident
        assert event["watchdog_thread_id"] != runner.ident
        assert any(frame["function"] == "Event.wait" for frame in event["frames"])
        # Arbitrary application/test function and thread names are not labels.
        assert "_block_loop_until" not in warning and runner.name not in warning
    assert all("Event loop answered again after a" in line for line in _messages(caplog, logging.INFO))


def test_a_turning_loop_never_samples_serializes_or_refreshes_labels(caplog, monkeypatch) -> None:
    caplog.set_level(logging.INFO, logger="core.loop_watchdog")
    loop = asyncio.new_event_loop()
    runner = threading.Thread(target=loop.run_forever, daemon=True)
    runner.start()
    watchdog = EventLoopWatchdog(loop, stall_seconds=0.3, poll_seconds=0.05)
    try:
        watchdog.start()
        calls = []
        def forbidden(*args, **kwargs):
            calls.append(True)
            raise AssertionError("healthy loop must not sample/serialize/refresh")
        monkeypatch.setattr(watchdog, "_loop_stack", forbidden)
        monkeypatch.setattr(watchdog, "_refresh_code_labels", forbidden)
        monkeypatch.setattr(watchdog_module.json, "dumps", forbidden)
        time.sleep(0.5)
        assert not calls
    finally:
        watchdog.stop()
        loop.call_soon_threadsafe(loop.stop)
        runner.join(5)
        loop.close()
    assert _messages(caplog, logging.WARNING) == [] and _messages(caplog, logging.INFO) == []


class _Frame:
    """Synthetic metadata only; touching locals or arbitrary frames fails."""
    back_reads = 0

    def __init__(self, code, back=None):
        self.f_code = code
        self.f_lineno = 42
        self.back = back

    @property
    def f_back(self):
        type(self).back_reads += 1
        return self.back

    @property
    def f_locals(self):
        raise AssertionError("locals are private")


def _formatted_event(caplog):
    record = next(record for record in reversed(caplog.records) if EVENT_MARKER in record.getMessage())
    line = RedactingFormatter(APPLICATION_LOG_FORMAT).format(record)
    event = parse_watchdog_event(line)
    assert event is not None
    return line, event


def test_loop_sample_has_identity_only_labels_and_bounded_traversal_and_bytes(caplog, monkeypatch) -> None:
    # A filename/name regex would leak the cloned code's metadata; CodeType
    # equality would incorrectly attribute it. Other threads must not be walked.
    import copy
    caplog.set_level(logging.WARNING, logger="core.loop_watchdog")
    watchdog = EventLoopWatchdog(SimpleNamespace(_thread_id=123))
    watchdog._refresh_code_labels()
    clone = copy.deepcopy.__code__.replace()
    assert clone == copy.deepcopy.__code__ and clone is not copy.deepcopy.__code__
    private = clone.replace(co_filename="/private/customer/secret.py", co_name="秘密_token_123")
    tail = _Frame(private)
    tail.back = tail  # unbounded/cyclic traversal still stops at the fixed depth
    root = _Frame(copy.deepcopy.__code__, _Frame(clone, tail))
    snapshot = {123: root, 456: object()}  # any access to the other frame would fail
    monkeypatch.setattr(sys, "_current_frames", lambda: snapshot)
    monkeypatch.setattr(threading, "enumerate", lambda: pytest.fail("no thread census"))
    _Frame.back_reads = 0
    watchdog._report_stall(3.5, 0.125)
    line, event = _formatted_event(caplog)
    assert snapshot == {}
    assert _Frame.back_reads == MAX_STACK_FRAMES
    assert len(event["frames"]) == MAX_STACK_FRAMES and event["truncated"]
    assert event["frames"][0] == {"file": "copy.py", "function": "deepcopy", "line": 42}
    assert all(frame == {"file": "<redacted>", "function": "<redacted>", "line": 42}
               for frame in event["frames"][1:])
    assert len(line.split(EVENT_MARKER)[1].encode("utf-8")) <= MAX_EVENT_BYTES
    assert all(secret not in line for secret in ("/private", "customer", "秘密", "token_123"))

    # Byte truncation is independently enforced, rather than assuming depth is
    # sufficient. Tighten the budget only in this test, keeping real labels.
    monkeypatch.setattr(watchdog_module, "MAX_EVENT_BYTES", 512)
    monkeypatch.setattr(sys, "_current_frames", lambda: {123: root})
    watchdog._report_stall(4.0, 0.0)
    _, event = _formatted_event(caplog)
    payload = caplog.records[-1].getMessage().split(EVENT_MARKER)[1]
    assert len(payload.encode("utf-8")) <= 512
    assert len(event["frames"]) < MAX_STACK_FRAMES and event["truncated"]


def test_sample_releases_selected_and_unrelated_frame_references(monkeypatch) -> None:
    # Keeping snapshots alive pins coroutine locals. Weakrefs on synthetic
    # frames expose retention without walking or collecting the real heap.
    frame, other = _Frame(test_sample_releases_selected_and_unrelated_frame_references.__code__), _Frame(None)
    selected_ref, other_ref = weakref.ref(frame), weakref.ref(other)
    snapshot = {123: frame, 456: other}
    del frame, other
    monkeypatch.setattr(sys, "_current_frames", lambda: snapshot)
    watchdog = EventLoopWatchdog(SimpleNamespace(_thread_id=123))
    result, status, truncated = watchdog._loop_stack(123)
    assert status == "ok" and len(result) == 1 and not truncated
    assert selected_ref() is None and other_ref() is None


@pytest.mark.parametrize("case", ["unknown_thread", "no_frame", "snapshot_error", "walk_error"])
def test_unavailable_samples_are_explicit_and_do_not_echo_errors(case, caplog, monkeypatch) -> None:
    caplog.set_level(logging.WARNING, logger="core.loop_watchdog")
    watchdog = EventLoopWatchdog(SimpleNamespace(_thread_id=None if case == "unknown_thread" else 123))
    calls = []
    def snapshot():
        calls.append(True)
        if case == "snapshot_error":
            raise RuntimeError("/private/secret")
        return {123: object()} if case == "walk_error" else {}
    monkeypatch.setattr(sys, "_current_frames", snapshot)
    watchdog._report_stall(2.5, 0.0)
    line, event = _formatted_event(caplog)
    assert event["sample_status"] == ("error" if "error" in case else "missing")
    assert event["frames"] == [] and not event["truncated"]
    assert "/private/secret" not in line
    assert bool(calls) is (case != "unknown_thread")


def test_fixed_vocabulary_covers_attribution_paths_and_resolves_late_modules(caplog, monkeypatch) -> None:
    # Distinct risk: startup may precede these imports. Refresh only unresolved
    # fixed targets at sampling, and export those labels through the real logger.
    import copy
    from aiohttp.compression_utils import ZLibDecompressor
    from core.agent_core.agent.loop import Agent
    from core.agent_core.harness import projection
    from core.agent_core.tools.jobs import LocalJobHost
    from storage.sessions_service import SQLiteSessionsService
    from vibe.runtime import current_process_owns_service_instance

    caplog.set_level(logging.WARNING, logger="core.loop_watchdog")
    monkeypatch.delitem(sys.modules, "core.agent_core.harness.projection")
    watchdog = EventLoopWatchdog(SimpleNamespace(_thread_id=123))
    watchdog._refresh_code_labels()
    assert id(projection.context_view.__code__) not in watchdog._code_labels
    monkeypatch.setitem(sys.modules, "core.agent_core.harness.projection", projection)
    callables = [
        (projection.context_view, "context_view"),
        (projection._borrowed_context_view, "_borrowed_context_view"),
        (projection.project, "project"),
        (Agent._request, "Agent._request"),
        (Agent._built, "Agent._built"),
        (Agent._prepare_conversation, "Agent._prepare_conversation"),
        (SQLiteSessionsService.load_state, "SQLiteSessionsService.load_state"),
        (current_process_owns_service_instance, "current_process_owns_service_instance"),
        (ZLibDecompressor.decompress_sync, "ZLibDecompressor.decompress_sync"),
        (LocalJobHost.wait, "LocalJobHost.wait"),
        (LocalJobHost.enforce_deadline, "LocalJobHost.enforce_deadline"),
        (LocalJobHost.meta, "LocalJobHost.meta"),
        (copy.deepcopy, "deepcopy"),
    ]
    frame = None
    for function, _ in reversed(callables):
        frame = _Frame(function.__code__, frame)
    monkeypatch.setattr(sys, "_current_frames", lambda: {123: frame})
    watchdog._report_stall(3.0, 0.0)
    _, event = _formatted_event(caplog)
    assert [entry["function"] for entry in event["frames"]] == [label for _, label in callables]
    assert not event["truncated"]


def test_fixed_label_resolution_never_dispatches_metaclass_or_member_descriptors(monkeypatch) -> None:
    # Bypassing __getattribute__ is not sufficient: type.__getattribute__ still
    # honors a metaclass __dict__ descriptor. Use the canonical built-in one.
    from types import ModuleType
    calls = []
    class Meta(type):
        @property
        def __dict__(cls):
            calls.append("metaclass")
            raise AssertionError("descriptor must not run")
    class Owner(metaclass=Meta):
        @property
        def wait(self):
            calls.append("member")
            raise AssertionError("descriptor must not run")
        def meta(self):
            pass
    module = ModuleType("core.agent_core.tools.jobs")
    module.LocalJobHost = Owner
    monkeypatch.setitem(sys.modules, module.__name__, module)
    watchdog = EventLoopWatchdog(SimpleNamespace())
    watchdog._refresh_code_labels()
    assert calls == []
    assert watchdog._code_labels[id(Owner.meta.__code__)][1] == (
        "core/agent_core/tools/jobs.py", "LocalJobHost.meta",
    )


def test_closed_loop_still_drains_pending_slow_gc(caplog) -> None:
    # The closed-loop scheduling path exits before ordinary reporting, but
    # must retain the old final-drain behavior rather than lose a queued GC.
    caplog.set_level(logging.WARNING, logger="core.loop_watchdog")
    loop = asyncio.new_event_loop()
    loop.close()
    now = [0.0]
    watchdog = EventLoopWatchdog(loop, monotonic=lambda: now[0])
    info = {"generation": 2, "collected": 1, "uncollectable": 0}
    watchdog._observe_gc("start", info)
    now[0] = 0.3
    watchdog._observe_gc("stop", info)
    watchdog._stopped = SimpleNamespace(wait=lambda timeout: False)
    watchdog._run()
    assert not watchdog._gc_reports
    (message,) = _messages(caplog, logging.WARNING)
    assert message.startswith("Slow garbage collection: duration_ms=300.0 generation=2 collected=1 ")


def test_gc_flags_and_wake_lateness_precede_reporting_and_exclude_previous_work(caplog, monkeypatch) -> None:
    # Deterministic scalar clock: reporting consumes 100s, but that is not the
    # next wait's scheduler lateness. No real delay, load or collection occurs.
    caplog.set_level(logging.INFO, logger="core.loop_watchdog")
    now = [0.0]
    unix = [1_700_000_000.0]
    monkeypatch.setattr(watchdog_module.time, "time", lambda: unix[0])
    callbacks = []
    watchdog = EventLoopWatchdog(SimpleNamespace(_thread_id=123, call_soon_threadsafe=callbacks.append),
                                 poll_seconds=1, monotonic=lambda: now[0])
    info = {"generation": 2, "collected": 0, "uncollectable": 0}
    watchdog._observe_gc("start", info)
    steps = iter((2.5, 1.0, 3.0))
    waits = []
    def wait(timeout):
        delay = next(steps, None)
        if delay is None:
            return True
        now[0] += delay
        unix[0] += delay
        waits.append(now[0])
        if len(waits) == 2:
            watchdog._observe_gc("stop", info)
            callbacks.pop()()  # recovery before a new independent stall
        return False
    watchdog._stopped = SimpleNamespace(wait=wait)
    original_refresh = watchdog._refresh_code_labels
    def delayed_resolution():
        original_refresh()
        now[0] += 0.25
        unix[0] += 0.25
    monkeypatch.setattr(watchdog, "_refresh_code_labels", delayed_resolution)
    original_report_gc = watchdog._report_gc
    def slow_reporting():
        original_report_gc()
        now[0] += 100.0
        unix[0] += 100.0
    monkeypatch.setattr(watchdog, "_report_gc", slow_reporting)
    monkeypatch.setattr(sys, "_current_frames", lambda: {})
    watchdog._run()
    events = [json.loads(message.split(EVENT_MARKER)[1]) for message in _messages(caplog, logging.WARNING)
              if EVENT_MARKER in message]
    assert len(events) == 2
    assert [event["gc_active"] for event in events] == [True, False]
    assert [event["watchdog_wake_lateness_ms"] for event in events] == [1500.0, 2000.0]
    assert [event["lag_ms"] for event in events] == [2500.0, 103000.0]
    # Sampling is after label resolution, whereas lag/lateness remain the
    # pre-report wake observations; the absolute time survives offline export.
    assert [event["sampled_at_unix"] for event in events] == [1_700_000_002.75, 1_700_000_207.0]
    exported = [parse_watchdog_event(RedactingFormatter(APPLICATION_LOG_FORMAT).format(record))
                for record in caplog.records if EVENT_MARKER in record.getMessage()]
    assert [event["sampled_at_unix"] for event in exported] == [1_700_000_002.75, 1_700_000_207.0]
    assert any("Slow garbage collection: duration_ms=" in msg for msg in _messages(caplog, logging.WARNING))


def test_sampling_and_logging_failures_do_not_terminate_watchdog(caplog, monkeypatch) -> None:
    # An unavailable sampler and a broken handler cannot suppress later
    # independent stall detection or leak exception text in a fallback log.
    caplog.set_level(logging.WARNING, logger="core.loop_watchdog")
    now = [0.0]
    watchdog = EventLoopWatchdog(SimpleNamespace(_thread_id=123, call_soon_threadsafe=lambda cb: None),
                                 poll_seconds=1, monotonic=lambda: now[0])
    steps = iter((3.0, 4.0, 7.0))
    def wait(timeout):
        instant = next(steps, None)
        if instant is None:
            return True
        now[0] = instant
        if instant == 4.0:
            watchdog._answer()
        return False
    watchdog._stopped = SimpleNamespace(wait=wait)
    def broken_snapshot():
        raise RuntimeError("secret snapshot error")
    monkeypatch.setattr(sys, "_current_frames", broken_snapshot)
    warning = watchdog_module.logger.warning
    calls = []
    def flaky_logger(*args, **kwargs):
        calls.append(True)
        if len(calls) == 1:
            raise RuntimeError("secret handler error")
        return warning(*args, stacklevel=2, **kwargs)
    monkeypatch.setattr(watchdog_module.logger, "warning", flaky_logger)
    watchdog._run()
    assert len(calls) == 2
    line, event = _formatted_event(caplog)
    assert event["sample_status"] == "error" and event["frames"] == []
    assert "secret" not in line


def test_offline_export_rejects_unsafe_unknown_malformed_and_legacy_lines(caplog, monkeypatch) -> None:
    # The offline boundary must retain safe attribution, not the raw line or
    # arbitrary JSON fields; it never reads a log or starts a capture.
    caplog.set_level(logging.WARNING, logger="core.loop_watchdog")
    monkeypatch.setattr(sys, "_current_frames", lambda: {})
    EventLoopWatchdog(SimpleNamespace(_thread_id=123))._report_stall(2.5, 0.0)
    line, event = _formatted_event(caplog)
    prefix, payload = line.split(EVENT_MARKER)
    assert parse_watchdog_event(line + "\n") == event
    invalid = [
        line.replace("core.loop_watchdog", "another.logger"),
        line.replace(" - WARNING - ", " - INFO - "),
        "private prefix " + line, line + "\nprivate suffix",
        prefix, prefix + "; thread stacks follow.\n/private/secret.py",
        prefix.replace("has not answered for", "answered again after a"),
        prefix + EVENT_MARKER + "[1]", prefix + EVENT_MARKER + "{",
        prefix + EVENT_MARKER + '{"version":1,' + payload[1:],
        prefix + EVENT_MARKER + "[" * 2000,
        prefix + EVENT_MARKER + " " * (MAX_EVENT_BYTES + 1),
    ]
    for change in (
        {"version": True}, {"version": 2}, {"kind": "unknown"}, {"private": "secret"},
        {"loop_id": True}, {"loop_thread_id": "private name"}, {"lag_ms": float("nan")},
        {"watchdog_wake_lateness_ms": float("inf")}, {"gc_active": "secret"},
        {"sampled_at_unix": float("nan")}, {"sampled_at_unix": float("inf")},
        {"sampled_at_unix": -1}, {"sampled_at_unix": True}, {"sampled_at_unix": "private"},
        {"sample_status": "unknown"}, {"frames": {}}, {"truncated": 1},
        {"sample_status": "ok", "frames": [{"file": "/private/a.py", "function": "secret", "line": 42}]},
        {"sample_status": "ok", "frames": [{"file": "copy.py", "function": "private", "line": 42}]},
        {"sample_status": "ok", "frames": [{"file": [], "function": "deepcopy", "line": 42}]},
        {"sample_status": "ok", "frames": [{"file": "copy.py", "function": "deepcopy", "line": True}]},
        {"sample_status": "ok", "frames": [{"file": "copy.py", "function": "deepcopy", "line": 42, "locals": "secret"}]},
        {"sample_status": "ok", "frames": [{"file": "copy.py", "function": "deepcopy", "line": 42}] * 31},
    ):
        invalid.append(prefix + EVENT_MARKER + json.dumps(event | change))
    assert all(parse_watchdog_event(candidate) is None for candidate in invalid)


def test_own_code_is_labelled_by_identity_against_the_shipped_build_and_impostors_stay_redacted(caplog, monkeypatch) -> None:
    # Redacted frames hid most non-GC field stalls. Avibe code gains a label only
    # when reached from its module's namespace, its file is in the installed
    # build's RECORD with a matching hash, and the build defines that name on the
    # code's first line. Clones, aliases, generated replacements and files outside
    # the build stay redacted; indexing is paced on healthy polls, not at a stall.
    import base64
    import copy
    import hashlib
    import types

    import core.loop_watchdog_events as events
    from core.session_turns import SessionTurnManager

    def record(path):
        digest = hashlib.sha256((events.PACKAGE_ROOT / path).read_bytes()).digest()
        return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()

    shipped = {path: record(path) for path in ("core/session_turns.py", "core/internal_server.py")}
    monkeypatch.setattr(events, "_shipped_hashes", lambda: shipped)
    events.shipped_vocabulary.cache_clear()
    caplog.set_level(logging.WARNING, logger="core.loop_watchdog")
    method = SessionTurnManager.busy_session_ids.__code__
    import core.internal_server as internal_server

    nested = next(c for c in internal_server.create_app.__code__.co_consts if getattr(c, "co_name", "") == "_arm_warm_gc_census")
    impostor = method.replace(co_name="busy_session_ids")
    scope: dict = {}
    exec(compile("def is_in_flight(self, session_id):\n    return False\n", method.co_filename, "exec"), scope)
    monkeypatch.setattr(SessionTurnManager, "is_in_flight", scope["is_in_flight"])  # generated, bound under a real name
    alias = types.ModuleType("core.customer_alias")
    alias.__file__ = copy.__file__
    alias.deepcopy = copy.deepcopy
    monkeypatch.setitem(sys.modules, "core.customer_alias", alias)
    stack = [method, nested, impostor, scope["is_in_flight"].__code__, copy.deepcopy.__code__.replace()]
    frames = None
    for code in reversed(stack):
        frames = _Frame(code, frames)
    monkeypatch.setattr(sys, "_current_frames", lambda: {123: frames})
    watchdog = EventLoopWatchdog(SimpleNamespace(_thread_id=123))
    try:
        watchdog._report_stall(2.5, 0.0)  # nothing is indexed at a stall
        _, event = _formatted_event(caplog)
        assert all(f["file"] == "<redacted>" for f in event["frames"])
        for _ in range(20000):
            watchdog._index_own_step()
            if not watchdog._own_queue and watchdog._own_seen_count == len(sys.modules):
                break
        assert events.shipped_vocabulary.cache_info().currsize == 0  # before offline parsing
        watchdog._report_stall(2.5, 0.0)
        line, event = _formatted_event(caplog)
        assert [(f["file"], f["function"]) for f in event["frames"]] == [
            ("core/session_turns.py", "SessionTurnManager.busy_session_ids"),
            ("core/internal_server.py", "create_app.<locals>._arm_warm_gc_census"),
        ] + [("<redacted>", "<redacted>")] * 3

        prefix = line.split(EVENT_MARKER)[0]
        base = {"version": 1, "kind": "loop_stall", "loop_id": 1, "loop_thread_id": 1, "watchdog_thread_id": 1, "lag_ms": 1,
                "sampled_at_unix": 1, "gc_active": False, "watchdog_wake_lateness_ms": 0, "sample_status": "ok", "truncated": False}
        for file, function in (("core/../secret.py", "f"), ("/abs/core/x.py", "f"), ("core/session_turns.py", "秘密"),
                               ("core/session_turns.py", "PrivateProject"), ("core/jobs_private.py", "helper"),
                               ("core/controller.py", "Controller.__init__"), ("thirdparty/x.py", "f")):
            frame = [{"file": file, "function": function, "line": 1}]
            assert parse_watchdog_event(prefix + EVENT_MARKER + json.dumps(base | {"frames": frame})) is None
    finally:
        events.shipped_vocabulary.cache_clear()
