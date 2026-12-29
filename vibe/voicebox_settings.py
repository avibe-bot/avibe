"""Owner-only voice hardware settings over the optional plugin's code-pairing contract.

The plugin (``avibe_device``) is optional: a missing or older plugin is a normal state, never an
error. Every call operates on this instance's own private pairing directory and nothing else; it
never probes or imports a pairing made through the CLI elsewhere on the machine. Responses are
an allowlisted projection: no device key, counter, code, code hash or request ever leaves here.
Callers must have verified instance-Owner admission first.
"""
from __future__ import annotations

import ipaddress
import re
import socket
from pathlib import Path
from typing import Any, Callable

from config import paths

PLUGIN_API_VERSION = 2
LISTENER_PORT = 8766
_REQUIRED_OPERATIONS = {"status", "start", "stop", "bind", "target", "unpair", "reset"}
_CODE = re.compile(r"[0-9]{6}")
_HEX32 = re.compile(r"[0-9a-f]{32}")
# The firmware accepts exactly these ranges in an instance address.
_LAN_NETWORKS = tuple(ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))

ERROR_STATUS = {
    "wrong_or_expired": 422,
    "too_many_attempts": 429,
    "occupied": 409,
    "binding_changed": 409,
    "stop_device_before_target_change": 409,
    "pair_device_first": 409,
    "listener_already_running": 409,
    "listener_not_desired": 409,
    "listener_unverified": 409,
    "listener_unconfirmed": 504,
    "caller_unverified": 409,
    "no_lan_address": 409,
    "invalid_bot": 400,
    "invalid_request": 400,
    "plugin_unsupported": 409,
    "listener_failed": 503,
    "listener_still_running": 409,
    "busy": 409,
    "state_unavailable": 409,
    "stop_listener_first": 409,
    "unknown_model": 400,
    "voice_hardware_off": 409,
    "plugin_not_installed": 409,
    "unsupported_platform": 409,
    "no_write_access": 409,
    "failed": 500,
    "job_not_found": 404,
}

# Controller ensure refusals a page may name; any other code is a failed start, never a 500.
ENSURE_REFUSALS = frozenset({
    "voice_hardware_off", "plugin_unsupported", "plugin_not_installed", "state_unavailable",
    "unsupported_platform", "no_lan_address", "listener_not_desired", "listener_already_running",
    "listener_unverified", "listener_still_running", "listener_failed", "listener_unconfirmed",
    "caller_unverified", "busy",
})


class VoiceboxError(Exception):
    def __init__(self, code: str, **detail: Any):
        super().__init__(code)
        self.code = code
        self.detail = detail

    @property
    def status(self) -> int:
        return ERROR_STATUS.get(self.code, 500)


# Hardware models this page sets up, by id. Each owns its pairing directory and guide; the codec
# (core.voice_codec_runtime) is what installing its plugin means. M5Stack CoreS3 keeps the
# released directory, so pairings made before models existed are its pairings.
MODELS: dict[str, dict[str, str]] = {
    "m5stack-cores3": {"name": "M5Stack CoreS3", "state_dir": "voicebox"},
}
DEFAULT_MODEL = "m5stack-cores3"


def model_or_error(model: Any) -> str:
    if model is None:
        return DEFAULT_MODEL
    if not isinstance(model, str) or model not in MODELS:
        raise VoiceboxError("unknown_model")
    return model


def state_dir(model: str = DEFAULT_MODEL) -> Path:
    """This instance's pairing directory for one model. Never caller-supplied."""
    return paths.get_state_dir() / MODELS[model]["state_dir"]


def host_name() -> str:
    """The name of the computer running this Avibe: plugins install here, whoever opens the page."""
    import platform
    import subprocess
    import sys

    if sys.platform == "darwin":
        try:
            name = subprocess.run(["/usr/sbin/scutil", "--get", "ComputerName"], capture_output=True,
                                  text=True, timeout=3, check=False).stdout.strip()
            if name:
                return name
        except (OSError, subprocess.SubprocessError):
            pass
    return (platform.node() or "").split(".")[0] or "this computer"


