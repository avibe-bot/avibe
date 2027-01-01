"""Hosted macOS CLI-to-Desktop migration matrix rehearsal (Cases A, B, C1/C2, and E).

Reuses the verified release artifacts, isolated environment setup, control-phase
diffing, SQLite/update_state checks, and AppKit lifecycle helpers from
`smoke_desktop_first_open_attach.py` and process inspection from
`smoke_desktop_case_d.py`.
"""
from __future__ import annotations

from dataclasses import dataclass
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import subprocess
import time
from typing import Any

try:
    from scripts import macos_ax_helper as ax_helper
    from scripts import smoke_desktop_case_d as case_d
    from scripts import smoke_desktop_first_open_attach as base
    from scripts import smoke_published_intel_desktop as intel_smoke
except ImportError:  # pragma: no cover - direct invocation from scripts/
    import macos_ax_helper as ax_helper  # type: ignore[no-redef]
    import smoke_desktop_case_d as case_d  # type: ignore[no-redef]
    import smoke_desktop_first_open_attach as base  # type: ignore[no-redef]
    import smoke_published_intel_desktop as intel_smoke  # type: ignore[no-redef]

REPO_ROOT = Path(__file__).resolve().parents[1]
I18N_EN_PATH = REPO_ROOT / "ui/src/i18n/en.json"
I18N_ZH_PATH = REPO_ROOT / "ui/src/i18n/zh.json"

APP_SUPPORT_REL = case_d.APP_SUPPORT_REL
COMPUTER_USE_STATE_REL = APP_SUPPORT_REL / "computer-use.json"

COMPUTER_USE_DESKTOP_PROFILE = "mac-desktop-control-v2"
COMPUTER_USE_DESKTOP_SNAPSHOT_SHA256 = "45fa1c254091cfd36177949461292457e20e10b67bd4606b810c979093c27fe8"
COMPUTER_USE_DESKTOP_V1_SNAPSHOT_SHA256 = "ea6792faad8df794862b89393f62608912cced1f39a3aa851432106cd8f352f6"
COMPUTER_USE_SESSION_DISPLAY_SHA256 = "e38623596a52f7caf03fc4ec173897af2a336e2baed762dbd0a8c265cc21b3e4"
COMPUTER_USE_FILE_PICKER_PROFILE = "mac-file-picker-v1"
COMPUTER_USE_FILE_PICKER_SNAPSHOT_SHA256 = "8defec3b083a88d626ca322989cee6d9e762967a376cc4a4bbf195eae144b3fd"
DESKTOP_CONTROL_PROFILES = frozenset({COMPUTER_USE_DESKTOP_PROFILE, COMPUTER_USE_FILE_PICKER_PROFILE})
APPROVED_MACOS_SNAPSHOT_PROFILES: dict[str, str] = {
    COMPUTER_USE_FILE_PICKER_SNAPSHOT_SHA256: COMPUTER_USE_FILE_PICKER_PROFILE,
    COMPUTER_USE_DESKTOP_SNAPSHOT_SHA256: COMPUTER_USE_DESKTOP_PROFILE,
    COMPUTER_USE_DESKTOP_V1_SNAPSHOT_SHA256: "mac-desktop-control-v1",
    COMPUTER_USE_SESSION_DISPLAY_SHA256: "session-display-v1",
    "3fe24ebf57c56f778e91cdba2ec77d4c3882e68477acb4919c6d3a25374eba97": "menu-v1",
    "45e30d82b6744d334029fae30b350a9e611fe5fe6f90b403126f6a4d819dc456": "legacy",
}
EXPECTED_NEEDED_PERMISSION_REASONS = frozenset({"accessibility", "screen_recording"})
PRESEEDED_SETTLED_STATUSES = frozenset({"needs_permission", "ready"})

# Exact mapping from `ui/src/components/settings/DesktopControlSettingRow.tsx`.
DESKTOP_CONTROL_AVAILABILITY_KEYS: dict[str, str] = {
    "owner_only": "settings.computerUse.desktopControl.ownerOnly",
    "desktop_runtime_unavailable": "settings.computerUse.desktopControl.availability.desktopRuntimeUnavailable",
    "desktop_profile_unavailable": "settings.computerUse.desktopControl.availability.desktopProfileUnavailable",
    "controller_unavailable": "settings.computerUse.desktopControl.availability.controllerUnavailable",
    "computer_use_off": "settings.computerUse.desktopControl.availability.computerUseOff",
    "computer_use_state_unverified": "settings.computerUse.desktopControl.availability.computerUseStateUnverified",
    "shell_not_running": "settings.computerUse.desktopControl.availability.desktopRuntimeUnavailable",
    "daemon_unreachable": "settings.computerUse.desktopControl.availability.desktopRuntimeUnavailable",
    "accessibility": "settings.computerUse.desktopControl.availability.accessibility",
    "screen_recording": "settings.computerUse.desktopControl.availability.screenRecording",
    "permission_required": "settings.computerUse.desktopControl.availability.permissionRequired",
}
DEFAULT_DESKTOP_CONTROL_UNAVAILABLE_KEY = "settings.computerUse.desktopControl.availability.unavailable"

