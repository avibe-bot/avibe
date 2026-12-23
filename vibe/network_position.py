"""The published local binding, not connector health, decides setup-network trust."""

from __future__ import annotations

from enum import Enum

from config import paths
from config.v2_config import NetworkConfigSnapshot, V2Config, config_recovery_refusal


class BindingState(Enum):
    UNBOUND = "unbound"
    BOUND = "bound"
    UNAVAILABLE = "unavailable"


def _reset_absent() -> bool:
    # AV-13's durable gate outlives its config clear. Only ENOENT means absent,
    # including on recovery from an interrupted reset; never follow a link.
    try:
        paths.get_remote_binding_reset_path().lstat()
    except FileNotFoundError:
        return True
    except OSError:
        pass
    return False


def binding_state(config: V2Config | NetworkConfigSnapshot | None) -> BindingState:
    if config is None or config_recovery_refusal(config, "remote_access") or not _reset_absent():
        return BindingState.UNAVAILABLE
    cloud = getattr(getattr(config, "remote_access", None), "vibe_cloud", None)
    if cloud is None:
        return BindingState.UNAVAILABLE
    if all((cloud.instance_id.strip(), cloud.has_credential('instance_secret'), cloud.backend_url.strip())):
        return BindingState.BOUND
    if any((cloud.instance_id, cloud.client_id, cloud.has_any_credential())):
        return BindingState.UNAVAILABLE
    return BindingState.UNBOUND


def position_snapshot(*, recover: bool = True) -> tuple[NetworkConfigSnapshot | None, BindingState]:
    """Share only immutable file inputs. Observe reset intent on every call."""
    try:
        config = V2Config.read_network(recover=recover)
        return config, binding_state(config)
    except Exception:
        # An unreadable snapshot is an admission result, also for an idle
        # stream: do not let a reader failure terminate just its watchdog.
        return None, BindingState.UNAVAILABLE
