"""Host-owned admission for the optional macOS and Windows desktop tools."""

from __future__ import annotations

import ipaddress
import json
import os
from pathlib import Path
import socket
import sys
import threading
from urllib.parse import urlsplit
import uuid

import psutil

from config.atomic_io import write_atomic
from config.paths import get_config_path
from config.v2_config import V2Config, config_recovery_refusal
from vibe.declared_proxy import ORIGINS_ENV, normalize_origin, origin_entries


DESKTOP_OBSERVE = "get_avibe_desktop_state"
DESKTOP_INPUT = "avibe_desktop_input"
DESKTOP_TOOLS = frozenset({DESKTOP_OBSERVE, DESKTOP_INPUT})
DESKTOP_POLICY_FILE = "desktop-control-policy.json"

_policy_lock = threading.Lock()
_policy_boot = uuid.uuid4().hex[:8]
_policy_revision_generation = 0


def _config_stamp(path: Path) -> list[int]:
    if sys.platform == "win32":
        from core.computer_windows import windows_config_stamp

        return windows_config_stamp(path)
    record = path.stat(follow_symlinks=False)
    modified = divmod(record.st_mtime_ns, 1_000_000_000)
    changed = divmod(record.st_ctime_ns, 1_000_000_000)
    return [record.st_dev, record.st_ino, record.st_size, *modified, *changed]


def desktop_control_enabled() -> bool:
    if sys.platform not in {"darwin", "win32"}:
        return False
    try:
        config = V2Config.load(recover=False)
        return _admits_desktop(config)
    except (OSError, ValueError):
        return False


def _admits_desktop(config: V2Config) -> bool:
    return config.runtime.computer_use_desktop_enabled and not config_recovery_refusal(config, "ui", "runtime")


def _protected_origins(config: V2Config, ports: list[int]) -> list[str]:
    """Use configured public aliases and the host's active interface addresses."""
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


def _write_policy(target: Path, data: str) -> None:
    if sys.platform != "win32":
        write_atomic(target, data)
        return
    from config.atomic_io import replace_snapshot
    from core.private_fs import windows_security

    # Create with a private DACL before writing any bytes, not chmod or
    # make_private_file after publication. Never repair the config's ACL.
    fd, temporary = windows_security().create_private_temporary_file(target)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            fd = -1
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        replace_snapshot(temporary, target)
    finally:
        if fd >= 0:
            os.close(fd)
        temporary.unlink(missing_ok=True)


def publish_desktop_policy(state_path: Path) -> bool:
    """Bind protected origins to the current config revision before forwarding.

    The native helper rechecks this revision on dispatch. A concurrent config
    write can therefore revoke old observations even if no Python caller returns.
    """
    return _publish_desktop_policy(state_path, interrupt=False)


def republish_desktop_policy_revision(state_path: Path) -> bool:
    """Revoke outstanding desktop frames without modifying the user's config."""
    try:
        return _publish_desktop_policy(state_path, interrupt=True)
    except Exception:
        # Even an unexpected config or filesystem failure must not break Stop.
        return False


def _publish_desktop_policy(state_path: Path, *, interrupt: bool) -> bool:
    global _policy_revision_generation
    if sys.platform not in {"darwin", "win32"}:
        return False
    try:
        path = get_config_path().absolute()
        stamp = _config_stamp(path)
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
            "configuration_path": str(path),
            "configuration_stamp": stamp,
            "protected_local_ports": ordered_ports,
            "protected_origins": _protected_origins(config, ordered_ports),
        }
        # Pick the generation and replace the file in one critical section. Even
        # a publish started before Stop must retain the latest interruption.
        with _policy_lock:
            if _config_stamp(path) != stamp:
                return False
            if interrupt:
                _policy_revision_generation += 1
            revision = ".".join(map(str, stamp))
            if _policy_revision_generation:
                revision += f":{_policy_boot}:{_policy_revision_generation}"
            payload["revision"] = revision
            _write_policy(
                state_path.with_name(DESKTOP_POLICY_FILE),
                json.dumps(payload, separators=(",", ":")),
            )
        return True
    except (OSError, ValueError, psutil.Error):
        return False
