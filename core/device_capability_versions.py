"""Per-capability compatibility without changing the released iPhone manifest."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Mapping


class CapabilityManifestError(ValueError):
    pass


@dataclass(frozen=True)
class CapabilityCompatibility:
    capability: str
    state: str
    version: int | None = None
    update_side: str | None = None


def _versions(values: object) -> tuple[int, ...]:
    if (
        not isinstance(values, list)
        or not values
        or any(type(value) is not int or value < 1 for value in values)
    ):
        raise CapabilityManifestError("capability versions must be positive integers")
    return tuple(sorted(set(values)))


def offered_versions(device_kind: str, manifest: Mapping[str, object]) -> dict[str, tuple[int, ...]]:
    """Read released v1 iPhone manifests and the additive per-capability shape.

    The v1 wire and persisted JSON stay byte-for-byte valid. The generic shape is
    not exposed by an ingress route yet; later device kinds can adopt it without
    changing iPhone behavior.
    """
    contract = manifest.get("contract")
    capabilities = manifest.get("capabilities")
    if not isinstance(capabilities, Mapping):
        raise CapabilityManifestError("capabilities must be an object")
    if contract == 1 and device_kind == "iphone_app":
        if any(not isinstance(name, str) or not isinstance(state, str) for name, state in capabilities.items()):
            raise CapabilityManifestError("legacy capabilities must be string states")
        return {name: (1,) for name in capabilities}
    if contract != 2:
        raise CapabilityManifestError("unsupported capability manifest contract")
    result: dict[str, tuple[int, ...]] = {}
    for name, offer in capabilities.items():
        if not isinstance(name, str) or not name or not isinstance(offer, Mapping):
            raise CapabilityManifestError("invalid capability offer")
        if set(offer) != {"versions"}:
            raise CapabilityManifestError("invalid capability offer fields")
        result[name] = _versions(offer["versions"])
    return result


def compatibility(
    capability: str,
    device_versions: Iterable[int] | None,
    instance_versions: Iterable[int],
) -> CapabilityCompatibility:
    instance = tuple(sorted(set(instance_versions)))
    if not instance or any(type(value) is not int or value < 1 for value in instance):
        raise ValueError("instance capability versions must be positive integers")
    if device_versions is None:
        return CapabilityCompatibility(capability, "unavailable")
    device = tuple(sorted(set(device_versions)))
    if not device or any(type(value) is not int or value < 1 for value in device):
        raise CapabilityManifestError("device capability versions must be positive integers")
    common = sorted(set(device) & set(instance))
    if common:
        return CapabilityCompatibility(capability, "ready", version=common[-1])
    update_side = "device" if max(device) < min(instance) else "instance"
    return CapabilityCompatibility(capability, "update_required", update_side=update_side)


def negotiate(
    device_kind: str,
    manifest: Mapping[str, object],
    supported: Mapping[str, Iterable[int]],
) -> dict[str, CapabilityCompatibility]:
    offers = offered_versions(device_kind, manifest)
    return {
        capability: compatibility(capability, offers.get(capability), versions)
        for capability, versions in supported.items()
    }
