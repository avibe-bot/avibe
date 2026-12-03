"""Local predicates for Responses continuation, independent of the gateway wire format.

Neither an exact transcript match nor a recoverable failure authorizes a write. The gateway
must still fence the actual model, account and connection. Nothing here can acquire a socket,
parse a receipt, classify a provider error, or change the default HTTP adapter.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from enum import Enum, auto
from typing import Any


def _digest(value: Any) -> bytes:
    # Preserve declaration/object order: a different serialization need not be an identical prompt.
    body = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(body.encode()).digest()


def _settings(body: dict) -> bytes:
    return _digest({k: v for k, v in body.items() if k != "input"})


@dataclass(frozen=True, repr=False)
class HistoryWitness:
    """Memory-only; no transcript copies and no authorization or parent ID. Never serialize."""

    settings: bytes
    count: int
    digest: bytes
    pending_calls: frozenset[str]

    @classmethod
    def record(cls, full: dict, rendered_reply: list[dict]) -> HistoryWitness | None:
        """Use the full input and the completed assistant as the next turn would render it."""
        if not full.get("input") or not rendered_reply or "previous_response_id" in full:
            return None
        calls = [v.get("call_id") for v in rendered_reply if v.get("type") == "function_call"]
        if not all(isinstance(call, str) and call for call in calls) or len(set(calls)) != len(calls):
            return None
        items = [*full["input"], *rendered_reply]
        return cls(_settings(full), len(items), _digest(items), frozenset(calls))

    def append_offset(self, full: dict) -> int | None:
        """Ignore an empty append, altered history/settings, or an unaccounted tool result."""
        items = full["input"]
        if len(items) <= self.count or _settings(full) != self.settings or _digest(items[: self.count]) != self.digest:
            return None
        pending = set(self.pending_calls)
        for item in items[self.count :]:
            if item.get("type") == "function_call_output":
                call = item.get("call_id")
                if call not in pending:
                    return None
                pending.remove(call)
            elif item.get("role") != "user" or pending:
                return None
        return None if pending else self.count


@dataclass(frozen=True, repr=False)
class TurnScope:
    # Local comparison only. The engine/gateway assigns and validates the serving account and epoch.
    session: str
    branch: str
    source: str
    model: str
    account: str
    generation: str
    registration_epoch: str
    credential_version: str

    def known(self) -> bool:
        return all(
            (
                self.session,
                self.branch,
                self.source,
                self.model,
                self.account,
                self.generation,
                self.registration_epoch,
                self.credential_version,
            )
        )


@dataclass(frozen=True, eq=False, repr=False)
class _Started:
    scope: TurnScope
    previous: HistoryWitness | None


class LocalLineage:
    """One branch's single-use history witness. A concurrent begin invalidates the older turn."""

    def __init__(self) -> None:
        self._started: _Started | None = None
        self._last: tuple[TurnScope, HistoryWitness] | None = None

    def clear(self) -> None:
        self._started = self._last = None

    def begin(self, scope: TurnScope) -> _Started:
        previous = self._last[1] if self._last and self._last[0] == scope else None
        self._last = None
        self._started = _Started(scope, previous)
        return self._started

    def complete(self, started: _Started, scope: TurnScope, witness: HistoryWitness | None) -> bool:
        if self._started is not started:
            return False
        self.clear()
        if not scope.known() or scope != started.scope or witness is None:
            return False
        self._last = (scope, witness)
        return True


class DeltaOutcome(Enum):
    # Internal decisions, not codes to derive from provider frames, statuses or close reasons.
    NOT_SENT = auto()
    PARENT_REJECTED = auto()
    AMBIGUOUS = auto()


class RecoveryWindow:
    """One logical turn. Seal on output, possible tool effects, cancellation, or any full fallback."""

    def __init__(self) -> None:
        self._sealed = False

    def seal(self) -> None:
        self._sealed = True

    def finish(self, outcome: DeltaOutcome, *, was_delta: bool, same_route: bool) -> bool:
        """Consume the attempt once; only a known pre-effect rejection may need a full replacement."""
        available = not self._sealed
        self.seal()
        return (
            available and same_route and was_delta and outcome in (DeltaOutcome.NOT_SENT, DeltaOutcome.PARENT_REJECTED)
        )
