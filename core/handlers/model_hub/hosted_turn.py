"""What a Vibey turn freezes about its hosted tools (``vibey-hosted-tools.md`` §3.4, §6).

A turn's first resolution fixes which tools the turn declares and each
tool's executor order. Later hops of the turn
recompute only their own facts, and the executor endpoint authorizes every
call against the frozen set, so a settings or Source change applies from the
next turn. ``hosted_tools`` computes it; the turn trace holds it.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Mapping

if TYPE_CHECKING:
    from .source_filter_rewrite import RewriteRunner


@dataclass(frozen=True)
class ExecutorSlot:
    """One executor candidate as the chain was built: its Source identity is checked again at call time."""

    source_id: str
    model_id: str
    identity: str
    kind: str = "model"
    results: int | None = None
    enabled: bool = True
    label: str = ""
    # The turn's own Google Search executor, tried before the user's saved chain while prefer_native is on.
    preferred: bool = False


@dataclass(frozen=True)
class TurnHostedTools:
    tools: frozenset[str]
    # Per search tool, its effective executor order.
    executors: Mapping[str, tuple[ExecutorSlot, ...]]
    # None denotes the released, activation-off turn shape.
    prefer_native: bool | None = None
    # Active and no rewrite runner means the released script policy.
    source_filter: bool = False
    rewrite: RewriteRunner | None = None
