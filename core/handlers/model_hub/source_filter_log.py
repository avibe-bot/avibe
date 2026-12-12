"""Process-local handoff from simple source filtering to the optional rewrite log."""

import logging
from dataclasses import dataclass
from typing import Literal, Protocol, TypedDict

logger = logging.getLogger(__name__)


class RewriteUsage(TypedDict):
    input_tokens: int
    output_tokens: int


@dataclass(frozen=True)
class RewriteLogEntry:
    id: str
    created_at: str
    tool: str
    hook: str
    session_id: str
    turn_id: str | None
    call_ref: str | None
    model: str
    effort: str | None
    elapsed_ms: int
    outcome: Literal["rewritten", "unchanged", "failed_blocked", "failed_passed"]
    reason: str | None
    original_text: str
    rewritten_text: str | None
    usage: RewriteUsage | None
    truncated: bool


class RewriteLogSink(Protocol):
    async def record(self, entry: RewriteLogEntry) -> None:
        """Record one attempt. Callers must use record_safely to isolate sink failures."""
        ...


class _NoOpSink:
    async def record(self, entry: RewriteLogEntry) -> None:
        pass


_default_sink = _NoOpSink()
_sink: RewriteLogSink = _default_sink


def set_sink(sink: RewriteLogSink | None) -> None:
    """Install the process sink, or restore the no-op sink with None."""
    global _sink
    _sink = _default_sink if sink is None else sink


def current_sink() -> RewriteLogSink:
    return _sink


async def record_safely(entry: RewriteLogEntry) -> None:
    """Sink errors must never escape into a turn or change the rewrite decision."""
    try:
        await current_sink().record(entry)
    except Exception:
        # The exception itself may contain file contents or command output.
        logger.warning("Failed to record source filter rewrite log entry")
