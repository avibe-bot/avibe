"""Host-owned admission for the optional macOS desktop tools."""

from __future__ import annotations

from collections.abc import Mapping
import hmac
import ipaddress
import json
import os
from pathlib import Path
import socket
import sys
import time
from urllib.parse import urlsplit

import psutil
from sqlalchemy.engine import Connection
from sqlalchemy.exc import SQLAlchemyError

from config.atomic_io import write_atomic
from config.paths import get_config_path
from config.v2_config import V2Config, config_recovery_refusal
from vibe.declared_proxy import ORIGINS_ENV, normalize_origin, origin_entries


DESKTOP_OBSERVE = "get_avibe_desktop_state"
DESKTOP_INPUT = "avibe_desktop_input"
DESKTOP_TOOLS = frozenset({DESKTOP_OBSERVE, DESKTOP_INPUT})
DESKTOP_POLICY_FILE = "desktop-control-policy.json"
DESKTOP_INPUT_AUTHORITY = "computer_use_desktop_owner"
DESKTOP_TOKEN_HEADER = "X-Avibe-Computer-Use-Desktop-Token"


def desktop_caller_verified(admission, credential: str | None) -> bool:
    token = admission.turn.desktop_token
    return bool(
        admission.desktop_owner and token and credential and credential.isascii()
        and hmac.compare_digest(token, credential)
    )


def web_desktop_input_authority(
    authorization: object,
    identity: object,
    author_id: str | None,
    *,
    direct_local_browser: bool,
) -> dict[str, object] | None:
    """Capture only authenticated Owner facts in private Delivery history."""
    from vibe.authorization import AuthorizationContext

    if not isinstance(authorization, AuthorizationContext) or not authorization.is_instance_owner:
        return None
    if not desktop_control_enabled():
        return None
    if not authorization.is_remote:
        return {"author_id": "local"} if direct_local_browser and author_id == "local" else None
    if not (
        isinstance(identity, Mapping)
        and authorization.subject
        and authorization.subject == identity.get("sub")
        and author_id == f"remote:{authorization.subject}"
        and authorization.instance_id
        and identity.get("instance_id") == authorization.instance_id
        and identity.get("_device_binding")
        and identity.get("browser_session_id")
    ):
        return None
    return {
        "author_id": author_id,
        "instance_id": authorization.instance_id,
        "vibe_instance_authorization_revision": authorization.authorization_revision,
        **{
            key: identity[key]
            for key in ("sub", "_device_binding", "browser_session_id", "authorization_ref", "exp", "auth_time", "iat")
            if key in identity
        },
    }


def _remote_desktop_owner_current(connection: Connection, authority: dict) -> bool:
    """Use the same signed-session fences as Web, without cloud I/O."""
    from storage import remote_access_authorization_service as records
    from vibe import remote_access

    config = V2Config.read_network(recover=False)
    cloud = config.remote_access.vibe_cloud
    instance_id, subject = authority.get("instance_id"), authority.get("sub")
    revision = authority.get("vibe_instance_authorization_revision")
    now = int(time.time())
    if not (
        cloud.enabled and instance_id == cloud.instance_id and subject
        and authority.get("_device_binding") == remote_access.device_binding(config)
        and remote_access.session_identity_is_current(authority, now=now)
    ):
        return False
    revision_state = remote_access.session_authorization_revision_state(config, authority)
    if revision_state != "current" and not (
        revision_state == "not_configured" and cloud.instance_kind != "organization" and revision is None
    ):
        return False
    reference = authority.get("authorization_ref")
    if isinstance(reference, str) and reference:
        record = records.load_reference_record(
            reference=reference, instance_id=instance_id, subject=subject, now=now, connection=connection,
        )
    else:
        record = records.load_scoped_in_transaction(
            connection, instance_id=instance_id, subject=subject, scope_kind="instance", scope_ref=instance_id,
        )
    claims = (record or {}).get("claims", {})
    return bool(
        record and record["authorization_state"] == "current"
        and claims.get("vibe_instance_role") == "owner"
        and claims.get("vibe_instance_authorization_revision") == revision
    )


def desktop_owner_admitted(connection: Connection, turn_id: str, initial_delivery_id: str) -> bool:
    """All inputs that can reach this exact Turn must attest the same Owner.

    Claimed initial inputs and possibly written steers count before they reach
    the model. A queued input only affects the next Turn's authority.
    """
    from storage import message_deliveries as deliveries

    try:
        rows = deliveries.deliveries_for_turn(connection, turn_id)
        inputs = [
            row for row in rows
            if row["state"] in deliveries.POSSIBLY_WRITTEN_DELIVERY_STATES
            or (row["state"] == "claimed" and row.get("turn_id") == turn_id)
        ]
        initial = next((row for row in inputs if row["id"] == initial_delivery_id), None)
        if initial is None or initial.get("turn_role") != "initial":
            return False
        first = deliveries.delivery_admission_context(initial).get(DESKTOP_INPUT_AUTHORITY)
        if not isinstance(first, dict):
            return False
        author_id = first.get("author_id")
        if not isinstance(author_id, str) or not author_id:
            return False
        for row in inputs:
            proof = deliveries.delivery_admission_context(row).get(DESKTOP_INPUT_AUTHORITY)
            payload = deliveries.execution_delivery_payload(connection, row)
            if not (
                isinstance(proof, dict)
                and payload.get("platform") == "avibe" and payload.get("source") == "user"
                and payload.get("author") == "user" and payload.get("author_id") == author_id == proof.get("author_id")
            ):
                return False
            if author_id == "local":
                if proof != {"author_id": "local"}:
                    return False
            elif author_id != f"remote:{proof.get('sub')}" or not _remote_desktop_owner_current(connection, proof):
                return False
        return True
    except (OSError, ValueError, TypeError, KeyError, SQLAlchemyError):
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
