"""Decode optional v8 credential-listing declarations; registry IDs remain the transport authority."""

from dataclasses import replace

from core.handlers.model_hub.adapter import ModelInventory
from core.handlers.model_hub.identifiers import canonical_model_id, model_id_without_credential_address
from core.handlers.model_hub.events import contains_credential_material


def _token(value):
    if not isinstance(value, str) or canonical_model_id(value) != value or contains_credential_material(value):
        raise ValueError
    return value


def decode(payload, prefix, rows):
    status = payload.get("model_family_status")
    # Family and picker are independent declarations, both bound by exact raw identity.
    source = {}
    local = {}

    def name(raw):
        return _token(model_id_without_credential_address(_token(raw), prefix))

    try:
        for row in payload["models"]:
            raw = _token(row["id"])
            mid = name(raw)
            if raw in source or mid in local:
                raise ValueError
            source[raw] = row
            local[mid] = raw
    except (TypeError, KeyError, ValueError):
        return ModelInventory(rows, family_status="unavailable" if status is not None else None)
    if status not in ("complete", "unavailable"):
        return ModelInventory(rows, family_status=None if status is None else "unavailable")
    rows = [
        replace(r, selectable=v if v in ("yes", "no") else "unknown")
        for r in rows
        for v in (source[local[r.id]].get("selectable"),)
    ]
    if status != "complete":
        return ModelInventory(rows, family_status=status)
    claims = {}
    groups = set()
    try:
        families = payload["model_families"]
        if not isinstance(families, list):
            raise ValueError
        for family in families:
            fid = _token(family["id"])
            key = name(fid)
            if key in groups or key in local:
                raise ValueError
            groups.add(key)
            members = family["members"]
            if not isinstance(members, list) or not members:
                raise ValueError
            default = family.get("default_member_id")
            levels, ids = set(), set()
            for member in members:
                raw, level = _token(member["id"]), _token(member["level"])
                row = source[raw]  # never join on a prefix-stripped ID
                if (
                    raw in claims
                    or level in levels
                    or row.get("family_id", fid) != fid
                    or row.get("thinking_level", level) != level
                ):
                    raise ValueError
                levels.add(level)
                ids.add(raw)
                claims[raw] = (key, level, raw == default)
            if default is not None and default not in ids:
                raise ValueError
        decorated = []
        for r in rows:
            raw = local[r.id]
            row = source[raw]
            if "family_id" in row and raw not in claims:
                raise ValueError
            fid, level, default = claims.get(raw, (None, None, False))
            roles = row.get("tier_roles", [])
            if not isinstance(roles, list):
                raise ValueError
            decorated.append(
                replace(
                    r,
                    family_id=fid,
                    family_level=level,
                    family_default=default,
                    tier_roles=tuple(_token(v) for v in roles),
                )
            )
        return ModelInventory(decorated, family_status="complete")
    except (KeyError, ValueError, TypeError):
        return ModelInventory(rows, family_status="unavailable")