BASE_REQUIRED_BADGE_MARKERS = (
    "data-version-chip",
    "data-version-trigger",
)
PR5885_REQUIRED_BADGE_MARKERS = (
    "data-update-panel",
    "/api/upgrade",
)
ALL_TRACKED_BADGE_MARKERS = (*BASE_REQUIRED_BADGE_MARKERS, *PR5885_REQUIRED_BADGE_MARKERS, "confirm_interrupt")
PR5885_MIN_VERSION = "3.2.15rc6"
# Matches PR #5885's exact `probeOwner.current.desktopManaged` property (`desktopManaged:null`
# or `.desktopManaged`), never existing i18n keys like `dashboard.desktopManagedUpdate*`.
PR5885_BADGE_FIX_RE = re.compile(r"\.desktopManaged\b|\bdesktopManaged\s*:")
AVIBE_VERSION_RE = re.compile(r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(?:(?:-rc\.|rc)(0|[1-9][0-9]*))?$")
NO_PROFILE_SKEW_NOTE = "no skew in this pair: the older-Desktop reason needs a Desktop with an older profile: use the unit tests"

HTML_ASSET_JS_RE = re.compile(r"""(?:src|href)=["'](/assets/[A-Za-z0-9._-]+\.js)["']""")
JS_CHUNK_REF_RE = re.compile(r"""["'`](?:\./|/?assets/)([A-Za-z0-9._-]+\.js)["'`]""")
SAFE_JS_ASSET_PATH_RE = re.compile(r"^/assets/[A-Za-z0-9._-]+\.js$")
PRIORITY_CHUNK_HINTS = (
    "index",
    "version",
    "update",
    "system",
    "api",
    "client",
    "context",
    "sidebar",
    "desktop",
    "app",
    "workbench",
    "main",
    "chunk",
    "vendor",
)


@dataclass(frozen=True)
class VerifiedReleaseBundle:
    tag: str
    desktop_version: str
    package_version: str
    wheel: Path
    app: Path
    binary: Path
    manifest: dict[str, Any]


def local_http_get(path: str, *, timeout: float = 10.0, max_bytes: int = 2 * 1024 * 1024) -> tuple[int, str, bytes]:
    """Perform a bounded plain-HTTP GET against loopback 127.0.0.1:5123."""
    conn = HTTPConnection("127.0.0.1", base.PORT, timeout=timeout)
    try:
        conn.request("GET", path, headers={"Host": f"127.0.0.1:{base.PORT}", "Connection": "close"})
        resp = conn.getresponse()
        body = resp.read(max_bytes + 1)
        if len(body) > max_bytes:
            raise base.AttachAssertionError("local_http_response_too_large")
        content_type = resp.getheader("Content-Type", "")
        return resp.status, content_type, body
    except (OSError, HTTPException):
        return 0, "", b""
    finally:
        conn.close()


def local_http_get_sample(
    path: str,
    *,
    timeout: float = 10.0,
    max_bytes: int = 8 * 1024 * 1024,
    chunk_size: int = 65536,
) -> tuple[int, str, bytes, bool]:
    """Stream up to `max_bytes` from loopback 127.0.0.1:5123 without failing on oversized assets."""
    conn = HTTPConnection("127.0.0.1", base.PORT, timeout=timeout)
    try:
        conn.request("GET", path, headers={"Host": f"127.0.0.1:{base.PORT}", "Connection": "close"})
        resp = conn.getresponse()
        content_type = resp.getheader("Content-Type", "")
        chunks: list[bytes] = []
        collected = 0
        truncated = False
        while collected < max_bytes:
            piece = resp.read(min(chunk_size, max_bytes - collected))
            if not piece:
                break
            chunks.append(piece)
            collected += len(piece)
        if collected >= max_bytes and resp.read(1):
            truncated = True
        return resp.status, content_type, b"".join(chunks), truncated
    except (OSError, HTTPException):
        return 0, "", b"", False
    finally:
        conn.close()


def local_http_json(path: str, *, timeout: float = 10.0) -> tuple[int, dict[str, Any]]:
    status, _ct, body = local_http_get(path, timeout=timeout, max_bytes=1024 * 1024)
    if status == 0 or not body:
        return status, {}
    try:
        parsed = json.loads(body.decode("utf-8", errors="replace"))
    except ValueError:
        return status, {}
    return status, parsed if isinstance(parsed, dict) else {}


def _lookup_dotted_key(catalog: dict[str, Any], dotted_key: str) -> str | None:
    current: Any = catalog
    for segment in dotted_key.split("."):
        if not isinstance(current, dict) or segment not in current:
            return None
        current = current[segment]
    return current if isinstance(current, str) else None


def resolve_desktop_control_i18n(
    reason: str | None,
    *,
    en_path: Path = I18N_EN_PATH,
    zh_path: Path = I18N_ZH_PATH,
) -> dict[str, str | None]:
    """Look up the exact en/zh UI strings DesktopControlSettingRow renders for `reason`."""
    if not isinstance(reason, str) or not reason:
        return {"reason": reason, "i18n_key": None, "en": None, "zh": None}
    key = DESKTOP_CONTROL_AVAILABILITY_KEYS.get(reason, DEFAULT_DESKTOP_CONTROL_UNAVAILABLE_KEY)
    en_text: str | None = None
    zh_text: str | None = None
    if en_path.is_file():
        en_text = _lookup_dotted_key(json.loads(en_path.read_text(encoding="utf-8")), key)
    if zh_path.is_file():
        zh_text = _lookup_dotted_key(json.loads(zh_path.read_text(encoding="utf-8")), key)
    return {"reason": reason, "i18n_key": key, "en": en_text, "zh": zh_text}


def summarize_full_desktop_switch(
    http_status: int,
    payload: dict[str, Any],
    *,
    en_path: Path = I18N_EN_PATH,
    zh_path: Path = I18N_ZH_PATH,
) -> dict[str, Any]:
    """Summarize `/api/settings/computer-use/full-desktop` with verbatim en/zh UI copy."""
    reason: str | None = None
    if http_status == 403 and (payload.get("error") == "instance_access_forbidden" or payload.get("code") == "not_owner"):
        reason = "owner_only"
    elif isinstance(payload.get("reason"), str):
        reason = payload["reason"]
    i18n = resolve_desktop_control_i18n(reason, en_path=en_path, zh_path=zh_path)
    return {
        "http_status": http_status,
        "supported": payload.get("supported") if isinstance(payload, dict) else None,
        "available": payload.get("available") if isinstance(payload, dict) else None,
        "enabled": payload.get("enabled") if isinstance(payload, dict) else None,
        "reason": i18n["reason"],
        "i18n_key": i18n["i18n_key"],
        "ui_text_en": i18n["en"],
        "ui_text_zh": i18n["zh"],
    }


def write_preseeded_computer_use_state(home: Path) -> Path:
    """Pre-seed a valid `computer-use.json` with `enabled: true`, `state: needs_runtime`."""
    app_support = home / APP_SUPPORT_REL
    app_support.mkdir(parents=True, exist_ok=True)
    state_path = home / COMPUTER_USE_STATE_REL
    record = {
        "schema_version": 1,
        "enabled": True,
        "state": "needs_runtime",
        "reason": "needs_runtime",
        "shell_pid": 1,
        "instance_id": "preseeded-migration-matrix",
        "generation": 1,
        "driver_version": "0.31.0",
        "tool_snapshot": {
            "path": str((app_support / "tool-snapshot.json").resolve()),
            "sha256": COMPUTER_USE_SESSION_DISPLAY_SHA256,
        },
    }
    state_path.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    os.chmod(state_path, 0o600)
    return state_path


def assert_cold_computer_use_handshake(
    *,
    page_status: int,
    page_content_type: str,
    page_body: bytes,
    cu_status: dict[str, Any],
    capabilities_status: int,
    capabilities_payload: dict[str, Any],
    require_desktop_control_profile: bool = True,
) -> dict[str, Any]:
    """Assert cold Computer Use lock-held state and supported `/api/desktop/capabilities` schema.

    Note: cold `status=off, reason=never_enabled` proves `computer-use.lock` is held with an
    absent state file; full capability negotiation is verified in Phase 2 via pre-seeded
    `computer-use.json` -> `needs_permission` + `shell_pid` + `tool_snapshot.sha256`.
    """
    schema = capabilities_payload.get("computer_use_schema") if isinstance(capabilities_payload, dict) else None
    controller_id = capabilities_payload.get("controller_id") if isinstance(capabilities_payload, dict) else None
    tool_profile = capabilities_payload.get("computer_use_tool_profile") if isinstance(capabilities_payload, dict) else None
    desktop_profile = (
        capabilities_payload.get("computer_use_desktop_profile") if isinstance(capabilities_payload, dict) else None
    )
    summary = {
        "page_status": page_status,
        "page_is_html": "text/html" in page_content_type.lower() and b"<html" in page_body.lower(),
        "cold_state_basis": "lock_held_absent_state_file",
        "supported": cu_status.get("supported") if isinstance(cu_status, dict) else None,
        "status": cu_status.get("status") if isinstance(cu_status, dict) else None,
        "reason": cu_status.get("reason") if isinstance(cu_status, dict) else None,
        "enabled": cu_status.get("enabled") if isinstance(cu_status, dict) else None,
        "host_platform": cu_status.get("host_platform") if isinstance(cu_status, dict) else None,
        "capabilities_status": capabilities_status,
        "capabilities_controller_id_present": isinstance(controller_id, str) and bool(controller_id.strip()),
        "capabilities_computer_use_schema": schema,
        "capabilities_tool_profile": tool_profile,
        "capabilities_desktop_profile": desktop_profile,
    }
    if page_status != 200 or not summary["page_is_html"]:
        raise base.AttachAssertionError("cu_settings_page_unreachable", summary)
    if capabilities_status != 200 or not isinstance(capabilities_payload, dict) or not capabilities_payload:
        raise base.AttachAssertionError("desktop_capabilities_unavailable", summary)
    if (
        isinstance(schema, bool)
        or not isinstance(schema, int)
        or schema < 1
        or not summary["capabilities_controller_id_present"]
    ):
        raise base.AttachAssertionError("desktop_capabilities_schema_unsupported", summary)
    if tool_profile != "session-display-v1":
        raise base.AttachAssertionError("desktop_capabilities_profile_missing", summary)
    if require_desktop_control_profile and desktop_profile != COMPUTER_USE_DESKTOP_PROFILE:
        raise base.AttachAssertionError("desktop_capabilities_desktop_profile_missing", summary)
    if not isinstance(cu_status, dict) or cu_status.get("supported") is not True:
        raise base.AttachAssertionError("cu_cold_handshake_not_supported", summary)
    if cu_status.get("status") != "off" or cu_status.get("reason") != "never_enabled":
        raise base.AttachAssertionError("cu_cold_status_unexpected", summary)
    if cu_status.get("host_platform") != "macos":
        raise base.AttachAssertionError("cu_host_platform_unexpected", summary)
    return summary


def assert_preseeded_computer_use_handshake(
    *,
    cu_status: dict[str, Any],
    state_record: dict[str, Any],
    expected_shell_pid: int,
    require_desktop_control_snapshot: bool,
) -> dict[str, Any]:
    """Assert pre-seeded `computer-use.json` reaches `needs_permission` or `ready` with verified PID & snapshot.

    Hosted macOS runners may have Accessibility and Screen Recording pre-granted, allowing
    the handshake to advance all the way to `ready` (`reason: null`) rather than stopping at
    `needs_permission`; both prove full Desktop<->Runtime capability negotiation, while
    `shell_not_running`, `state_unverified`, `needs_runtime`, and `unsupported` still fail closed.
    """
    tool_snapshot = state_record.get("tool_snapshot") if isinstance(state_record, dict) else None
    snapshot_sha256 = tool_snapshot.get("sha256") if isinstance(tool_snapshot, dict) else None
    negotiated_profile = (
        APPROVED_MACOS_SNAPSHOT_PROFILES.get(snapshot_sha256) if isinstance(snapshot_sha256, str) else None
    )
    observed_status = cu_status.get("status") if isinstance(cu_status, dict) else None
    summary = {
        "supported": cu_status.get("supported") if isinstance(cu_status, dict) else None,
        "status": observed_status,
        "reason": cu_status.get("reason") if isinstance(cu_status, dict) else None,
        "enabled": cu_status.get("enabled") if isinstance(cu_status, dict) else None,
        "host_platform": cu_status.get("host_platform") if isinstance(cu_status, dict) else None,
        "state_shell_pid_matches": isinstance(state_record, dict) and state_record.get("shell_pid") == expected_shell_pid,
        "tool_snapshot_sha256": snapshot_sha256 if isinstance(snapshot_sha256, str) else None,
        "negotiated_profile": negotiated_profile,
        "runner_grants_note": (
            "hosted_runner_pregranted_reached_ready"
            if observed_status == "ready"
            else "hosted_runner_awaiting_tcc_permission"
        ),
    }
    if not isinstance(cu_status, dict) or cu_status.get("supported") is not True:
        raise base.AttachAssertionError("cu_preseeded_not_supported", summary)
    if observed_status not in PRESEEDED_SETTLED_STATUSES:
        raise base.AttachAssertionError("cu_preseeded_status_unexpected", summary)
    if observed_status == "needs_permission" and cu_status.get("reason") not in EXPECTED_NEEDED_PERMISSION_REASONS:
        raise base.AttachAssertionError("cu_preseeded_unexpected_reason", summary)
    if observed_status == "ready" and cu_status.get("reason") is not None:
        raise base.AttachAssertionError("cu_preseeded_ready_unexpected_reason", summary)
    if cu_status.get("enabled") is not True:
        raise base.AttachAssertionError("cu_preseeded_not_enabled", summary)
    if cu_status.get("host_platform") != "macos":
        raise base.AttachAssertionError("cu_preseeded_host_platform_mismatch", summary)
    if not summary["state_shell_pid_matches"]:
        raise base.AttachAssertionError("cu_state_shell_pid_mismatch", summary)
    if require_desktop_control_snapshot:
        if negotiated_profile not in DESKTOP_CONTROL_PROFILES:
            raise base.AttachAssertionError("cu_snapshot_not_mac_desktop_control_v2", summary)
    elif negotiated_profile is None:
        raise base.AttachAssertionError("cu_snapshot_unapproved", summary)
    return summary


def _unpack_sample_fetch(result: tuple[Any, ...]) -> tuple[int, str, bytes, bool]:
    if len(result) == 4:
        return int(result[0]), str(result[1]), bytes(result[2]), bool(result[3])
    return int(result[0]), str(result[1]), bytes(result[2]), False


def version_at_least_pr5885(raw_version: str) -> bool:
    """Return True iff `raw_version` is >= 3.2.15rc6 using the repo's PEP 440 parser.

    Uses `packaging.version.Version` when available (matching `vibe/api.py` and
    `scripts/migration_release_guard.py`) with a strict PEP 440 tuple fallback for
    stdlib-only `python3` environments on hosted macOS runners.
    """
    value = raw_version.strip() if isinstance(raw_version, str) else ""
    if not value:
        raise base.AttachAssertionError("version_badge_unparseable_service_version", {"version": raw_version})
    try:
        from packaging.version import InvalidVersion, Version

        try:
            return Version(value) >= Version(PR5885_MIN_VERSION)
        except InvalidVersion as exc:
            raise base.AttachAssertionError("version_badge_unparseable_service_version", {"version": value}) from exc
    except ImportError:
        pass
    match = AVIBE_VERSION_RE.fullmatch(value)
    min_match = AVIBE_VERSION_RE.fullmatch(PR5885_MIN_VERSION)
    if match is None or min_match is None:
        raise base.AttachAssertionError("version_badge_unparseable_service_version", {"version": value})

    def _key(m: re.Match[str]) -> tuple[int, int, int, int, int]:
        major, minor, patch = int(m.group(1)), int(m.group(2)), int(m.group(3))
        rc = m.group(4)
        return (major, minor, patch, 1 if rc is None else 0, 0 if rc is None else int(rc))

    return _key(match) >= _key(min_match)


def inspect_served_ui_badge_bundle(
    *,
    version_payload: dict[str, Any],
    expected_version: str,
    fetcher=None,
    max_chunks: int = 500,
    max_total_bytes: int = 32 * 1024 * 1024,
) -> dict[str, Any]:
    """Assert standalone `/api/version` ownership and sample served JS chunks for badge markers."""
    fetch = fetcher or local_http_get_sample
    if (
        not isinstance(version_payload, dict)
        or version_payload.get("current") != expected_version
        or version_payload.get("managed_by") is not None
    ):
        raise base.AttachAssertionError(
            "version_badge_not_standalone_service",
            {
                "expected_version": expected_version,
                "current": version_payload.get("current") if isinstance(version_payload, dict) else None,
                "managed_by": version_payload.get("managed_by") if isinstance(version_payload, dict) else None,
            },
        )
    served_version = str(version_payload["current"])
    pr5885_required = version_at_least_pr5885(served_version)

    index_status, index_ct, index_body, _index_trunc = _unpack_sample_fetch(fetch("/"))
    if index_status != 200 or "text/html" not in index_ct.lower():
        raise base.AttachAssertionError("version_badge_index_unavailable", {"index_status": index_status})
    index_text = index_body.decode("utf-8", errors="replace")

    queue: list[str] = []
    seen: set[str] = set()
    for match in HTML_ASSET_JS_RE.findall(index_text):
        if SAFE_JS_ASSET_PATH_RE.fullmatch(match) and match not in seen:
            seen.add(match)
            queue.append(match)

    def _chunk_priority(path: str) -> tuple[int, str]:
        lower = path.lower()
        for rank, hint in enumerate(PRIORITY_CHUNK_HINTS):
            if hint in lower:
                return (rank, path)
        return (len(PRIORITY_CHUNK_HINTS), path)

    fetched_count = 0
    truncated_chunk_count = 0
    total_bytes = 0
    found_markers: set[str] = set()
    pr5885_present = False
    tracked_markers = set(ALL_TRACKED_BADGE_MARKERS)

    while queue and fetched_count < max_chunks and total_bytes < max_total_bytes:
        queue.sort(key=_chunk_priority)
        asset_path = queue.pop(0)
        status, _ct, body, was_truncated = _unpack_sample_fetch(fetch(asset_path))
        fetched_count += 1
        if was_truncated:
            truncated_chunk_count += 1
        if status != 200 or not body:
            continue
        total_bytes += len(body)
        text = body.decode("utf-8", errors="replace")
        for marker in tracked_markers:
            if marker in text:
                found_markers.add(marker)
        if PR5885_BADGE_FIX_RE.search(text) is not None:
            pr5885_present = True
        if found_markers == tracked_markers and pr5885_present:
            break
        for ref in JS_CHUNK_REF_RE.findall(text):
            candidate = f"/assets/{ref}"
            if SAFE_JS_ASSET_PATH_RE.fullmatch(candidate) and candidate not in seen:
                seen.add(candidate)
                queue.append(candidate)

    missing_base = sorted(set(BASE_REQUIRED_BADGE_MARKERS) - found_markers)
    missing_pr5885 = sorted(set(PR5885_REQUIRED_BADGE_MARKERS) - found_markers)
    if not pr5885_present:
        missing_pr5885.append("desktopManaged_property")
    if pr5885_required:
        pr5885_status = (
            "required_and_markers_seen_in_sampled_chunks" if not missing_pr5885 else "required_markers_missing"
        )
    else:
        pr5885_status = "markers_seen_in_sampled_chunks" if not missing_pr5885 else "marker absent: predates #5885"

    summary = {
        "service_version": served_version,
        "service_managed_by": version_payload.get("managed_by"),
        "chunks_inspected": fetched_count,
        "truncated_chunk_count": truncated_chunk_count,
        "markers_found": sorted(found_markers),
        "markers_missing": missing_base + (missing_pr5885 if pr5885_required else []),
        "pr5885_markers_required": pr5885_required,
        "pr5885_check_status": pr5885_status,
        "desktop_managed_property_marker_seen_in_sampled_chunks": pr5885_present,
        "ui_click_coverage": "verified_via_macos_ax_helper_in_phase3",
    }
    if missing_base:
        raise base.AttachAssertionError("version_badge_bundle_markers_missing", summary)
    if pr5885_required and missing_pr5885:
        raise base.AttachAssertionError("version_badge_pr5885_markers_missing", summary)
    return summary


UPDATE_POPOVER_AX_LABELS = (
    "up to date",
    "check for updates",
    "automatic updates",
    "pre-release",
    "prerelease",
    "update available",
    "latest version",
    "current version",
    "checking",
    "检查更新",
    "已是最新",
    "自动更新",
)
SKIP_VERSION_AX_LABELS = ("skip this version", "跳过此版本")


def evaluate_version_badge_popover_click(
    *,
    click_result: dict[str, Any],
    post_click_nodes: list[ax_helper.AXNode],
) -> dict[str, Any]:
    """Verify clicking `[data-version-chip]` opened the update popover with NO Skip-this-version action."""
    popover_matches = ax_helper.match_nodes(
        post_click_nodes,
        in_web_area=True,
        label_substrings=UPDATE_POPOVER_AX_LABELS,
    )
    skip_matches = ax_helper.match_nodes(
        post_click_nodes,
        roles=frozenset({"AXButton", "AXPopUpButton"}),
        in_web_area=True,
        label_substrings=SKIP_VERSION_AX_LABELS,
    )
    summary = {
        "clicked": bool(click_result.get("clicked")),
        "method": str(click_result.get("method") or "none"),
        "click_reason": click_result.get("reason"),
        "nodes_visited": click_result.get("nodes_visited"),
        "popover_opened": len(popover_matches) > 0,
        "popover_element_count": len(popover_matches),
        "skip_this_version_absent": len(skip_matches) == 0,
    }
    if not summary["clicked"] or not summary["popover_opened"]:
        raise base.AttachAssertionError("version_badge_click_did_not_open_popover", summary)
    if not summary["skip_this_version_absent"]:
        raise base.AttachAssertionError("version_badge_skip_button_present_on_standalone", summary)
    return summary


def _set_setup_completed_for_badge_click(avibe_home: Path) -> None:
    cfg_path = avibe_home / "config/config.json"
    data = json.loads(cfg_path.read_text(encoding="utf-8")) if cfg_path.is_file() else {}
    data["setup_completed"] = True
    cfg_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def sanitize_cli_output_tail(
    stdout: bytes | str,
    stderr: bytes | str,
    *,
    redact_paths: tuple[Path, ...] = (),
    max_chars: int = 240,
) -> str:
    """Return a path-redacted, printable-ASCII tail of CLI stdout/stderr for closed-field evidence."""
    parts: list[str] = []
    for raw in (stderr, stdout):
        text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
        if text.strip():
            parts.append(text.strip())
    combined = " | ".join(parts)
    for path in redact_paths:
        for candidate in {str(path), str(path.resolve())}:
            if candidate:
                combined = combined.replace(candidate, "<path>")
    cleaned = "".join(ch if 32 <= ord(ch) <= 126 else " " for ch in combined)
    cleaned = " ".join(cleaned.split())
    if len(cleaned) > max_chars:
        cleaned = cleaned[-max_chars:]
    return cleaned


def evaluate_case_b_cli_start(
    *,
    expected_runtime_id: str,
    expected_version: str,
    desktop_service_pid: int,
    desktop_ui_pid: int,
    desktop_service_origin: dict[str, str],
    desktop_ui_origin: dict[str, str],
    desktop_ready: dict[str, Any],
    desktop_version_payload: dict[str, Any],
    desktop_listeners: tuple[int, ...],
    cli_start_exit: int,
    cli_start_output_tail: str,
    after_service_pid: int,
    after_ui_pid: int,
    after_service_alive: bool,
    after_ui_alive: bool,
    after_ready: dict[str, Any],
    after_version_payload: dict[str, Any],
    after_listeners: tuple[int, ...],
    after_samples: list[case_d.ProcessSample] | None,
) -> dict[str, Any]:
    """Verify Case B: Desktop starts its private runtime on ~/.avibe, then `vibe start` leaves ONE service."""
    service_samples = [s for s in (after_samples or []) if s.role == "service"]
    ui_samples = [s for s in (after_samples or []) if s.role == "ui"]
    helper_samples = [s for s in (after_samples or []) if s.role not in {"service", "ui"}]
    observed_service_pids = sorted({s.pid for s in service_samples})
    observed_ui_pids = sorted({s.pid for s in ui_samples})

    summary = {
        "desktop_service_origin": desktop_service_origin,
        "desktop_ui_origin": desktop_ui_origin,
        "desktop_version": desktop_version_payload.get("current") if isinstance(desktop_version_payload, dict) else None,
        "desktop_managed_by": (
            desktop_version_payload.get("managed_by") if isinstance(desktop_version_payload, dict) else None
        ),
        "after_version": after_version_payload.get("current") if isinstance(after_version_payload, dict) else None,
        "after_managed_by": (
            after_version_payload.get("managed_by") if isinstance(after_version_payload, dict) else None
        ),
        "desktop_listener_count": len(desktop_listeners),
        "cli_start_exit": cli_start_exit,
        "cli_start_output_tail": cli_start_output_tail,
        "after_listener_count": len(after_listeners),
        "process_scan_observed": after_samples is not None,
        "service_count": len(observed_service_pids) if after_samples is not None else None,
        "ui_count": len(observed_ui_pids) if after_samples is not None else None,
        "after_service_origins": sorted({s.origin for s in service_samples}),
        "after_ui_origins": sorted({s.origin for s in ui_samples}),
        "after_helper_count": len(helper_samples),
        "after_helper_roles": sorted({f"{s.origin}:{s.role}" for s in helper_samples}),
        "cli_start_behavior": "unknown",
    }
    if (
        desktop_service_origin.get("origin") != "desktop_private_tree"
        or desktop_ui_origin.get("origin") != "desktop_private_tree"
    ):
        raise base.AttachAssertionError("case_b_not_desktop_private_tree", summary)
    if (
        not isinstance(desktop_ready, dict)
        or desktop_ready.get("product") != "avibe"
        or desktop_ready.get("ready") is not True
        or desktop_ready.get("desktop_runtime_id") != expected_runtime_id
    ):
        raise base.AttachAssertionError("case_b_desktop_ready_mismatch", summary)
    if (
        not isinstance(desktop_version_payload, dict)
        or desktop_version_payload.get("managed_by") != "desktop"
        or desktop_version_payload.get("current") != expected_version
    ):
        raise base.AttachAssertionError("case_b_desktop_version_mismatch", summary)
    if desktop_listeners != (desktop_ui_pid,):
        raise base.AttachAssertionError("case_b_port_5123_listener_mismatch", summary)
    if after_samples is None:
        raise base.AttachAssertionError("case_b_process_scan_unavailable", summary)
    if not after_service_alive or not after_ui_alive:
        raise base.AttachAssertionError("case_b_service_died_after_cli_start", summary)
    if after_service_pid != desktop_service_pid or after_ui_pid != desktop_ui_pid:
        summary["cli_start_behavior"] = "replaced_service"
        raise base.AttachAssertionError("case_b_service_replaced_by_cli_start", summary)
    if len(observed_service_pids) > 1:
        summary["cli_start_behavior"] = "started_second_service"
        raise base.AttachAssertionError("case_b_duplicate_service_started", summary)
    if observed_service_pids != [desktop_service_pid] or any(
        s.origin != "desktop_private_tree" for s in service_samples
    ):
        raise base.AttachAssertionError("case_b_service_pid_set_mismatch", summary)
    if len(observed_ui_pids) > 1:
        summary["cli_start_behavior"] = "started_second_ui"
        raise base.AttachAssertionError("case_b_duplicate_ui_started", summary)
    if observed_ui_pids != [desktop_ui_pid] or any(s.origin != "desktop_private_tree" for s in ui_samples):
        raise base.AttachAssertionError("case_b_ui_pid_set_mismatch", summary)
    if after_listeners != desktop_listeners:
        summary["cli_start_behavior"] = "listeners_changed"
        raise base.AttachAssertionError("case_b_listeners_changed_after_cli_start", summary)
    if (
        not isinstance(after_ready, dict)
        or after_ready.get("ready") is not True
        or after_ready.get("desktop_runtime_id") != expected_runtime_id
    ):
        raise base.AttachAssertionError("case_b_ready_lost_after_cli_start", summary)
    if (
        not isinstance(after_version_payload, dict)
        or after_version_payload.get("managed_by") != "desktop"
        or after_version_payload.get("current") != expected_version
    ):
        raise base.AttachAssertionError("case_b_version_changed_after_cli_start", summary)

    # Accept ONLY exit 0 (successful reuse) or exit 3 (documented runtime-claim refusal,
    # vibe/cli.py:13119-13124). Any other nonzero exit or signal fails closed.
    if cli_start_exit == 0:
        summary["cli_start_behavior"] = "adopted_existing_single_service"
    elif cli_start_exit == 3:
        summary["cli_start_behavior"] = "runtime_claim_refused_leaving_single_service"
    else:
        summary["cli_start_behavior"] = "unknown_cli_failure"
        raise base.AttachAssertionError(f"case_b_cli_start_unexpected_exit_{cli_start_exit}", summary)
    return summary


def assert_case_e_after_desktop_removal(
    *,
    before: base.AttachSnapshot,
    after: base.AttachSnapshot,
    control_after: base.AttachSnapshot | None = None,
    expected_version: str,
    app_exists: bool,
    app_support_exists: bool,
    service_alive: bool,
    ui_alive: bool,
    ready_payload: dict[str, Any],
    health_payload: dict[str, Any],
    version_payload: dict[str, Any],
    attached_cu_status: dict[str, Any],
    cu_status: dict[str, Any],
    vibe_version_exit: int,
    vibe_version_output: str,
    vibe_launcher_intact: bool,
) -> dict[str, Any]:
    """Assert deleting Avibe.app and ~/Library/Application Support/bot.avibe.desktop leaves CLI whole and live."""
    classified = base.classify_avibe_diff(
        before.avibe_tree,
        after.avibe_tree,
        control_tree=control_after.avibe_tree if control_after is not None else None,
    )
    unexplained_added, unexplained_removed, unexplained_modified = classified.pop("_raw_unexplained")
    sqlite_baseline = control_after.sqlite_core_digests if control_after is not None else before.sqlite_core_digests
    sqlite_invalid = (sqlite_baseline is None) != (after.sqlite_core_digests is None)
    changed_sqlite_tables: list[str] = []
    if sqlite_baseline is not None and after.sqlite_core_digests is not None:
        all_tables = sorted(set(sqlite_baseline) | set(after.sqlite_core_digests))
        changed_sqlite_tables = [t for t in all_tables if sqlite_baseline.get(t) != after.sqlite_core_digests.get(t)]
    update_baseline = (
        control_after.update_state_protected if control_after is not None else before.update_state_protected
    )
    update_state_unchanged = update_baseline == after.update_state_protected
    cu_baseline_supported = isinstance(attached_cu_status, dict) and attached_cu_status.get("supported") is True
    cu_degraded = (
        cu_baseline_supported
        and isinstance(cu_status, dict)
        and cu_status.get("supported") is False
        and cu_status.get("status") == "unavailable"
    )
    added_agents, removed_agents, modified_agents = base.diff_tree(before.launch_agents, after.launch_agents)
    added_real_agents, removed_real_agents, modified_real_agents, runner_ambient = base.diff_real_launch_agents(
        before.real_launch_agents, after.real_launch_agents
    )
    summary = {
        "app_deleted": not app_exists,
        "app_support_deleted": not app_support_exists,
        "service_pid_unchanged": after.service_pid == before.service_pid,
        "ui_pid_unchanged": after.ui_pid == before.ui_pid,
        "service_alive": service_alive,
        "ui_alive": ui_alive,
        "ready_unmanaged": base.is_unmanaged_ready(ready_payload),
        "health_ok": isinstance(health_payload, dict) and health_payload.get("status") == "ok",
        "running_version": version_payload.get("current") if isinstance(version_payload, dict) else None,
        "vibe_version_ok": vibe_version_exit == 0 and expected_version in vibe_version_output,
        "vibe_launcher_intact": vibe_launcher_intact,
        "sqlite_core_tables_changed": changed_sqlite_tables,
        "update_state_protected_unchanged": update_state_unchanged,
        "cu_baseline_supported": cu_baseline_supported,
        "attached_cu_status": {
            "supported": attached_cu_status.get("supported") if isinstance(attached_cu_status, dict) else None,
            "status": attached_cu_status.get("status") if isinstance(attached_cu_status, dict) else None,
            "reason": attached_cu_status.get("reason") if isinstance(attached_cu_status, dict) else None,
        },
        "post_removal_cu_status": {
            "supported": cu_status.get("supported") if isinstance(cu_status, dict) else None,
            "status": cu_status.get("status") if isinstance(cu_status, dict) else None,
            "reason": cu_status.get("reason") if isinstance(cu_status, dict) else None,
        },
        "cu_degraded_cleanly": cu_degraded,
        "added_launch_agents": base._safe_rel_names(added_agents | added_real_agents),
        "removed_launch_agents": base._safe_rel_names(removed_agents | removed_real_agents),
        "modified_launch_agents": base._safe_rel_names(modified_agents | modified_real_agents),
        "runner_ambient": runner_ambient,
        "added_avibe_files": classified["unexplained_added"],
        "removed_avibe_files": classified["unexplained_removed"],
        "modified_avibe_entries": classified["unexplained_modified"],
        "diff_classification": classified,
    }
    if app_exists or app_support_exists:
        raise base.AttachAssertionError("case_e_desktop_files_not_removed", summary)
    if after.service_pid != before.service_pid or after.ui_pid != before.ui_pid:
        raise base.AttachAssertionError("case_e_pids_changed_after_removal", summary)
    if not service_alive or not ui_alive:
        raise base.AttachAssertionError("case_e_service_died_after_removal", summary)
    if not base.is_unmanaged_ready(ready_payload):
        raise base.AttachAssertionError("case_e_ready_lost_after_removal", summary)
    if not summary["health_ok"]:
        raise base.AttachAssertionError("case_e_health_lost_after_removal", summary)
    if (
        not isinstance(version_payload, dict)
        or version_payload.get("current") != expected_version
        or version_payload.get("managed_by") is not None
    ):
        raise base.AttachAssertionError("case_e_version_mismatch_after_removal", summary)
    if not summary["vibe_version_ok"] or not vibe_launcher_intact:
        raise base.AttachAssertionError("case_e_cli_broken_after_removal", summary)
    if after.config_sha256 != before.config_sha256 or unexplained_added or unexplained_removed or unexplained_modified:
        raise base.AttachAssertionError("case_e_avibe_home_altered", summary)
    if (
        added_agents
        or removed_agents
        or modified_agents
        or added_real_agents
        or removed_real_agents
        or modified_real_agents
        or after.launchctl_labels != before.launchctl_labels
    ):
        raise base.AttachAssertionError("case_e_launch_agents_changed", summary)
    if sqlite_invalid or changed_sqlite_tables:
        raise base.AttachAssertionError("case_e_sqlite_core_state_changed", summary)
    if not update_state_unchanged:
        raise base.AttachAssertionError("case_e_update_state_protected_changed", summary)
    if not cu_baseline_supported:
        raise base.AttachAssertionError("case_e_cu_baseline_not_supported", summary)
    if not cu_degraded:
        raise base.AttachAssertionError("case_e_computer_use_did_not_degrade", summary)
    return summary


def _launch_desktop(
    binary: Path,
    desktop_env: dict[str, str],
    case_root: Path,
) -> tuple[subprocess.Popen[bytes], int, dict[int, str]]:
    app_proc = subprocess.Popen(
        [str(binary)],
        env=desktop_env,
        cwd=case_root,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    app_pgid = app_proc.pid
    known_members = base.pgid_member_entries(app_pgid)
    return app_proc, app_pgid, known_members


def _wait_desktop_attach(
    app_proc: subprocess.Popen[bytes],
    bootstrap_log: Path,
    *,
    skip_lines: int = 0,
    timeout: float = 180.0,
) -> str:
    def attached() -> bool:
        if app_proc.poll() is not None:
            raise base.AttachAssertionError("app_exited_before_attach")
        if not bootstrap_log.is_file() or bootstrap_log.is_symlink():
            return False
        lines = bootstrap_log.read_text(encoding="utf-8", errors="replace").splitlines()
        segment = "\n".join(lines[skip_lines:])
        complete, _ = base.bootstrap_attach_complete(segment)
        return complete

    intel_smoke.wait_for(attached, timeout)
    time.sleep(2)
    lines = bootstrap_log.read_text(encoding="utf-8", errors="replace").splitlines()
    return "\n".join(lines[skip_lines:])


def _stop_cli_service(
    vibe_bin: Path,
    case_root: Path,
    service_env: dict[str, str],
    pids: tuple[int, ...] = (),
) -> None:
    res = subprocess.run(
        [str(vibe_bin), "stop"],
        cwd=case_root,
        env=service_env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=60,
        check=False,
    )
    if res.returncode != 0:
        raise base.AttachAssertionError(f"script_stop_exit_{res.returncode}")
    intel_smoke.wait_for(
        lambda: not intel_smoke.occupied() and all(not base.pid_alive(p) for p in pids),
        30,
    )


def _run_attach_and_cu_case(
    *,
    case_id: str,
    cli_bundle: VerifiedReleaseBundle,
    desktop_bundle: VerifiedReleaseBundle,
    case_root: Path,
    uv_cache: Path,
    uv_python: Path,
    real_launch_agents: Path,
    pre_install_real_launch_agents: dict[str, base.FileEntry],
    pre_install_launchctl_labels: tuple[str, ...],
    require_desktop_control_snapshot: bool,
    check_version_badge: bool,
) -> dict[str, Any]:
    intel_smoke.require(not intel_smoke.occupied())
    home, avibe_home, bin_dir, launch_agents, service_env, desktop_env = base._isolated_envs(
        case_root, uv_cache=uv_cache, uv_python=uv_python
    )
    case_d._seed_disable_auto_update(home)
    vibe_bin = case_d._install_cli_wheel(cli_bundle.wheel, case_root, avibe_home, bin_dir, service_env)
    app_proc: subprocess.Popen[bytes] | None = None
    app_pgid: int | None = None
    app_known_members: dict[int, str] = {}
    service_started = False
    service_stopped = False
    try:
        service_started = True
        case_d._start_cli_service(vibe_bin, case_root, service_env)
        before = base._settled_before_snapshot(
            avibe_home,
            launch_agents,
            pre_install_real_launch_agents,
            pre_install_launchctl_labels,
        )
        control_probes = base.run_control_probes()
        control_after = base.take_snapshot(
            avibe_home,
            launch_agents,
            real_launch_agents_dir=real_launch_agents,
            launchctl_labels=base.current_launchctl_labels(),
        )
        intel_smoke.require(
            control_after.service_pid == before.service_pid
            and control_after.ui_pid == before.ui_pid
            and control_after.config_sha256 == before.config_sha256
        )

        # Phase 1: Cold first-open attach + cold Computer Use handshake (+ version badge on Case A).
        bootstrap_log = home / base.BOOTSTRAP_LOG_REL
        app_proc, app_pgid, app_known_members = _launch_desktop(desktop_bundle.binary, desktop_env, case_root)
        bootstrap_text = _wait_desktop_attach(app_proc, bootstrap_log, skip_lines=0)
        app_known_members.update(base.pgid_member_entries(app_pgid))

        after = base.take_snapshot(
            avibe_home,
            launch_agents,
            real_launch_agents_dir=real_launch_agents,
            launchctl_labels=base.current_launchctl_labels(),
        )
        attach_summary = base.assert_attach_invariants(
            before,
            after,
            intel_smoke.local_json("/ready"),
            intel_smoke.local_json("/health"),
            bootstrap_text,
            control_after=control_after,
            service_alive=base.pid_alive(before.service_pid),
            ui_alive=base.pid_alive(before.ui_pid),
        )
        version_payload = intel_smoke.local_json("/api/version")
        intel_smoke.require(
            version_payload.get("current") == cli_bundle.package_version
            and version_payload.get("managed_by") is None
        )

        try:
            intel_smoke.wait_for(
                lambda: (
                    (app_proc.poll() is not None)
                    or intel_smoke.local_json("/api/desktop/computer-use/status").get("supported") is True
                ),
                20,
            )
        except TimeoutError:
            pass
        if app_proc.poll() is not None:
            raise base.AttachAssertionError("app_exited_during_cold_cu_handshake")
        page_status, page_ct, page_body = local_http_get("/settings/computer-use")
        cap_status, cap_payload = local_http_json("/api/desktop/capabilities")
        cold_cu = assert_cold_computer_use_handshake(
            page_status=page_status,
            page_content_type=page_ct,
            page_body=page_body,
            cu_status=intel_smoke.local_json("/api/desktop/computer-use/status"),
            capabilities_status=cap_status,
            capabilities_payload=cap_payload,
            require_desktop_control_profile=require_desktop_control_snapshot,
        )
        cold_fd_status, cold_fd_payload = local_http_json("/api/settings/computer-use/full-desktop")
        cold_full_desktop = summarize_full_desktop_switch(cold_fd_status, cold_fd_payload)

        badge_summary: dict[str, Any] | None = None
        if check_version_badge:
            badge_summary = inspect_served_ui_badge_bundle(
                version_payload=version_payload,
                expected_version=cli_bundle.package_version,
            )

        base.quit_app_gracefully(app_proc, app_pgid, app_known_members)
        app_proc = None
        app_pgid = None
        app_known_members = {}
        time.sleep(2)
        base.assert_post_quit_alive(
            before,
            base.read_pid_file(avibe_home / "runtime/vibe.pid"),
            base.read_pid_file(avibe_home / "runtime/vibe-ui.pid"),
            service_alive=base.pid_alive(before.service_pid),
            ui_alive=base.pid_alive(before.ui_pid),
            ready_payload=intel_smoke.local_json("/ready"),
            health_payload=intel_smoke.local_json("/health"),
        )

        # Phase 2: Pre-seed computer-use.json (enabled=true, state=needs_runtime) BEFORE reopening Desktop.
        state_path = write_preseeded_computer_use_state(home)
        lines_before_phase2 = (
            len(bootstrap_log.read_text(encoding="utf-8", errors="replace").splitlines())
            if bootstrap_log.is_file()
            else 0
        )
        app_proc, app_pgid, app_known_members = _launch_desktop(desktop_bundle.binary, desktop_env, case_root)
        _wait_desktop_attach(app_proc, bootstrap_log, skip_lines=lines_before_phase2)
        app_known_members.update(base.pgid_member_entries(app_pgid))

        try:
            intel_smoke.wait_for(
                lambda: (
                    (app_proc.poll() is not None)
                    or intel_smoke.local_json("/api/desktop/computer-use/status").get("status")
                    in PRESEEDED_SETTLED_STATUSES
                ),
                30,
            )
        except TimeoutError:
            pass
        if app_proc.poll() is not None:
            raise base.AttachAssertionError("app_exited_during_preseeded_cu_handshake")
        preseeded_cu_status = intel_smoke.local_json("/api/desktop/computer-use/status")
        persisted_state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.is_file() else {}
        preseeded_cu = assert_preseeded_computer_use_handshake(
            cu_status=preseeded_cu_status,
            state_record=persisted_state,
            expected_shell_pid=app_proc.pid,
            require_desktop_control_snapshot=require_desktop_control_snapshot,
        )
        preseeded_fd_status, preseeded_fd_payload = local_http_json("/api/settings/computer-use/full-desktop")
        preseeded_full_desktop = summarize_full_desktop_switch(preseeded_fd_status, preseeded_fd_payload)
        if base.sha256_file(avibe_home / "config/config.json") != before.config_sha256:
            raise base.AttachAssertionError("phase2_config_sha256_changed")

        base.quit_app_gracefully(app_proc, app_pgid, app_known_members)
        app_proc = None
        app_pgid = None
        app_known_members = {}
        time.sleep(2)
        base.assert_post_quit_alive(
            before,
            base.read_pid_file(avibe_home / "runtime/vibe.pid"),
            base.read_pid_file(avibe_home / "runtime/vibe-ui.pid"),
            service_alive=base.pid_alive(before.service_pid),
            ui_alive=base.pid_alive(before.ui_pid),
            ready_payload=intel_smoke.local_json("/ready"),
            health_payload=intel_smoke.local_json("/health"),
        )

        # Phase 3 (Case A only, strictly after Phase 1+2 zero-mutation invariants passed):
        # set setup_completed=true in isolated config and restart the script service so
        # the running service reloads it and renders the Workbench sidebar with
        # [data-version-chip], click it via AXPress -> CGEvent fallback, and assert the
        # update popover opens with 'Skip this version' absent.
        badge_click_summary: dict[str, Any] | None = None
        if check_version_badge and badge_summary is not None:
            _set_setup_completed_for_badge_click(avibe_home)
            restart_res = subprocess.run(
                [str(vibe_bin), "restart"],
                cwd=case_root,
                env=service_env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=60,
                check=False,
            )
            if restart_res.returncode != 0:
                raise base.AttachAssertionError(f"phase3_restart_exit_{restart_res.returncode}")
            intel_smoke.wait_for(
                lambda: base.is_unmanaged_ready(intel_smoke.local_json("/ready"))
                and intel_smoke.local_json("/health").get("status") == "ok"
                and intel_smoke.local_json("/api/config").get("setup_completed") is True,
                60,
            )
            phase3_before = base.take_snapshot(
                avibe_home,
                launch_agents,
                real_launch_agents_dir=real_launch_agents,
                launchctl_labels=base.current_launchctl_labels(),
            )
            lines_before_phase3 = (
                len(bootstrap_log.read_text(encoding="utf-8", errors="replace").splitlines())
                if bootstrap_log.is_file()
                else 0
            )
            app_proc, app_pgid, app_known_members = _launch_desktop(desktop_bundle.binary, desktop_env, case_root)
            _wait_desktop_attach(app_proc, bootstrap_log, skip_lines=lines_before_phase3)
            app_known_members.update(base.pgid_member_entries(app_pgid))
            time.sleep(4)
            click_res: dict[str, Any] = {"found": False, "clicked": False, "method": "none", "reason": "timeout"}
            badge_deadline = time.monotonic() + 25.0
            while time.monotonic() < badge_deadline:
                if app_proc.poll() is not None:
                    raise base.AttachAssertionError("app_exited_during_phase3_badge_click")
                click_res = ax_helper.click_matching_element(
                    app_proc.pid,
                    roles=frozenset({"AXButton", "AXPopUpButton"}),
                    in_web_area=True,
                    label_substrings=(cli_bundle.package_version, desktop_bundle.desktop_version, "v3."),
                    require_frame=True,
                    verify_after=lambda nodes: bool(
                        ax_helper.match_nodes(nodes, in_web_area=True, label_substrings=UPDATE_POPOVER_AX_LABELS)
                    ),
                    settle_seconds=1.5,
                )
                if click_res.get("clicked"):
                    break
                time.sleep(1.5)
            post_nodes = ax_helper.walk_app_ax_tree(app_proc.pid)
            badge_click_summary = evaluate_version_badge_popover_click(
                click_result=click_res,
                post_click_nodes=post_nodes,
            )
            badge_summary["popover_click"] = badge_click_summary
            ax_helper.send_escape()
            base.quit_app_gracefully(app_proc, app_pgid, app_known_members)
            app_proc = None
            app_pgid = None
            app_known_members = {}
            time.sleep(2)
            base.assert_post_quit_alive(
                phase3_before,
                base.read_pid_file(avibe_home / "runtime/vibe.pid"),
                base.read_pid_file(avibe_home / "runtime/vibe-ui.pid"),
                service_alive=base.pid_alive(phase3_before.service_pid),
                ui_alive=base.pid_alive(phase3_before.ui_pid),
                ready_payload=intel_smoke.local_json("/ready"),
                health_payload=intel_smoke.local_json("/health"),
            )
            stop_pids = (phase3_before.service_pid, phase3_before.ui_pid)
        else:
            stop_pids = (before.service_pid, before.ui_pid)

        _stop_cli_service(vibe_bin, case_root, service_env, stop_pids)
        service_stopped = True

        bootstrap_lines = case_d.format_bootstrap_lines(bootstrap_text)
        fd_summary = preseeded_full_desktop
        skew_profile_note: str | None = None
        if (
            case_id in {"C1", "C2"}
            and cold_cu.get("capabilities_desktop_profile") == COMPUTER_USE_DESKTOP_PROFILE
            and preseeded_cu.get("negotiated_profile") in DESKTOP_CONTROL_PROFILES
            and fd_summary.get("reason") != "desktop_profile_unavailable"
        ):
            skew_profile_note = NO_PROFILE_SKEW_NOTE
        fd_note = (
            f"full-desktop switch: available={fd_summary['available']}, reason={fd_summary['reason']} "
            f"(en={fd_summary['ui_text_en']!r}, zh={fd_summary['ui_text_zh']!r})"
        )
        if skew_profile_note:
            fd_note += f" [{skew_profile_note}]"
        badge_note = ""
        if badge_summary is not None:
            click_part = (
                f", popover_clicked={badge_click_summary['method']} (skip_absent=True)"
                if badge_click_summary is not None
                else ""
            )
            badge_note = (
                f"; version badge standalone (managed_by=null, pr5885={badge_summary['pr5885_check_status']}{click_part})"
            )
        cu_phase2_state = (
            "ready (hosted runner pre-granted)"
            if preseeded_cu["status"] == "ready"
            else f"{preseeded_cu['status']}/{preseeded_cu['reason']}"
        )
        verdict = (
            f"Desktop ({desktop_bundle.tag}) fast-attached to CLI ({cli_bundle.tag}) with PIDs/home/LaunchAgents intact; "
            f"cold CU lock-held=off/never_enabled (schema={cold_cu['capabilities_computer_use_schema']}); "
            f"pre-seeded CU handshake={cu_phase2_state} "
            f"(profile={preseeded_cu['negotiated_profile']}, shell_pid matched); {fd_note}{badge_note}."
        )
        return {
            "id": case_id,
            "status": "pass",
            "desktop_tag": desktop_bundle.tag,
            "cli_tag": cli_bundle.tag,
            "what_a_user_gets": verdict,
            "details": {
                "control_probes": control_probes,
                "attach": attach_summary,
                "bootstrap_lines": bootstrap_lines[:30],
                "computer_use_cold": cold_cu,
                "computer_use_preseeded": preseeded_cu,
                "full_desktop_switch_cold": cold_full_desktop,
                "full_desktop_switch_preseeded": preseeded_full_desktop,
                "skew_profile_note": skew_profile_note,
                "version_badge": badge_summary,
            },
        }
    finally:
        cleanup_error: BaseException | None = None
        try:
            base.cleanup_app_process_group(app_proc, app_pgid, app_known_members)
        except BaseException as exc:
            cleanup_error = exc
        if service_started and not service_stopped and vibe_bin.is_file():
            subprocess.run(
                [str(vibe_bin), "stop"],
                cwd=case_root,
                env=service_env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=30,
                check=False,
            )
        if cleanup_error is not None:
            raise cleanup_error


def _run_case_b(
    *,
    main_bundle: VerifiedReleaseBundle,
    case_root: Path,
    uv_cache: Path,
    uv_python: Path,
) -> dict[str, Any]:
    intel_smoke.require(not intel_smoke.occupied())
    home, avibe_home, bin_dir, _launch_agents, service_env, desktop_env = base._isolated_envs(
        case_root, uv_cache=uv_cache, uv_python=uv_python
    )
    case_d._seed_disable_auto_update(home)
    vibe_bin = case_d._install_cli_wheel(main_bundle.wheel, case_root, avibe_home, bin_dir, service_env)

    runtime_id = str(main_bundle.manifest["archive_sha256"])
    app_proc: subprocess.Popen[bytes] | None = None
    app_pgid: int | None = None
    app_known_members: dict[int, str] = {}
    cli_seed_started = False
    cli_seed_stopped = False
    desktop_runtime_started = False
    desktop_runtime_stopped = False
    try:
        # Seed realistic CLI-user ~/.avibe state, then stop CLI so Desktop opens over a stopped CLI home.
        cli_seed_started = True
        case_d._start_cli_service(vibe_bin, case_root, service_env)
        _stop_cli_service(vibe_bin, case_root, service_env)
        cli_seed_stopped = True
        intel_smoke.require(not intel_smoke.occupied())

        app_proc, app_pgid, app_known_members = _launch_desktop(main_bundle.binary, desktop_env, case_root)
        desktop_runtime_started = True

        def desktop_ready_probe() -> bool:
            assert app_proc is not None
            if app_proc.poll() is not None:
                raise base.AttachAssertionError("case_b_app_exited_before_ready")
            ready = intel_smoke.local_json("/ready")
            return (
                ready.get("product") == "avibe"
                and ready.get("ready") is True
                and ready.get("desktop_runtime_id") == runtime_id
                and intel_smoke.local_json("/health").get("status") == "ok"
            )

        intel_smoke.wait_for(desktop_ready_probe, 180)
        app_known_members.update(base.pgid_member_entries(app_pgid))
        desktop_service_pid = base.read_pid_file(avibe_home / "runtime/vibe.pid")
        desktop_ui_pid = base.read_pid_file(avibe_home / "runtime/vibe-ui.pid")
        desktop_service_origin = case_d.inspect_pid_origin(desktop_service_pid, home, avibe_home)
        desktop_ui_origin = case_d.inspect_pid_origin(desktop_ui_pid, home, avibe_home)
        desktop_ready = intel_smoke.local_json("/ready")
        desktop_ver = intel_smoke.local_json("/api/version")
        desktop_listeners = case_d.port_listener_pids(base.PORT)

        cli_start = subprocess.run(
            [str(vibe_bin), "start", "--no-open-browser"],
            cwd=case_root,
            env=service_env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=120,
            check=False,
        )
        cli_output_tail = sanitize_cli_output_tail(
            cli_start.stdout,
            cli_start.stderr,
            redact_paths=(home, case_root),
        )
        time.sleep(2)
        after_service_pid = base.read_pid_file(avibe_home / "runtime/vibe.pid")
        after_ui_pid = base.read_pid_file(avibe_home / "runtime/vibe-ui.pid")
        try:
            after_samples: list[case_d.ProcessSample] | None = case_d.scan_home_processes(
                home, avibe_home, uv_python=uv_python, strict=True
            )
        except base.AttachAssertionError:
            after_samples = None
        after_listeners = case_d.port_listener_pids(base.PORT)
        after_version_payload = intel_smoke.local_json("/api/version")
        details = evaluate_case_b_cli_start(
            expected_runtime_id=runtime_id,
            expected_version=main_bundle.package_version,
            desktop_service_pid=desktop_service_pid,
            desktop_ui_pid=desktop_ui_pid,
            desktop_service_origin=desktop_service_origin,
            desktop_ui_origin=desktop_ui_origin,
            desktop_ready=desktop_ready,
            desktop_version_payload=desktop_ver,
            desktop_listeners=desktop_listeners,
            cli_start_exit=cli_start.returncode,
            cli_start_output_tail=cli_output_tail,
            after_service_pid=after_service_pid,
            after_ui_pid=after_ui_pid,
            after_service_alive=base.pid_alive(after_service_pid),
            after_ui_alive=base.pid_alive(after_ui_pid),
            after_ready=intel_smoke.local_json("/ready"),
            after_version_payload=after_version_payload,
            after_listeners=after_listeners,
            after_samples=after_samples,
        )
        base.cleanup_app_process_group(app_proc, app_pgid, app_known_members)
        app_proc = None
        app_pgid = None
        app_known_members = {}
        intel_smoke.stop_bundled_runtime(home, main_bundle.manifest, desktop_env)
        intel_smoke.wait_for(lambda: not intel_smoke.occupied(), 30)
        desktop_runtime_stopped = True
        verdict = (
            f"With CLI stopped, Desktop started its private runtime ({main_bundle.package_version}) on ~/.avibe "
            f"port {base.PORT}; running `vibe start` exited {cli_start.returncode} ({details['cli_start_behavior']}) "
            "leaving ONE service (0 duplicate CLI processes)."
        )
        return {
            "id": "B",
            "status": "pass",
            "desktop_tag": main_bundle.tag,
            "cli_tag": main_bundle.tag,
            "what_a_user_gets": verdict,
            "details": details,
        }
    finally:
        cleanup_error: BaseException | None = None
        try:
            base.cleanup_app_process_group(app_proc, app_pgid, app_known_members)
        except BaseException as exc:
            cleanup_error = exc
        if desktop_runtime_started and not desktop_runtime_stopped:
            try:
                intel_smoke.stop_bundled_runtime(home, main_bundle.manifest, desktop_env)
            except Exception:
                if vibe_bin.is_file():
                    subprocess.run(
                        [str(vibe_bin), "stop"],
                        cwd=case_root,
                        env=service_env,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=30,
                        check=False,
                    )
        if cli_seed_started and not cli_seed_stopped and vibe_bin.is_file():
            subprocess.run(
                [str(vibe_bin), "stop"],
                cwd=case_root,
                env=service_env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=30,
                check=False,
            )
        if cleanup_error is not None:
            raise cleanup_error


def _run_case_e(
    *,
    main_bundle: VerifiedReleaseBundle,
    case_root: Path,
    uv_cache: Path,
    uv_python: Path,
    real_launch_agents: Path,
    pre_install_real_launch_agents: dict[str, base.FileEntry],
    pre_install_launchctl_labels: tuple[str, ...],
) -> dict[str, Any]:
    intel_smoke.require(not intel_smoke.occupied())
    home, avibe_home, bin_dir, launch_agents, service_env, desktop_env = base._isolated_envs(
        case_root, uv_cache=uv_cache, uv_python=uv_python
    )
    case_d._seed_disable_auto_update(home)
    vibe_bin = case_d._install_cli_wheel(main_bundle.wheel, case_root, avibe_home, bin_dir, service_env)
    case_app = case_root / "Avibe.app"
    intel_smoke.command("/usr/bin/ditto", main_bundle.app, case_app, timeout=90)
    info = plistlib.loads((case_app / "Contents/Info.plist").read_bytes())
    case_binary = case_app / "Contents/MacOS" / info["CFBundleExecutable"]

    app_proc: subprocess.Popen[bytes] | None = None
    app_pgid: int | None = None
    app_known_members: dict[int, str] = {}
    service_started = False
    service_stopped = False
    try:
        service_started = True
        case_d._start_cli_service(vibe_bin, case_root, service_env)
        before = base._settled_before_snapshot(
            avibe_home,
            launch_agents,
            pre_install_real_launch_agents,
            pre_install_launchctl_labels,
        )
        control_probes = base.run_control_probes()
        control_after = base.take_snapshot(
            avibe_home,
            launch_agents,
            real_launch_agents_dir=real_launch_agents,
            launchctl_labels=base.current_launchctl_labels(),
        )
        app_proc, app_pgid, app_known_members = _launch_desktop(case_binary, desktop_env, case_root)
        _wait_desktop_attach(app_proc, home / base.BOOTSTRAP_LOG_REL)
        app_known_members.update(base.pgid_member_entries(app_pgid))
        # Capture positive Computer Use baseline while Desktop is attached so post-removal
        # degradation is measured relative to an observed supported=true state.
        try:
            intel_smoke.wait_for(
                lambda: (
                    (app_proc.poll() is not None)
                    or intel_smoke.local_json("/api/desktop/computer-use/status").get("supported") is True
                ),
                20,
            )
        except TimeoutError:
            pass
        attached_cu_status = intel_smoke.local_json("/api/desktop/computer-use/status")
        base.quit_app_gracefully(app_proc, app_pgid, app_known_members)
        app_proc = None
        app_pgid = None
        app_known_members = {}

        app_support = home / APP_SUPPORT_REL
        shutil.rmtree(case_app)
        if app_support.exists():
            shutil.rmtree(app_support)
        time.sleep(2)

        after = base.take_snapshot(
            avibe_home,
            launch_agents,
            real_launch_agents_dir=real_launch_agents,
            launchctl_labels=base.current_launchctl_labels(),
        )
        ver_cmd = subprocess.run(
            [str(vibe_bin), "version"],
            cwd=case_root,
            env=service_env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=30,
            check=False,
        )
        details = assert_case_e_after_desktop_removal(
            before=before,
            after=after,
            control_after=control_after,
            expected_version=main_bundle.package_version,
            app_exists=case_app.exists(),
            app_support_exists=app_support.exists(),
            service_alive=base.pid_alive(before.service_pid),
            ui_alive=base.pid_alive(before.ui_pid),
            ready_payload=intel_smoke.local_json("/ready"),
            health_payload=intel_smoke.local_json("/health"),
            version_payload=intel_smoke.local_json("/api/version"),
            attached_cu_status=attached_cu_status,
            cu_status=intel_smoke.local_json("/api/desktop/computer-use/status"),
            vibe_version_exit=ver_cmd.returncode,
            vibe_version_output=ver_cmd.stdout.decode("utf-8", errors="replace"),
            vibe_launcher_intact=vibe_bin.is_file() and vibe_bin.resolve().is_relative_to(avibe_home.resolve()),
        )
        _stop_cli_service(vibe_bin, case_root, service_env, (before.service_pid, before.ui_pid))
        service_stopped = True
        verdict = (
            "Deleting Avibe.app and ~/Library/Application Support/bot.avibe.desktop left the CLI install, "
            f"running service ({main_bundle.package_version}), ~/.avibe, SQLite state, and `vibe version` intact; "
            "Computer Use degraded cleanly to unavailable."
        )
        return {
            "id": "E",
            "status": "pass",
            "desktop_tag": main_bundle.tag,
            "cli_tag": main_bundle.tag,
            "what_a_user_gets": verdict,
            "details": {**details, "control_probes": control_probes},
        }
    finally:
        cleanup_error: BaseException | None = None
        try:
            base.cleanup_app_process_group(app_proc, app_pgid, app_known_members)
        except BaseException as exc:
            cleanup_error = exc
        if service_started and not service_stopped and vibe_bin.is_file():
            subprocess.run(
                [str(vibe_bin), "stop"],
                cwd=case_root,
                env=service_env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=30,
                check=False,
            )
        if cleanup_error is not None:
            raise cleanup_error


def render_matrix_markdown(tag: str, peer_tag: str | None, records: list[dict[str, Any]]) -> str:
    pair_label = f"{tag} / {peer_tag}" if peer_tag else tag
    lines = [
        f"## CLI-to-Desktop migration matrix ({pair_label})",
        "",
        "| Case | Desktop -> CLI | Status | What a user gets |",
        "| --- | --- | --- | --- |",
    ]
    switch_rows: list[str] = []
    skew_notes: list[str] = []
    for rec in records:
        pair = f"{rec.get('desktop_tag') or tag} -> {rec.get('cli_tag') or tag}"
        what = str(rec.get("what_a_user_gets", "")).replace("|", "/").replace("\n", " ")
        lines.append(f"| {rec['id']} | {pair} | {str(rec['status']).upper()} | {what} |")
        details = rec.get("details") or {}
        if isinstance(details.get("skew_profile_note"), str) and details["skew_profile_note"]:
            skew_notes.append(f"- Case {rec['id']} ({pair}): {details['skew_profile_note']}")
        for phase_label, key in (("cold", "full_desktop_switch_cold"), ("preseeded", "full_desktop_switch_preseeded")):
            fd = details.get(key)
            if isinstance(fd, dict):
                en = str(fd.get("ui_text_en") or "none").replace("|", "/")
                zh = str(fd.get("ui_text_zh") or "none").replace("|", "/")
                switch_rows.append(
                    f"| {rec['id']} ({phase_label}) | {pair} | {fd.get('http_status')} "
                    f"| {fd.get('available')} | {fd.get('reason') or 'none'} | {en} | {zh} |"
                )
    if switch_rows:
        lines.extend(
            [
                "",
                "### Whole-desktop switch UI copy (`GET /api/settings/computer-use/full-desktop`)",
                "",
                "| Case | Desktop -> CLI | HTTP | Available | Reason | UI text (en) | UI text (zh) |",
                "| --- | --- | ---: | --- | --- | --- | --- |",
                *switch_rows,
            ]
        )
    if skew_notes:
        lines.extend(["", *skew_notes])
    return "\n".join(lines) + "\n"


def run_migration_matrix(
    *,
    evidence: base.Evidence,
    root: Path,
    selected_cases: tuple[str, ...],
    main_bundle: VerifiedReleaseBundle,
    peer_bundle: VerifiedReleaseBundle | None,
    real_launch_agents: Path,
    pre_install_real_launch_agents: dict[str, base.FileEntry],
    pre_install_launchctl_labels: tuple[str, ...],
) -> list[dict[str, Any]]:
    uv_cache = root / "m-uv-cache"
    uv_python = root / "m-uv-python"
    uv_cache.mkdir(parents=True, exist_ok=True)
    uv_python.mkdir(parents=True, exist_ok=True)

    records: list[dict[str, Any]] = []
    any_failed = False

    def execute_one(stage_name: str, case_id: str, desktop_tag: str, cli_tag: str, fn) -> None:
        nonlocal any_failed
        started = time.monotonic()
        evidence.data["verdicts"][stage_name] = "fail"
        try:
            rec = fn()
            evidence.data["verdicts"][stage_name] = "pass"
        except Exception as exc:
            any_failed = True
            reason = exc.reason if isinstance(exc, base.AttachAssertionError) else type(exc).__name__
            if not evidence.data.get("failure_reason"):
                evidence.data["failure_reason"] = f"{stage_name}_{reason}"
            rec = {
                "id": case_id,
                "status": "fail",
                "desktop_tag": desktop_tag,
                "cli_tag": cli_tag,
                "failure_reason": reason,
                "what_a_user_gets": f"Case {case_id} failed ({reason}).",
                "details": exc.details if isinstance(exc, base.AttachAssertionError) else {},
            }
        finally:
            evidence.data["ms"][stage_name] = round((time.monotonic() - started) * 1000)
        records.append(rec)
        try:
            intel_smoke.wait_for(lambda: not intel_smoke.occupied(), 15)
        except TimeoutError:
            pass

    if "A" in selected_cases:
        execute_one(
            "case_a",
            "A",
            main_bundle.tag,
            main_bundle.tag,
            lambda: _run_attach_and_cu_case(
                case_id="A",
                cli_bundle=main_bundle,
                desktop_bundle=main_bundle,
                case_root=root / "m-a",
                uv_cache=uv_cache,
                uv_python=uv_python,
                real_launch_agents=real_launch_agents,
                pre_install_real_launch_agents=pre_install_real_launch_agents,
                pre_install_launchctl_labels=pre_install_launchctl_labels,
                require_desktop_control_snapshot=True,
                check_version_badge=True,
            ),
        )
    if "B" in selected_cases:
        execute_one(
            "case_b",
            "B",
            main_bundle.tag,
            main_bundle.tag,
            lambda: _run_case_b(
                main_bundle=main_bundle,
                case_root=root / "m-b",
                uv_cache=uv_cache,
                uv_python=uv_python,
            ),
        )
    if "C" in selected_cases:
        assert peer_bundle is not None
        execute_one(
            "case_c1",
            "C1",
            main_bundle.tag,
            peer_bundle.tag,
            lambda: _run_attach_and_cu_case(
                case_id="C1",
                cli_bundle=peer_bundle,
                desktop_bundle=main_bundle,
                case_root=root / "m-c1",
                uv_cache=uv_cache,
                uv_python=uv_python,
                real_launch_agents=real_launch_agents,
                pre_install_real_launch_agents=pre_install_real_launch_agents,
                pre_install_launchctl_labels=pre_install_launchctl_labels,
                require_desktop_control_snapshot=False,
                check_version_badge=False,
            ),
        )
        execute_one(
            "case_c2",
            "C2",
            peer_bundle.tag,
            main_bundle.tag,
            lambda: _run_attach_and_cu_case(
                case_id="C2",
                cli_bundle=main_bundle,
                desktop_bundle=peer_bundle,
                case_root=root / "m-c2",
                uv_cache=uv_cache,
                uv_python=uv_python,
                real_launch_agents=real_launch_agents,
                pre_install_real_launch_agents=pre_install_real_launch_agents,
                pre_install_launchctl_labels=pre_install_launchctl_labels,
                require_desktop_control_snapshot=False,
                check_version_badge=False,
            ),
        )
    if "E" in selected_cases:
        execute_one(
            "case_e",
            "E",
            main_bundle.tag,
            main_bundle.tag,
            lambda: _run_case_e(
                main_bundle=main_bundle,
                case_root=root / "m-e",
                uv_cache=uv_cache,
                uv_python=uv_python,
                real_launch_agents=real_launch_agents,
                pre_install_real_launch_agents=pre_install_real_launch_agents,
                pre_install_launchctl_labels=pre_install_launchctl_labels,
            ),
        )

    evidence.data["matrix"] = {
        "peer_tag": peer_bundle.tag if peer_bundle is not None else None,
        "cases": records,
    }
    evidence.data["matrix_markdown"] = render_matrix_markdown(
        main_bundle.tag,
        peer_bundle.tag if peer_bundle is not None else None,
        records,
    )
    if any_failed:
        raise base.AttachAssertionError(evidence.data.get("failure_reason") or "matrix_failed")
    return records
