"""Local read-only metadata for exact members of an ordinary credential listing."""

from __future__ import annotations

from contextlib import suppress
from dataclasses import dataclass, replace
from functools import lru_cache
import json
import logging
from pathlib import Path

from config.paths import get_state_dir
from config.v2_config import ModelHubSourceConfig
from .capability_evidence import identity_digest
from .events import contains_credential_material
from .identifiers import canonical_model_id
from .relay_families import relay_families
from .reasoning_tiers import ordered_efforts
from .state_file import write_state_document


def _path(source: ModelHubSourceConfig) -> Path | None:
    if not (
        source.kind == "subscription"
        and source.vendor == "gemini"
        and source.supply_channel == "hub"
        and source.credential_ref
    ):
        return None
    # This is the account's inventory, not wire evidence. Keep its released key across the
    # Google cutover (and downgrade), still scoped to the same credential and generation.
    binding = replace(source, protocol="openai_chat") if source.protocol == "google" else source
    digest = identity_digest(binding).split(":")[1]
    return get_state_dir() / "model-hub" / "member-declarations" / source.id / (digest + ".json")


def _safe(value):
    return isinstance(value, str) and canonical_model_id(value) == value and not contains_credential_material(value)


@dataclass(frozen=True)
class Member:
    id: str
    family_id: str | None
    family_level: str | None
    family_default: bool
    tier_roles: tuple[str, ...]
    selectable: str = "unknown"

    @classmethod
    def parse(cls, row):
        mid, family, level = row["id"], row.get("family_id"), row.get("family_level")
        roles = row.get("tier_roles", ())
        if (
            not _safe(mid)
            or family is not None
            and not _safe(family)
            or level is not None
            and not _safe(level)
            or not isinstance(roles, (list, tuple))
            or not all(_safe(role) for role in roles)
        ):
            raise ValueError("invalid listing")
        return cls(
            mid,
            family,
            level,
            row.get("family_default") is True,
            tuple(roles),
            row["selectable"] if row.get("selectable") in ("yes", "no") else "unknown",
        )


@lru_cache(maxsize=128)
def _load(path, signature):
    doc = json.loads(path.read_text(encoding="utf-8"))
    result = {}
    for key in ("first_candidate", "latest"):
        item = doc.get(key)
        if item is not None:
            status = item["status"]
            if status not in ("legacy", "unavailable", "complete"):
                raise ValueError("invalid listing status")
            result[key] = {"status": status, "models": [Member.parse(r).__dict__ for r in item["models"]]}
    return result


def _document(source: ModelHubSourceConfig) -> dict:
    """Read only the active binding's sanitized document; a missing file is pending, not empty."""
    path = _path(source)
    if path is not None:
        try:
            stat = path.stat()
            return _load(path, (stat.st_ino, stat.st_size, stat.st_mtime_ns))
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            pass
    return {}


def _context_path(source: ModelHubSourceConfig) -> Path:
    return get_state_dir() / "model-hub" / "listed-context" / (source.id + ".json")


@lru_cache(maxsize=128)
def _load_context(path, signature):
    doc = json.loads(path.read_text(encoding="utf-8"))
    return doc["source"], {mid: size for mid, size in doc["models"].items() if type(size) is int and size > 0}


def _kept_context(source: ModelHubSourceConfig) -> dict[str, int]:
    path = _context_path(source)
    try:
        stat = path.stat()
        identity, lengths = _load_context(path, (stat.st_ino, stat.st_size, stat.st_mtime_ns))
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        return {}
    return lengths if identity == identity_digest(source) else {}


def listed_context(source: ModelHubSourceConfig, model_id: str) -> int | None:
    """The context length this exact credential's last listing stated for ``model_id``.

    Beside the config, not in it: earlier releases refuse a stored Source model with a field they do not know.
    """
    return _kept_context(source).get(model_id)


def record_context(source: ModelHubSourceConfig, listing) -> None:
    """Replace what is kept for ``source`` with the lengths ``listing``, already admitted, states; none leaves none."""
    lengths = {canonical_model_id(row.id): row.context_window for row in listing if row.context_window}
    path = _context_path(source)
    if lengths and lengths == _kept_context(source):
        return  # Callers hold the Hub's lock, and most listings say nothing new.
    try:
        if lengths:
            write_state_document(path, {"source": identity_digest(source), "models": lengths})
            return
    except OSError:
        logging.getLogger(__name__).warning("Could not retain listed context lengths for %s", source.id)
    with suppress(OSError):  # An older listing's lengths are no answer.
        path.unlink(missing_ok=True)


def evidence(source):
    return _document(source)


