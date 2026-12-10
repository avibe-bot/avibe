"""Disposable, credential-scoped declaration from ordinary Gemini subscription discovery.

The transport inventory and old catalogs remain rc14 documents. The picker is a
view; invocation consults the exact Source again, never a merged picker ladder.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from functools import lru_cache
import json
import logging
from pathlib import Path

from config.paths import get_state_dir
from config.v2_config import ModelHubConfig, ModelHubRouteHopConfig, ModelHubSourceConfig
from .capability_evidence import identity_digest
from .events import contains_credential_material
from .identifiers import canonical_model_id
from .state_file import write_state_document


def _path(source: ModelHubSourceConfig) -> Path | None:
    if not (
        source.kind == "subscription"
        and source.vendor == "gemini"
        and source.supply_channel == "hub"
        and source.credential_ref
    ):
        return None
    digest = identity_digest(source).split(":")[1]
    return get_state_dir() / "model-hub" / "family-listings" / source.id / (digest + ".json")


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
    for key in ("first_candidate", "latest", "accepted"):
        item = doc.get(key)
        if key == "accepted" and key in doc and item is None:
            result[key] = None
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


def evidence(source):
    return {k: v for k, v in _document(source).items() if k != "accepted"}


# Only the cloned, proposed Source participates in a mutation's trial inspection.
# Readers of the previous config (and concurrent launches) keep the committed view.
_trial = ContextVar("model_hub_family_listing_trial", default=None)


def accepted_listing(source):
    trial = _trial.get()
    if trial is not None and trial[0] is source:
        return trial[1]
    doc = _document(source)
    return doc.get("accepted", doc.get("latest"))


@contextmanager
def trial_listing(source, proposed):
    token = _trial.set((source, proposed))
    try:
        yield
    finally:
        _trial.reset(token)


def record_listing(source: ModelHubSourceConfig, listing, *, observe_only=False):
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
        if observe_only:
            accepted = old.get("accepted", old.get("latest"))
            if accepted != latest:
                doc["accepted"] = accepted
        if doc != old:
            write_state_document(path, doc)
        return latest
    except (OSError, ValueError, TypeError):
        logging.getLogger(__name__).warning("Could not retain family listing for %s", source.id)


def registration_ids(source):
    latest = accepted_listing(source) or {}
    if latest.get("status") in ("complete", "unavailable"):
        return frozenset(r["id"] for r in latest["models"])
    return None


def active_rows(source):
    latest = accepted_listing(source) or {}
    if latest.get("status") not in ("complete", "unavailable"):
        return {}
    ids = {model.id for model in source.models if not model.retired}
    return {r["id"]: Member(**r) for r in latest["models"] if r["id"] in ids}


def project_source(source, *, picker=False):
    facts = active_rows(source)
    if not facts:
        return source
    levels = {}
    for row in facts.values():
        if row.family_id and row.family_level and (not picker or row.selectable != "no"):
            levels.setdefault(row.family_id, []).append(row.family_level)
    rows = []
    seen = set()
    for model in source.models:
        member = facts.get(model.id)
        if picker and member and member.selectable == "no" and model.provenance == "discovered":
            continue
        family = member.family_id if member and member.family_id else model.id
        if family not in levels or model.retired:
            rows.append(model)
        elif family not in seen:
            seen.add(family)
            rows.append(
                replace(
                    model,
                    id=family,
                    display_name=None,
                    reasoning_efforts=levels[family],
                    reasoning_efforts_source="upstream",
                )
            )
    return replace(source, models=rows)


def source_payload(source):
    payload = project_source(source).to_payload()
    facts = active_rows(source)
    families = {row.family_id for row in facts.values() if row.family_id and row.family_level}
    if families:
        payload["test_models"] = source.to_payload()["models"]
    for row in payload["models"]:
        if row["id"] in families and not row.get("retired"):
            row["family_efforts"] = list(row["reasoning_efforts"])
            row["member_ids"] = [
                m.id
                for m in source.models
                if not m.retired
                and ((fact.family_id if (fact := facts.get(m.id)) and fact.family_id else m.id) == row["id"])
            ]
    return payload


class FamilyMenu:
    """A single read view; aliases describe the first actual supplier of an old selection."""

    def __init__(self, config, backend, *, display_aliases=True, now=None, admitted_hub=False):
        self.config = config
        self.backend = backend
        agent = config.agents[backend]
        sources = {s.id: s for s in config.sources}
        self.hidden = set()
        non_offers = set()
        other_offers = set()
        self.levels = {}
        self.has_registration = False
        self.registered = {}
        self.aliases = {}
        self.facts = {}
        self.menu_ids = {}
        active = agent.mode == "hub" or admitted_hub
        order = list(agent.sources.order) if active else []
        # Only ordered Sources contribute automatic offers. A saved route can still
        # consult its exact out-of-order owner when translating a legacy selection.
        for sid in order:
            source = sources.get(sid)
            if source is None or not ModelHubConfig.source_eligible_for_backend(source, backend):
                continue
            ids = registration_ids(source)
            if ids is not None:
                self.registered[sid] = ids
                self.has_registration = True
            facts = active_rows(source)
            if facts:
                self.facts[sid] = facts
            for model in source.models:
                if model.retired:
                    continue
                fact = facts.get(model.id)
                if model.provenance == "discovered" and fact and fact.selectable == "no":
                    non_offers.add(model.id)
                else:
                    other_offers.add(model.id)
            for m in facts.values():
                if display_aliases and m.selectable == "no":
                    continue
                if m.family_id and m.family_level:
                    self.aliases.setdefault(m.id, (m.family_id, m.family_level))
                    levels = self.levels.setdefault(m.family_id, [])
                    if m.family_level not in levels:
                        levels.append(m.family_level)
        self.hidden = non_offers - other_offers
        self.filter_sources = bool(non_offers)
        if self.levels and display_aliases:
            # An old exact route (including a manual override or health fallback) is still its owner.
            from .resolver import resolve_model_hub_turn

            owners = dict(self.facts)
            for source_id in {h.source_id for route in agent.routes.values() for h in route.hops} - set(order):
                if source_id in sources and config.source_eligible_for_backend(sources[source_id], backend):
                    owners[source_id] = active_rows(sources[source_id])
            for model in agent.models:
                if model.id not in self.aliases:
                    continue
                route = resolve_model_hub_turn(config, backend, model.id, now=now)
                for sid, target in route.source_model_ids:
                    member = owners.get(sid, {}).get(target)
                    visible = (
                        member.family_id if member and member.family_id and member.selectable != "no" else model.id
                    )
                    self.menu_ids.setdefault(model.id, {})[visible] = None
                owner = (
                    (route.source.id, route.target_model)
                    if route.source
                    else next(iter(route.source_model_ids), (None, None))
                )
                actual = owners.get(owner[0], {}).get(owner[1])
                if actual and actual.family_id and actual.selectable != "no":
                    self.aliases[model.id] = (actual.family_id, actual.family_level)
                else:
                    self.aliases.pop(model.id, None)

    def lost_dispatch_addresses(self, updated):
        """Membership alone cannot distinguish a retained hop whose level or default changed."""
        for family, levels in self.levels.items():
            for effort in [None, *levels]:
                before = self.route(self.config, self.backend, family, effort)
                if not before:
                    continue
                after = updated.route(updated.config, self.backend, family, effort)
                if after is None:
                    # Without a declaration the resolver can still serve a literal/manual route.
                    from .resolver import resolve_model_hub_turn

                    remaining = set(resolve_model_hub_turn(updated.config, self.backend, family).source_model_ids)
                else:
                    remaining = {(h.source_id, h.model_id) for h in after}
                for position, hop in enumerate(before, 1):
                    if (hop.source_id, hop.model_id) not in remaining:
                        yield dict(
                            backend=self.backend,
                            menu_model=family,
                            source_id=hop.source_id,
                            model_id=hop.model_id,
                            position=position,
                            family_effort=effort,
                        )

    def suppliers(self, family):
        sources = {s.id: s for s in self.config.sources}
        return [
            dict(source_id=h.source_id, source_name=sources[h.source_id].display_name, model_id=h.model_id)
            for h in self.route(self.config, self.backend, family, None, offerings=True) or ()
            if h.source_id in sources
        ]

    def inspect(self, model, *, catalog=False, effort=None, **health):
        """Inspect transport rows; a grouped, saved manual mapping keeps its exact chain."""
        from .resolver import resolve_model_hub_turn

        agent = self.config.agents[self.backend]
        if catalog and not (model in agent.routes and agent.routes[model].hops):
            model = next(
                (
                    m.id
                    for m in agent.models
                    if m.id in agent.routes and agent.routes[m.id].hops and self.display(m.id)[0] == model
                ),
                model,
            )
        hops = self.route(self.config, self.backend, model, effort, structural=effort is None)
        return resolve_model_hub_turn(self.config, self.backend, model, declared_hops=hops, **health)

    def display(self, mid):
        return self.aliases.get(mid, (mid, None))

    def catalog_ids(self, raw_id):
        return (
            self.menu_ids.get(raw_id)
            or dict.fromkeys(
                m.family_id
                for facts in self.facts.values()
                if (m := facts.get(raw_id)) and m.family_id and m.selectable != "no"
            )
            or {self.display(raw_id)[0]: None}
        )

    def rename_projection(self, family):
        """An ID change is a one-to-one move of a stored menu row and its route."""
        if family not in self.levels:
            return {}
        agent = self.config.agents[self.backend]
        owners = [m for m in agent.models if family in self.catalog_ids(m.id)]
        if (
            len(owners) != 1
            or len(self.catalog_ids(owners[0].id)) != 1
            or (owners[0].id != family and family in agent.routes)
        ):
            return {"renameable": False}
        return {}

    def project(self, config, backend):
        if not self.levels and not self.filter_sources:
            return config
        agent = config.agents[backend]
        rows = []
        seen = set()
        for model in agent.models:
            if (
                model.id in self.hidden
                and model.origin not in ("manual", "models_dev")
                and not agent.routes.get(model.id)
            ):
                continue
            # A transport id may describe different families on two Sources.
            for fid in self.catalog_ids(model.id):
                if fid in seen:
                    continue
                seen.add(fid)
                rows.append(
                    replace(
                        model, id=fid, display_name=None, reasoning_efforts=self.levels[fid], supports_reasoning=True
                    )
                    if fid in self.levels
                    else model
                )
        return replace(
            config,
            sources=[project_source(s, picker=True) for s in config.sources],
            agents={**config.agents, backend: replace(agent, models=rows)},
        )

    def expand_catalog_edit(self, config, backend, baseline, desired, moves):
        """Translate a grouped catalog diff, not its display values, back to stored rows."""
        if not self.levels:
            return baseline, desired, moves
        from dataclasses import fields

        stored = config.agents[backend].models
        projected = {m.id: m for m in self.project(config, backend).agents[backend].models}
        base = {m.id: m for m in baseline}
        # Ungrouped/old clients still submit the exact catalog they read.
        grouped = {fid for fid in self.levels if fid in base and fid in projected}
        if not grouped:
            return baseline, desired, moves

        from .service import ModelHubError

        if any(base[fid] != projected[fid] for fid in grouped):
            raise ModelHubError("backend_model_conflict", status=409)

        owners = {fid: [raw for raw in stored if fid in self.catalog_ids(raw.id)] for fid in grouped}
        exact_moves = {}
        reverse = {new: old for old, new in moves.items() if old in grouped}
        for old, new in moves.items():
            if old in grouped and (
                self.rename_projection(old) or new in projected or new in self.levels or old in {m.id for m in desired}
            ):
                raise ModelHubError("backend_model_conflict", status=409)
            raw_id = owners[old][0].id if old in grouped else old
            if raw_id in exact_moves:
                raise ModelHubError("backend_model_conflict", status=409)
            exact_moves[raw_id] = new

        def expand(seq, *, renamed=False):
            rows = {}
            edits = {}  # per persisted identity, across all its displayed families
            for model in seq:
                fid = reverse.get(model.id, model.id) if renamed else model.id
                if fid not in grouped:
                    rows[model.id] = model
                    continue
                changes = {
                    f.name: getattr(model, f.name)
                    for f in fields(model)
                    if f.name not in {"id", "reasoning_efforts", "supports_reasoning"}
                    and getattr(model, f.name) != getattr(base[fid], f.name)
                }
                for raw in owners[fid]:
                    target = model.id if fid != model.id else raw.id
                    patch = edits.setdefault(target, {})
                    for name, value in changes.items():
                        if name in patch and patch[name] != value:
                            raise ModelHubError(
                                "backend_model_conflict",
                                status=409,
                                data={
                                    "reason": "shared_catalog_row_conflicting_edits",
                                    "model_id": raw.id,
                                    "field": name,
                                },
                            )
                        patch[name] = value
                    rows[target] = replace(raw, id=target, **patch)
            return list(rows.values())

        return expand(baseline), expand(desired, renamed=True), exact_moves

    def route(self, config, backend, family, effort, *, structural=False, offerings=False):
        """Resolve substitutions only inside the selected route tier. A literal hop stays literal.

        A structural inspection lists possible transports, not permission to send without effort.
        Offering inspections additionally exclude hidden members and need no saved catalog row.
        """
        from .resolver import matching_v1_model_id, source_eligible_for_backend

        if family not in self.levels:
            return None
        agent = config.agents[backend]
        manual = agent.routes.get(family)
        if (
            not offerings
            and not (manual and manual.hops)
            and not any(
                model.id == family
                or any((m := rows.get(model.id)) and m.family_id == family for rows in self.facts.values())
                for model in agent.models
            )
        ):
            return None  # unlisted is not an unsupported effort
        sources = {s.id: s for s in config.sources}
        explicit = bool(manual and manual.hops)
        if explicit:
            # A custom chain is already addressed. Never expand, reorder, or substitute its targets.
            return tuple(manual.hops)
        chain = (ModelHubRouteHopConfig(sid, family) for sid in agent.sources.order)
        result = []
        for hop in chain:
            sid = hop.source_id
            source = sources.get(sid)
            facts = self.facts.get(sid, {})
            members = [m for m in facts.values() if m.family_id == family]
            if members:
                for m in members:
                    if offerings and m.selectable == "no":
                        continue
                    if structural or offerings or (m.family_level == effort if effort else m.family_default):
                        result.append(ModelHubRouteHopConfig(sid, m.id))
            if source and source_eligible_for_backend(source, backend):
                literal = matching_v1_model_id(
                    backend=backend, requested_model=family, source=source, include_manual=True
                )
                if (
                    literal
                    and not any(m.id == literal for m in members)
                    and (not offerings or literal not in facts or facts[literal].selectable != "no")
                ):
                    result.append(ModelHubRouteHopConfig(sid, literal))
        return tuple(result)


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
