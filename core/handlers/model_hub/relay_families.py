"""Source-local effort choices inferred from a relay's exact discovered IDs."""

from dataclasses import dataclass
from functools import lru_cache
from typing import Iterator, Mapping

from config.v2_config import ModelHubModelConfig, ModelHubSourceConfig
from .identifiers import canonical_model_id
from .reasoning_tiers import ordered_efforts

# Not every menu token is a model suffix (e.g. client presets, or disabling reasoning).
_SUFFIXES = frozenset({"minimal", "low", "medium", "high", "xhigh", "max"})


@dataclass(frozen=True)
class RelayFamily:
    base: str
    members: Mapping[str, str]
    bare: bool

    def target(self, effort: str | None) -> str | None:
        if effort:
            # A bare endpoint can take a native effort. Never substitute a different fixed tier.
            return self.members.get(effort, self.base if self.bare else None)
        if self.bare:
            return self.base
        return self.members.get("medium") or self.members.get("high") or next(iter(self.members.values()))

    def fields(self) -> dict:
        return {"family_id": self.base, "family_efforts": list(self.members)}


@lru_cache(maxsize=64)
def _families(ids: tuple[str, ...]) -> Mapping[str, RelayFamily]:
    groups: dict[str, dict[str, str]] = {}
    literal = set(ids)
    for mid in ids:
        base, dash, level = mid.rpartition("-")
        if dash and level in _SUFFIXES and canonical_model_id(base) == base:
            groups.setdefault(base, {})[level] = mid
    # A nested group must not turn an existing fixed tier into a selector.
    return {
        base: RelayFamily(base, {level: members[level] for level in ordered_efforts(list(members))}, base in literal)
        for base, members in groups.items()
        if len(members) >= 2 and base.rpartition("-")[2] not in _SUFFIXES
    }


def relay_families(source: ModelHubSourceConfig, backend: str) -> Mapping[str, RelayFamily]:
    if backend == "opencode" or source.kind != "api_key" or source.supply_channel != "hub" or source.protocol == "search":
        return {}
    return _families(tuple(m.id for m in source.models if not m.retired and m.provenance == "discovered"))


def offered_models(
    source: ModelHubSourceConfig, backend: str, *, fold: bool = True,
) -> Iterator[tuple[ModelHubModelConfig, str]]:
    """Pair live rows with new menu keys without changing inventory or saved keys."""
    families = relay_families(source, backend) if fold else {}
    for model in source.models:
        if not model.retired:
            family = families.get(model.id.rpartition("-")[0])
            yield model, family.base if family and model.id in family.members.values() else model.id