def record_listing(source: ModelHubSourceConfig, listing):
    path = _path(source)
    if path is None:
        return
    status = getattr(listing, "family_status", None)
    if status not in ("unavailable", "complete"):
        status = "legacy"
    try:
        models = []
        for row in listing:
            values = {key: getattr(row, key, None) for key in ("id", "family_id", "family_level", "family_default")}
            values["selectable"] = getattr(row, "selectable", "unknown")
            values["tier_roles"] = getattr(row, "tier_roles", ())
            models.append(Member.parse(values).__dict__)
        latest = {"status": status, "models": models}
        old = _document(source)
        doc = {
            "latest": latest,
            "first_candidate": old.get("first_candidate") or (latest if status != "legacy" else None),
        }
        if doc != old:
            write_state_document(path, doc)
        return latest
    except (OSError, ValueError, TypeError):
        logging.getLogger(__name__).warning("Could not retain family listing for %s", source.id)


def member_metadata(source):
    """Read one binding. Never substitute an ID or combine levels from different credentials."""
    listing = _document(source).get("latest", {})
    if not listing:
        return {}
    live = {m.id for m in source.models if not m.retired}
    members = [m for m in listing.get("models", ()) if m["id"] in live]
    levels = {}
    if listing.get("status") == "complete":
        for m in listing.get("models", ()):
            # Member eligibility limits offers, not effort tokens on another exact member.
            if m["family_id"] and m["family_level"]:
                levels.setdefault(m["family_id"], []).append(m["family_level"])
        levels = {family: ordered_efforts(values) for family, values in levels.items()}
    result = {}
    for m in members:
        fields = {"selectable": "no"} if m["selectable"] == "no" else {}
        if m["family_id"] in levels:
            fields.update(family_id=m["family_id"], family_efforts=levels[m["family_id"]])
            if m["family_default"] and m["selectable"] != "no":
                fields["family_default"] = True
        if fields:
            result[m["id"]] = fields
    return result


def annotate_source(source, payload):
    facts = member_metadata(source)
    for row in payload["models"]:
        row.update(facts.get(row["id"], {}))
    return payload


def _backend_fields(fields, backend):
    # OpenCode validates variants against its written provider overlay. Leave that
    # overlay alone: this backend's existing row, not the family, supplies its efforts.
    if backend == "opencode" and "family_efforts" in fields:
        return {key: value for key, value in fields.items() if key != "family_efforts"}
    return fields


def route_metadata(route, declarations=None):
    def fields(source, member, selector):
        if selector is not None:
            return selector.fields()
        members = member_metadata(source) if declarations is None else declarations.get(source.id, {})
        return _backend_fields(members.get(member, {}), route.backend)

    if route.source is not None:
        primary = next((hop for hop in (*route.candidate_hops, *route.inspected_hops)
                        if hop.source_id == route.source.id and hop.model_id == route.target_model), None)
        return fields(route.source, route.target_model, primary.relay_selector if primary else None)
    # A saved row remains identifiable while its registered hop is temporarily off line.
    for hop in route.inspected_hops:
        if hop.source and hop.model_id:
            return fields(hop.source, hop.model_id, hop.relay_selector)
    return {}


def display_candidates(result, config, backend):
    """Filter only new offers. Saved and custom identities keep their own exact supplier echo."""
    sources = {s.id: s for s in config.sources}
    facts = {sid: member_metadata(sources[sid]) for sid in config.agents[backend].sources.order if sid in sources}
    relays = {sid: relay_families(sources[sid], backend) for sid in facts}
    if not any(facts.values()) and not any(relays.values()):
        return
    groups = {}
    kept = set()
    for kind in ("builtin", "providers", "in_list"):
        for row in result[kind]:
            for idx, supplier in enumerate(row["suppliers"]):
                sid, mid = supplier["source_id"], supplier["model_id"]
                fields = facts.get(sid, {}).get(mid, {})
                if idx == 0:
                    family = relays.get(sid, {}).get(row["id"])
                    row.update(family.fields() if family else _backend_fields(fields, backend))
                if fields.get("selectable") == "no":
                    continue
                if "family_id" in fields:
                    groups.setdefault((sid, fields["family_id"]), []).append(
                        (kind != "in_list", not fields.get("family_default"), row["id"])
                    )
                else:
                    kept.add(row["id"])
            if not row["suppliers"]:
                kept.add(row["id"])
    kept.update(min(group)[2] for group in groups.values())
    for kind in ("builtin", "providers"):
        result[kind] = [r for r in result[kind] if r["id"] in kept]


def main() -> None:
    """Read retained evidence only; no service, adapter, engine, or upstream."""
    from .service import V2ModelHubConfigStore

    print(
        json.dumps(
            [
                {"source_id": s.id, "first_candidate": None, "latest": None, **evidence(s)}
                for s in V2ModelHubConfigStore().load().sources
                if _path(s) is not None
            ],
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
