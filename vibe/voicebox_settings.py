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
    "no_lan_address": 409,
    "invalid_bot": 400,
    "invalid_request": 400,
    "plugin_unsupported": 409,
    "listener_failed": 503,
    "state_unavailable": 409,
    "stop_listener_first": 409,
}


class VoiceboxError(Exception):
    def __init__(self, code: str, **detail: Any):
        super().__init__(code)
        self.code = code
        self.detail = detail

    @property
    def status(self) -> int:
        return ERROR_STATUS.get(self.code, 500)


def state_dir() -> Path:
    """This instance's pairing directory. Never caller-supplied."""
    return paths.get_state_dir() / "voicebox"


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


def project(status: dict[str, Any] | None, bots: list[dict[str, Any]], unsupported: str | None) -> dict[str, Any]:
    """The only shape the browser sees."""
    if status is None:
        return {"installed": False, "reason": unsupported, "bots": _bot_options(bots)}
    binding = status.get("binding") or None
    listener = status.get("listener")
    return {
        "installed": True,
        # The plugin found its identity without its state and refuses everything until the Owner
        # resets pairing (voicebox-pairing-v2-binding-invariant.md).
        "state_unavailable": status.get("state") == "unavailable",
        "running": listener is not None,
        "paired": bool(status.get("paired") and binding),
        "binding": None if not binding else {
            "binding_id": binding["binding_id"],
            "device_id": binding["device_id"],
            "bot": binding["bot"],
            "confirmed": binding.get("confirmed_at") is not None,
        },
        "ota_address": status.get("descriptor") if listener is not None else None,
        "can_unpair": True,  # Code pairing v2 always revokes conditionally on the binding ID.
        "bots": _bot_options(bots),
    }


class VoiceboxSettings:
    """One request's view. ``bots`` lists the Owner's Bots as ``Bot.to_payload()`` dicts."""

    def __init__(self, bots: list[dict[str, Any]], *, plugin_loader: Callable | None = None,
                 address: Callable[[], str | None] | None = None, root: Path | None = None):
        self.bots = bots
        self.service, self.unsupported = (plugin_loader or load_plugin)()
        self.address = address or lan_address
        self.root = root or state_dir()

    def _call(self, operation: str, **arguments) -> dict[str, Any]:
        if self.service is None:
            raise VoiceboxError("plugin_unsupported")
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
            return project(None, self.bots, self.unsupported)
        return project(self._call("status"), self.bots, None)

    def start(self) -> dict[str, Any]:
        if self.service is None:
            raise VoiceboxError("plugin_unsupported")
        host = self.address()
        if host is None:
            raise VoiceboxError("no_lan_address")
        return project(self._call("start", bind=host, port=LISTENER_PORT), self.bots, None)

    def stop(self) -> dict[str, Any]:
        return project(self._call("stop"), self.bots, None)

    def _bot(self, bot_id) -> str:
        if not isinstance(bot_id, str) or bot_id not in {bot["handle"] for bot in self.bots}:
            raise VoiceboxError("invalid_bot")
        return bot_id

    def bind(self, code, bot_id) -> dict[str, Any]:
        bot = self._bot(bot_id)
        if not isinstance(code, str) or not _CODE.fullmatch(code):
            raise VoiceboxError("wrong_or_expired")
        return project(self._call("bind", code=code, bot=bot), self.bots, None)

    def target(self, bot_id) -> dict[str, Any]:
        return project(self._call("target", bot=self._bot(bot_id)), self.bots, None)

    def reset(self) -> dict[str, Any]:
        """Owner's explicit way out of an unavailable state: every device pairs again."""
        return project(self._call("reset"), self.bots, None)

    def unpair(self, binding_id) -> dict[str, Any]:
        if not isinstance(binding_id, str) or not _HEX32.fullmatch(binding_id):
            raise VoiceboxError("binding_changed")
        return project(self._call("unpair", binding_id=binding_id), self.bots, None)
