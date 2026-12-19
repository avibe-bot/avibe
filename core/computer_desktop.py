"""Host-owned admission for the optional macOS desktop tools."""

from __future__ import annotations

import ipaddress
import json
import os
from pathlib import Path
import socket
import sys
from urllib.parse import urlsplit

import psutil

from config.atomic_io import write_atomic
from config.paths import get_config_path
from config.v2_config import V2Config, config_recovery_refusal
from vibe.declared_proxy import ORIGINS_ENV, normalize_origin, origin_entries


DESKTOP_OBSERVE = "get_avibe_desktop_state"
DESKTOP_INPUT = "avibe_desktop_input"
DESKTOP_TOOLS = frozenset({DESKTOP_OBSERVE, DESKTOP_INPUT})
DESKTOP_POLICY_FILE = "desktop-control-policy.json"


def desktop_owner_admitted(context: object) -> bool:
    """Return whether a Controller-owned Turn is the local instance Owner.

    The desktop capability is deliberately narrower than ordinary instance
    ownership: a remote Owner may manage this instance but must not be able to
    move the host's real pointer. The context comes from the Controller's
    admitted Turn, never from a request field.
    """

    if getattr(context, "platform", None) != "avibe":
        return False
    if getattr(context, "user_id", None) == "local":
        return True
    return False


def _config_stamp(path: Path) -> list[int]:
    record = path.stat(follow_symlinks=False)
    modified = divmod(record.st_mtime_ns, 1_000_000_000)
    changed = divmod(record.st_ctime_ns, 1_000_000_000)
    return [record.st_dev, record.st_ino, record.st_size, *modified, *changed]


def desktop_control_enabled() -> bool:
    if sys.platform != "darwin":
        return False
    try:
        config = V2Config.load(recover=False)
        return _admits_desktop(config)
    except (OSError, ValueError):
        return False


def _admits_desktop(config: V2Config) -> bool:
    return config.runtime.computer_use_desktop_enabled and not config_recovery_refusal(config, "ui", "runtime")


def _protected_origins(config: V2Config, ports: list[int]) -> list[str]:
    """Use configured public aliases and the Mac's active interface addresses."""
    normalized = {
        origin for entry in origin_entries(config, os.environ.get(ORIGINS_ENV, ""))
        if (origin := normalize_origin(entry)) is not None
    }
    cloud = config.remote_access.vibe_cloud
    for value in (getattr(cloud, "public_url", ""), getattr(cloud, "backend_url", "")):
        if not isinstance(value, str):
            continue
        raw = value.strip().rstrip("/")
        parsed = urlsplit(raw)
        candidate = (
            f"{parsed.scheme}://{parsed.netloc}"
            if parsed.scheme and parsed.netloc
            else raw
        )
        if (origin := normalize_origin(candidate)) is not None:
            normalized.add(origin)
    hostname = socket.gethostname().strip().removesuffix(".")
    hosts = {hostname, config.ui.setup_host.strip().strip("[]")}
    if hostname and "." not in hostname:
        hosts.add(f"{hostname}.local")
    for addresses in psutil.net_if_addrs().values():
        for address in addresses:
            if address.family in {socket.AF_INET, socket.AF_INET6}:
                hosts.add(address.address.split("%", 1)[0])
    for host in hosts:
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            rendered = host
        else:
            rendered = f"[{ip}]" if ip.version == 6 else str(ip)
        for scheme in ("http", "https"):
            for port in ports:
                origin = normalize_origin(f"{scheme}://{rendered}:{port}")
                if origin is not None:
                    normalized.add(origin)
    return sorted(normalized)


def publish_desktop_policy(state_path: Path) -> bool:
    """Bind protected origins to the current config revision before forwarding.

    The native helper rechecks this revision on dispatch. A concurrent config
    write can therefore revoke old observations even if no Python caller returns.
    """
    if sys.platform != "darwin":
        return False
    try:
        path = get_config_path().absolute()
        revision = _config_stamp(path)
        config = V2Config.load(path, recover=False)
        if not _admits_desktop(config):
            return False
        ports = {config.ui.setup_port}
        if override := os.environ.get("VIBE_UI_PORT"):
            ports.add(int(override))
        if any(type(port) is not int or not 1 <= port <= 65535 for port in ports):
            return False
        ordered_ports = sorted(ports)
        payload = {
            "enabled": True,
            "revision": ".".join(map(str, revision)),
            "configuration_path": str(path),
            "configuration_stamp": revision,
            "protected_local_ports": ordered_ports,
            "protected_origins": _protected_origins(config, ordered_ports),
        }
        if _config_stamp(path) != revision:
            return False
        write_atomic(
            state_path.with_name(DESKTOP_POLICY_FILE),
            json.dumps(payload, separators=(",", ":")),
        )
        return True
    except (OSError, ValueError, psutil.Error):
        return False
