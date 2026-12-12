from unittest.mock import create_autospec

import pytest

from core.handlers.model_hub.source_filter_log import (
    RewriteLogEntry,
    RewriteLogSink,
    current_sink,
    record_safely,
    set_sink,
)


@pytest.fixture(autouse=True)
def restore_sink():
    previous = current_sink()
    set_sink(None)  # Other tests may have constructed a service in this process.
    yield
    set_sink(previous)


@pytest.fixture
def entry():
    return RewriteLogEntry(
        id="entry-1",
        created_at="2026-01-01T00:00:00Z",
        tool="read",
        hook="after_read",
        session_id="session-1",
        turn_id=None,
        call_ref=None,
        model="test-model",
        effort=None,
        elapsed_ms=15,
        outcome="unchanged",
        reason=None,
        original_text="private contents",
        rewritten_text=None,
        usage=None,
        truncated=False,
    )


async def test_default_sink_is_a_silent_no_op(entry, caplog):
    assert await current_sink().record(entry) is None
    assert not caplog.records


async def test_install_and_reset_sink(entry):
    default = current_sink()
    sink = create_autospec(RewriteLogSink, instance=True)
    set_sink(sink)
    assert current_sink() is sink
    await record_safely(entry)
    set_sink(None)
    assert current_sink() is default
    await record_safely(entry)
    sink.record.assert_awaited_once_with(entry)


async def test_sink_failure_only_warns_without_disclosing_contents(entry, caplog):
    sink = create_autospec(RewriteLogSink, instance=True)
    sink.record.side_effect = RuntimeError(entry.original_text)
    set_sink(sink)
    await record_safely(entry)
    sink.record.assert_awaited_once_with(entry)
    assert "Failed to record source filter rewrite log entry" in caplog.text
    assert entry.original_text not in caplog.text
