"""Owner-only detached context reads and a release-gated save."""
from __future__ import annotations

import logging

from core.handlers.request_preview import require_preview_owner
from core.handlers.restore_points import _estimate, _fenced
from modules.agents.vibey.context_edit import Block, conversation, plan
from modules.agents.vibey.context_save import base_head, save
from storage import context_rewrite as store
from storage.context_versions import PointError
from vibe.authorization import InstanceAuthorizationError

logger = logging.getLogger(__name__)

# Release gate. No instance override. Requires the provider matrix and
# FLOOR_TAG in docs/plans/vibey-context-rewrite.md before activation.
CONTEXT_EDIT_ENABLED = False


def _page(blocks, payload):
    query = payload.get("query", "")
    offset, limit = payload.get("offset", 0), payload.get("limit", 50)
    if (not isinstance(query, str) or len(query) > 256 or type(offset) is not int or offset < 0 or
            type(limit) is not int or not 1 <= limit <= 100):
        raise PointError("invalid_payload")
    result = []
    count = 0
    query = query.casefold()
    for block in blocks:
        in_page = offset <= count < offset + limit
        if not query and not in_page:
            # Count without rendering or budgeting off-page tool results.
            count += int(block.visible)
            continue
        item = block.describe(query)
        if item is not None:
            if in_page:
                result.append(item)
            count += 1
    return {"blocks": result, "count": count, "next_offset": offset + limit if count > offset + limit else None}


def _read(engine, sid, expected, system, action, payload):
    with engine.connect() as conn:
        conn.exec_driver_sql("BEGIN")
        view, version_id, points = store.read(conn, sid, expected, system.overrides)
    base = base_head(sid, expected, version_id, system)
    if "base_head" in payload and payload["base_head"] != base:
        raise PointError("stale_head")
    result = {"base_head": base, "version_id": version_id, "restore_points_enabled": points,
              "save_enabled": CONTEXT_EDIT_ENABLED and points}
    history = conversation(view)
    if action == "preview-edit":
        proposal = plan(system, history, payload.get("changes"))
        try:
            with engine.connect() as conn:
                cost = _estimate(conn, sid, proposal.tokens, context_tokens=proposal.total)
        except Exception:
            logger.warning("Context edit price unavailable")
            cost = None
        return {**result, "tokens": proposal.tokens, "cost_usd": cost, "warnings": proposal.warnings}
    blocks = [Block(item.id, "system", system=item) for item in system.blocks] + history
    if action == "detail":
        key = payload.get("id")
        if not isinstance(key, str) or not key:
            raise PointError("invalid_payload")
        block = next((item for item in blocks if item.id == key and item.visible), None)
        if not block:
            raise PointError("not_found")
        return {**result, "id": key, "kind": block.kind, **block.detail()}
    return {**result, **_page(blocks, payload), "overrides": [
        {"id": edit.block_id, "action": edit.action, "inert": edit.block_id in system.inert_ids}
        for edit in system.overrides
    ]}


async def handle(manager, data: dict) -> dict:
    try:
        require_preview_owner(data.get("caller"))
        action, sid, payload = data.get("action"), data.get("session_id"), data.get("payload")
        if action == "save" and not CONTEXT_EDIT_ENABLED:
            raise PointError("feature_off")
        fields = {"list": {"query", "offset", "limit"}, "detail": {"id"}, "preview-edit": {"changes"},
                  "save": {"changes", "save_overrides"}}
        if (not isinstance(action, str) or action not in fields or not isinstance(payload, dict) or
                set(payload) - fields[action] - {"base_head"} or not isinstance(sid, str) or not sid):
            raise PointError("invalid_payload")
        if "base_head" in payload and (not isinstance(payload["base_head"], str) or not payload["base_head"].strip()):
            raise PointError("invalid_payload")
        if action == "save" and (not {"base_head", "changes"} <= payload.keys() or type(payload.get("save_overrides")) is not bool):
            raise PointError("invalid_payload")
        engine = manager._sqlite_engine()

        def start():
            with engine.connect() as conn:
                conn.exec_driver_sql("BEGIN")
                return store.head(conn, sid)

        expected = await manager._run_off_loop(start)
        adapter = manager.controller.agent_service.agents.get("vibey")
        if adapter is None:
            raise PointError("unavailable")
        system = await adapter.list_system_blocks(sid, language=data.get("language"))
        if action == "save":
            result = await _fenced(manager, adapter, sid, lambda: save(engine, sid, expected, system, payload), returning=True)
        else:
            result = await manager._run_off_loop(lambda: _read(engine, sid, expected, system, action, payload))
        return {"ok": True, **result}
    except InstanceAuthorizationError:
        return {"ok": False, "code": "not_owner"}
    except PointError as error:
        return {"ok": False, "code": str(error)}
    except Exception as error:
        logger.warning("Context editor unavailable: %s", type(error).__name__)
        return {"ok": False, "code": "unavailable"}
