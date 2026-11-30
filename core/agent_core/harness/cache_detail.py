"""Wire vocabulary for optional cache-break detail. None of these fields selects a route."""

import re
from typing import Any

# In the order of the original v1 aggregate route fingerprint.
ROUTE_DIMENSIONS = ("provider", "protocol", "model_id", "base_url", "cache_ttl", "cache_ttl_wire",
                    "source_id", "source_identity", "reasoning_effort")
TOOL_CHANGES = ("added", "removed", "declaration_changed", "reordered")
MAX_TOOLS = 64
BASELINE_FIELDS = {"prefix", "route_hashes", "tool_hashes"}


def safe_tool_name(value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", value) is not None


def cause_detail(cause: dict) -> dict:
    """Only expose the known shape; legacy, incomplete or malformed detail is absent."""
    if cause.get("kind") == "route_changed":
        labels = cause.get("dimensions")
        if isinstance(labels, list) and 0 < len(labels) <= len(ROUTE_DIMENSIONS) and all(
            label in ROUTE_DIMENSIONS for label in labels
        ):
            return {"dimensions": [label for label in ROUTE_DIMENSIONS if label in labels]}
    if cause.get("kind") == "tools_changed":
        changes = cause.get("changes")
        if isinstance(changes, dict) and changes and all(
            kind in TOOL_CHANGES and isinstance(names, list) and 0 < len(names) <= MAX_TOOLS
            and all(safe_tool_name(name) for name in names) for kind, names in changes.items()
        ):
            return {"changes": {kind: sorted(set(names)) for kind, names in changes.items()}}
    return {}
