"""Vibey's optional picker hint. Neither its baseline nor its views are menu state."""

from __future__ import annotations

import logging

from config.v2_config import is_model_hub_model_id
from core.chat_discovery import get_state_meta, update_state_meta
from core.handlers.model_hub.events import contains_credential_material

logger = logging.getLogger(__name__)
_BASELINE_KEY = "vibey_new_models:baseline"
_SEEN_PREFIX = "vibey_new_models:seen:"
_VIEW_LIMIT = 3


def since_first_listing(listings: dict[str, set[str]]) -> set[str]:
    """A Source's first nonempty inventory is the baseline, even without catalog metadata."""
    if not listings:
        return set()

    def valid(raw: object) -> bool:
        return isinstance(raw, dict) and all(
            isinstance(raw.get(k), list) and all(isinstance(item, str) for item in raw[k])
            for k in ("sources", "ids")
        )

    def seed(raw: object) -> dict:
        sources = set(raw["sources"]) if valid(raw) else set()
        old_ids = set(raw["ids"]) if valid(raw) else set()
        # A second supplier of a pending hint doesn't make that model old; nor
        # does an original model become new when another Source starts listing it.
        existing = set().union(*(ids for src, ids in listings.items() if src in sources))
        added = set().union(*(ids for src, ids in listings.items() if src not in sources))
        return {"sources": sorted(sources.union(listings)), "ids": sorted(old_ids | (added - existing))}

    try:
        baseline = get_state_meta(_BASELINE_KEY)
        if not valid(baseline) or not listings.keys() <= set(baseline["sources"]):
            baseline = update_state_meta(_BASELINE_KEY, seed)
        return set().union(*listings.values()).difference(baseline["ids"])
    except Exception as exc:  # The ordinary Add dialog still works without hint state.
        logger.warning("Vibey model hint baseline unavailable: %s", type(exc).__name__)
        return set()


def visible_hint_ids(account: str, ids: list[str]) -> list[str]:
    if not ids:
        return []
    try:
        counts = get_state_meta(_SEEN_PREFIX + account) or {}
        return [mid for mid in ids if counts.get(mid, 0) < _VIEW_LIMIT]
    except Exception as exc:
        logger.warning("Vibey model hint views unavailable: %s", type(exc).__name__)
        return []


def record_hint_view(account: str, ids: object, *, dismiss: bool) -> None:
    if not isinstance(ids, list) or not ids or not all(
        is_model_hub_model_id(mid) and not contains_credential_material(mid) for mid in ids
    ):
        raise ValueError("expected a nonempty list of model ids")

    def merge(raw: object) -> dict:
        counts = dict(raw) if isinstance(raw, dict) else {}
        for mid in set(ids):
            counts[mid] = _VIEW_LIMIT if dismiss else min(_VIEW_LIMIT, counts.get(mid, 0) + 1)
        return counts

    update_state_meta(_SEEN_PREFIX + account, merge)