def load_plugin():
    """Return ``(service, None)``, or ``(None, "missing" | "outdated")``."""
    try:
        from avibe_device import v2_service
    except ImportError:
        try:
            import avibe_device  # noqa: F401
        except ImportError:
            return None, "missing"
        return None, "outdated"
    if (getattr(v2_service, "API_VERSION", None) != PLUGIN_API_VERSION
            or not _REQUIRED_OPERATIONS <= set(getattr(v2_service, "OPERATIONS", ()))):
        return None, "outdated"
    return v2_service, None


def lan_address() -> str | None:
    """The private IPv4 this computer uses toward its LAN, or None. Sends no packet."""
    candidates: list[str] = []
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("192.0.2.1", 9))  # TEST-NET-1: selects the default route, sends nothing.
            candidates.append(probe.getsockname()[0])
    except OSError:
        pass
    try:
        import psutil

        for addresses in psutil.net_if_addrs().values():
            candidates.extend(a.address for a in addresses if a.family == socket.AF_INET)
    except Exception:  # noqa: BLE001 - interface enumeration is best effort.
        pass
    for candidate in candidates:
        try:
            address = ipaddress.ip_address(candidate)
        except ValueError:
            continue
        if address.version == 4 and any(address in network for network in _LAN_NETWORKS):
            return str(address)
    return None


def _bot_options(bots: list[dict[str, Any]]) -> list[dict[str, str]]:
    return [{"id": bot["handle"], "name": bot.get("display_name") or bot["handle"]} for bot in bots]


def _binding(binding: dict[str, Any] | None, model: str) -> dict[str, Any] | None:
    if not binding:
        return None
    return {
        "binding_id": binding["binding_id"],
        "device_id": binding["device_id"],
        "bot": binding["bot"],
        "confirmed": binding.get("confirmed_at") is not None,
        "model": model,
    }


def project(status: dict[str, Any] | None, bots: list[dict[str, Any]], unsupported: str | None, *,
            model: str = DEFAULT_MODEL, enabled: bool = True, plugin: dict[str, Any] | None = None) -> dict[str, Any]:
    """The only shape the browser sees."""
    common = {
        "enabled": enabled,
        "model": model,
        "models": [{"id": key, "name": value["name"]} for key, value in MODELS.items()],
        "host_name": host_name(),
        "plugin": plugin or {"state": "missing", "source": None, "version": None, "download_size": None},
        "bots": _bot_options(bots),
    }
    if status is None:
        return {"installed": False, "reason": unsupported, **common}
    binding = status.get("binding") or None
    listener = status.get("listener")
    return {
        "installed": True,
        # The plugin found its identity without its state and refuses everything until the Owner
        # resets pairing (voicebox-pairing-v2-binding-invariant.md).
        "state_unavailable": status.get("state") == "unavailable",
        "running": listener is not None,
        "paired": bool(status.get("paired") and binding),
        "binding": _binding(binding, model),
        "ota_address": status.get("descriptor") if listener is not None else None,
        "can_unpair": True,  # Code pairing v2 always revokes conditionally on the binding ID.
        **common,
    }


