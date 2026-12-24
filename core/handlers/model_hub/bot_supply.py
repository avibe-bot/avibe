"""Read-only projection of the next available supply for the visible Bot roster."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

from config.v2_config import ModelHubConfig, ModelHubSourceConfig, hub_supply_block
from core.bots import BOT_BACKEND, list_bots_by_recent_use
from storage.db import get_cached_sqlite_engine

from .provenance import supply_blocker_reason, turn_supply_facts
from .resolver import ExactHopInspection, ModelHubTurnResolution, parse_model_hub_timestamp, resolve_model_hub_turn
from .retry import RecoveryPolicy

if TYPE_CHECKING:
    from .service import ModelHubService


def _source(source: ModelHubSourceConfig | None) -> dict | None:
    return {"id": source.id, "display_name": source.display_name} if source else None


def _with_balance(hop: ExactHopInspection, exhausted: dict[str, str | None]) -> ExactHopInspection:
    if hop.source_id not in exhausted or not (hop.runnable or hop.temporary_blocker):
        return hop
    reset = exhausted[hop.source_id]
    if reset and hop.retry_at:  # Both holds on this hop must end before it can run.
        reset = max(reset, hop.retry_at, key=parse_model_hub_timestamp)
    return replace(hop, runnable=False, reason="balance_exhausted", retry_at=reset,
                   cooldown=bool(reset), backoff=False, recovery=None)


def _supply(config: ModelHubConfig, route: ModelHubTurnResolution, exhausted: dict[str, str | None]) -> dict:
    if route.channel == "direct":
        return {"state": "ok"}
    hops = tuple(_with_balance(hop, exhausted) for hop in route.inspected_hops)
    current = next((hop for hop in hops if hop.runnable), None)
    if current:
        return {
            "state": "ok",
            "current_source": _source(current.source),
            "usual": current.identity == hops[0].identity,
        }
    route = replace(route, inspected_hops=hops)

    # A single unattended recovery is enough for the Bot, even when the
    # chain editor also needs to flag another hop for the operator.
    facts = turn_supply_facts(config, route)
    waiting = bool(route.self_healing_hops(None))
    result = {"state": "waiting" if waiting else "interrupted", "retry_at": facts.retry_at or None}
    for hop in route.inspected_hops:
        if not hop.temporary_blocker and (reason := supply_blocker_reason(hop)):
            return {**result, "reason": reason, "action_source": _source(hop.source)}
        if hop.reason == "balance_exhausted" and hop.retry_at == facts.retry_at:
            result["reason"] = hop.reason
    if not route.inspected_hops:
        result["reason"] = facts.blockers[0].reason
    return result


def read_bot_supply(
    service: ModelHubService | None, recovery: RecoveryPolicy | None, exhausted: dict[str, str | None],
) -> list[dict]:
    """Run on a worker. With the deployment switch off there is no Hub service."""
    with get_cached_sqlite_engine(read_only=True).connect() as conn:
        conn.exec_driver_sql("BEGIN")
        bots = list_bots_by_recent_use(conn, visible_only=True)

    rows = [
        dict(handle=bot.handle, model=bot.agent.model, reasoning_effort=bot.agent.reasoning_effort,
             state="none", reason="no_model", retry_at=None, action_source=None, current_source=None, usual=None)
        for bot in bots
    ]
    config = service.store.load() if service else None
    block = hub_supply_block(BOT_BACKEND, config)
    if config and config.agents[BOT_BACKEND].mode == "direct":
        block = None
    if block:
        for row in rows:
            if row["model"]:
                row.update(state="none" if block == "no_source" else "interrupted", reason=block)
        return rows

    assert service and config and recovery
    now = service.now()
    annotations = recovery.annotations(config)
    unavailable = service._unavailable_native_sources(config, BOT_BACKEND)
    for row in rows:
        if row["model"]:
            route = resolve_model_hub_turn(
                config, BOT_BACKEND, row["model"], reasoning_effort=row["reasoning_effort"], now=now,
                live_recovery=annotations, unavailable_source_ids=unavailable,
            )
            row.update(reason=None)
            row.update(_supply(config, route, exhausted))
    return rows