class VoiceboxSettings:
    """One request's view of one hardware model. ``bots`` lists the Owner's Bots as
    ``Bot.to_payload()`` dicts; ``enabled`` is the Experimental switch."""

    def __init__(self, bots: list[dict[str, Any]], *, plugin_loader: Callable | None = None,
                 address: Callable[[], str | None] | None = None, root: Path | None = None,
                 model: Any = None, enabled: bool = True, codec: Any = None):
        self.bots = bots
        self.model = model_or_error(model)
        self.enabled = enabled
        if codec is None:
            from core import voice_codec_runtime as codec
        self.codec = codec
        self.service, self.unsupported = (plugin_loader or load_plugin)()
        self.address = address or lan_address
        self.root = root or state_dir(self.model)

    def _project(self, status: dict[str, Any] | None, unsupported: str | None = None) -> dict[str, Any]:
        return project(status, self.bots, unsupported, model=self.model, enabled=self.enabled,
                       plugin=self.codec.status())

    def _ready(self) -> None:
        """Pairing operations need the switch on and this model's plugin installed."""
        if not self.enabled:
            raise VoiceboxError("voice_hardware_off")
        if self.service is None:
            raise VoiceboxError("plugin_unsupported")
        if self.codec.status()["state"] != "installed":
            raise VoiceboxError("plugin_not_installed")

    def _call(self, operation: str, **arguments) -> dict[str, Any]:
        if self.service is None:
            raise VoiceboxError("plugin_unsupported")
        if "source" in arguments and not getattr(self.service, "LISTENER_ACTION_SOURCE", False):
            arguments.pop("source")  # Older API v2 plugins do not take the diagnostic-only label.
        try:
            return getattr(self.service, operation)(self.root, **arguments)
        except ValueError as error:  # PairingError subclasses ValueError; only its code leaves.
            code = getattr(error, "code", None)
            raise VoiceboxError(code if code in ERROR_STATUS else "voicebox_unavailable",
                                **({"retry_after": error.detail["retry_after"]}
                                   if code == "too_many_attempts" and isinstance(getattr(error, "detail", None), dict)
                                   and "retry_after" in error.detail else {})) from None

    def status(self) -> dict[str, Any]:
        if self.service is None:
            return self._project(None, self.unsupported)
        if not self.enabled or self.codec.status()["state"] != "installed":
            return self._project(None, None)
        return self._project(self._call("status"))

    def start(self) -> dict[str, Any]:
        self._ready()
        host = self.address()
        if host is None:
            raise VoiceboxError("no_lan_address")
        return self._project(self._call("start", bind=host, port=LISTENER_PORT, source="settings"))

    def stop(self) -> dict[str, Any]:
        return self._project(self._call("stop", source="settings"))

    def _bot(self, bot_id) -> str:
        if not isinstance(bot_id, str) or bot_id not in {bot["handle"] for bot in self.bots}:
            raise VoiceboxError("invalid_bot")
        return bot_id

    def bind(self, code, bot_id) -> dict[str, Any]:
        self._ready()
        bot = self._bot(bot_id)
        if not isinstance(code, str) or not _CODE.fullmatch(code):
            raise VoiceboxError("wrong_or_expired")
        return self._project(self._call("bind", code=code, bot=bot))

    def target(self, bot_id) -> dict[str, Any]:
        self._ready()
        return self._project(self._call("target", bot=self._bot(bot_id)))

    def reset(self) -> dict[str, Any]:
        """Owner's explicit way out of an unavailable state: every device pairs again."""
        self._ready()
        return self._project(self._call("reset"))

    def unpair(self, binding_id) -> dict[str, Any]:
        self._ready()
        if not isinstance(binding_id, str) or not _HEX32.fullmatch(binding_id):
            raise VoiceboxError("binding_changed")
        return self._project(self._call("unpair", binding_id=binding_id))

    def switch_off(self, *, source: str = "experiment_off") -> None:
        """The Experimental switch going off: the connection point stops; plugin and pairings stay.

        A listener that cannot be stopped is an error, never a quiet success: the caller must not
        record "off" (or remove the codec) while a device could still talk to this computer.
        """
        if self.service is not None:
            self._call("stop", source=source)

    def uninstall(self) -> dict[str, Any]:
        """Remove (or turn off) the codec; the connection point stops first, pairings stay."""
        self.switch_off(source="uninstall")
        result = self.codec.uninstall()
        if not result.get("ok"):
            raise VoiceboxError(result.get("error") or "failed")
        return self.status()
