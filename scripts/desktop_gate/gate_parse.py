#!/usr/bin/env python3
"""Pure stdlib parsers, redaction, and JSON result emission for Desktop gate scripts.

This module has no external dependencies and performs no OS/GUI side effects so it
can run directly on the macOS guest (Python 3 stdlib only) and be unit-tested offline
with fixture inputs.
"""

from __future__ import annotations

import argparse
from datetime import datetime
import ipaddress
import json
import os
from pathlib import Path
import plistlib
import re
import sys
from typing import Any
import uuid

# Patterns stripped from evidence/observed/expected strings before output.
_REDACT_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"https?://[^\s\"'<>|]+", re.IGNORECASE), "<redacted-url>"),
    (re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"), "<redacted-email>"),
    (re.compile(r"\b(?:[A-Za-z0-9-]+\.)+avibe\.bot\b", re.IGNORECASE), "<redacted-host>"),
    (
        re.compile(
            r"(?i)\b(authorization|cookie|set-cookie|bearer|token|secret|password|passwd|"
            r"api[_-]?key|session[_-]?id|account[_-]?id|profile[_-]?id|instance[_-]?id|"
            r"tunnel[_-]?id)\s*([:=])\s*([^\s,;\"']+)"
        ),
        r"\1\2<redacted>",
    ),
    (
        re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}"),
        "Bearer <redacted>",
    ),
    (
        re.compile(
            r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
        ),
        "<redacted-id>",
    ),
    (
        re.compile(r"\b(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)\b"),
        "<redacted-ip>",
    ),
)

_TS_PREFIX_RE = re.compile(r"^\+(?P<sec>\d+(?:\.\d+)?)s\s+(?P<body>.*)$")
_PANIC_RE = re.compile(
    r"(?:panicked at|thread\s+'[^']*'\s+panicked|RUST_BACKTRACE|fatal runtime error)",
    re.IGNORECASE,
)
_RESTORE_ERR_RE = re.compile(r"desktop account restore:\s*([A-Za-z0-9_.-]+)")
_RELOAD_SIGNAL_RE = re.compile(
    r"desktop direct:\s*(?:a direct-only session carried tunnel connections after its reload|"
    r"an instance could not be opened again|a window did not take its route)"
)

_LOG_TS_RE = re.compile(
    r"^(?P<ts>\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2})(?:[.,](?P<ms>\d{1,6}))?\b"
)
_HMS_ONLY_RE = re.compile(r"^(?P<hms>\d{2}:\d{2}:\d{2})\b")
_DIRECT_PATH_RE = re.compile(
    r"\bdirect path connection=(?P<conn>\d+)\s+phase=(?P<phase>[a-z]+)\s+selected=(?P<selected>[a-z0-9_]+)"
    r"(?:.*?\bscope=(?P<scope>[a-z]+))?"
    r"(?:.*?\bclient=(?P<client>[a-z0-9_-]+))?"
)
_SHORT_PATH_RE = re.compile(
    r"\bpath connection=(?P<conn>\d+)\s+phase=(?P<phase>[a-z]+)\s+selected=(?P<selected>[a-z0-9_]+)"
    r"(?:.*?\bscope=(?P<scope>[a-z]+))?"
    r"(?:.*?\bclient=(?P<client>[a-z0-9_-]+))?"
)
_RENDEZVOUS_OUTCOME_RE = re.compile(
    r"\bdirect rendezvous\b.*?\boutcome=(?P<outcome>[a-z_]+)\s+reason=(?P<reason>[a-z0-9_]+)"
)
_DIRECT_RESET_RE = re.compile(
    r"\b(?:direct transport sidecar (?:restarting|unavailable)|Application startup complete\.)"
)
_DIRECT_STATUS_STATE_RE = re.compile(r"^\s*State:\s*(\S+)", re.MULTILINE)
_DIRECT_STATUS_REASON_RE = re.compile(r"^\s*Reason:\s*(\S+)", re.MULTILINE)
_DIRECT_STATUS_TRANSPORT_RE = re.compile(r"^\s*Transport:\s*(\S+)", re.MULTILINE)

_DIRECT_OFF_REASONS = frozenset({"disabled", "setting_off", "not_running", "stopped"})
_DIRECT_FAMILIES = frozenset({"ipv4", "ipv6"})


def sanitize_text(value: str) -> str:
    """Redact URLs, emails, hostnames, tokens, cookies, UUIDs, and IP addresses."""
    result = value
    for pattern, replacement in _REDACT_RULES:
        result = pattern.sub(replacement, result)
    return result


def sanitize_value(value: Any) -> Any:
    """Recursively sanitize any JSON-serializable structure before output."""
    if isinstance(value, str):
        return sanitize_text(value)
    if isinstance(value, list):
        return [sanitize_value(item) for item in value]
    if isinstance(value, dict):
        return {str(k): sanitize_value(v) for k, v in value.items()}
    return value


def format_result_line(
    *,
    check: str,
    passed: bool,
    observed: Any,
    expected: Any,
    evidence: str,
) -> str:
    """Build one compact, redacted JSON result line matching the gate contract."""
    payload = {
        "check": str(check),
        "pass": bool(passed),
        "observed": sanitize_value(observed),
        "expected": sanitize_value(expected),
        "evidence": sanitize_text(str(evidence)),
    }
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=True)


_RECORD_ALLOWED_KEYS = frozenset({"schema_version", "profile_id", "account_id", "last_committed"})


def _is_valid_uuid(value: Any) -> bool:
    if not isinstance(value, str) or not value:
        return False
    try:
        uuid.UUID(value)
        return True
    except ValueError:
        return False


def _is_valid_client_target(value: Any) -> bool:
    if not isinstance(value, dict):
        return False
    kind = value.get("kind")
    if kind == "local":
        name = value.get("name")
        instance_id = value.get("instance_id")
        return isinstance(name, str) and (instance_id is None or isinstance(instance_id, str))
    if kind == "remote":
        return (
            isinstance(value.get("name"), str)
            and isinstance(value.get("instance_id"), str)
            and isinstance(value.get("canonical_origin"), str)
        )
    return False


def parse_record_text(text: str) -> dict[str, Any]:
    """Parse instance-client.json matching native ConnectionStore::load rules.

    Never returns raw identifiers, names, or origins.
    """
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        return {
            "exists": True,
            "valid": False,
            "error": "invalid_json",
            "schema_version": None,
            "last_committed_kind": None,
            "account_id_key_present": False,
            "account_id_state": "unreadable",
            "signed_in": False,
            "signed_out": False,
        }
    if not isinstance(data, dict):
        return {
            "exists": True,
            "valid": False,
            "error": "not_an_object",
            "schema_version": None,
            "last_committed_kind": None,
            "account_id_key_present": False,
            "account_id_state": "unreadable",
            "signed_in": False,
            "signed_out": False,
        }

    schema_version = data.get("schema_version")
    schema_ok = type(schema_version) is int and schema_version == 1
    profile_ok = _is_valid_uuid(data.get("profile_id"))
    unknown_keys = set(data.keys()) - _RECORD_ALLOWED_KEYS

    last_committed = data.get("last_committed")
    kind = last_committed.get("kind") if isinstance(last_committed, dict) else None
    if kind not in ("local", "remote"):
        kind = None
    target_ok = _is_valid_client_target(last_committed)

    key_present = "account_id" in data
    raw_account = data.get("account_id")
    if not key_present:
        account_state = "missing"
        account_ok = True  # serde Option<String> defaults to None when omitted
    elif raw_account is None:
        account_state = "null"
        account_ok = True
    elif isinstance(raw_account, str):
        account_state = "present" if raw_account.strip() else "empty_string"
        account_ok = True
    else:
        account_state = "invalid_type"
        account_ok = False

    error: str | None = None
    if unknown_keys:
        error = "unknown_fields"
    elif not schema_ok:
        error = "invalid_schema_version"
    elif not profile_ok:
        error = "invalid_profile_id"
    elif not account_ok:
        error = "invalid_account_id"
    elif not target_ok:
        error = "invalid_last_committed"

    valid = error is None
    return {
        "exists": True,
        "valid": valid,
        "error": error,
        "schema_version": schema_version if type(schema_version) is int else None,
        "last_committed_kind": kind if target_ok else None,
        "account_id_key_present": key_present,
        "account_id_state": account_state,
        "signed_in": valid and account_state == "present",
        "signed_out": valid and key_present and account_state == "null",
    }


def parse_record_file(path: str | Path) -> dict[str, Any]:
    """Read and parse instance-client.json from disk without leaking IDs."""
    record_path = Path(path)
    if not record_path.exists():
        return {
            "exists": False,
            "valid": False,
            "error": "file_not_found",
            "schema_version": None,
            "last_committed_kind": None,
            "account_id_key_present": False,
            "account_id_state": "missing",
            "signed_in": False,
            "signed_out": False,
        }
    try:
        text = record_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {
            "exists": True,
            "valid": False,
            "error": "read_failed",
            "schema_version": None,
            "last_committed_kind": None,
            "account_id_key_present": False,
            "account_id_state": "unreadable",
            "signed_in": False,
            "signed_out": False,
        }
    return parse_record_text(text)


def parse_desktop_stderr(text: str) -> dict[str, Any]:
    """Parse raw or timestamp-prefixed (+1.2s ...) Desktop stderr output."""
    panic_count = 0
    started_count = 0
    first_started_sec: float | None = None
    ended_count = 0
    first_ended_sec: float | None = None
    restore_errors: list[str] = []
    reload_signal_count = 0
    line_count = 0

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        line_count += 1
        elapsed: float | None = None
        body = line
        m_ts = _TS_PREFIX_RE.match(line)
        if m_ts:
            elapsed = float(m_ts.group("sec"))
            body = m_ts.group("body")

        if _PANIC_RE.search(body):
            panic_count += 1
        if "desktop direct: a session started" in body:
            started_count += 1
            if first_started_sec is None and elapsed is not None:
                first_started_sec = elapsed
        if "desktop direct: a session ended" in body:
            ended_count += 1
            if first_ended_sec is None and elapsed is not None:
                first_ended_sec = elapsed
        m_restore = _RESTORE_ERR_RE.search(body)
        if m_restore:
            restore_errors.append(m_restore.group(1))
        if _RELOAD_SIGNAL_RE.search(body):
            reload_signal_count += 1

    return {
        "line_count": line_count,
        "panic_count": panic_count,
        "direct_session_started_count": started_count,
        "first_direct_session_started_sec": first_started_sec,
        "direct_session_ended_count": ended_count,
        "first_direct_session_ended_sec": first_ended_sec,
        "restore_errors": restore_errors,
        "reload_signal_count": reload_signal_count,
    }


def _parse_log_timestamp(line: str) -> tuple[float | None, str | None]:
    """Extract an epoch-seconds timestamp (local time) or HH:MM:SS from a log line."""
    m_full = _LOG_TS_RE.match(line)
    if m_full:
        ts_str = m_full.group("ts")
        ms_str = m_full.group("ms") or "0"
        frac = float(f"0.{ms_str}")
        dt = datetime.strptime(ts_str, "%Y-%m-%d %H:%M:%S")
        return dt.timestamp() + frac, ts_str.split(" ", 1)[1]
    m_hms = _HMS_ONLY_RE.match(line)
    if m_hms:
        return None, m_hms.group("hms")
    return None, None


def _hms_to_seconds(hms: str) -> int:
    h, m, s = hms.split(":")
    return int(h) * 3600 + int(m) * 60 + int(s)


def _elapsed_between(
    start_epoch: float | None,
    start_hms: str | None,
    event_epoch: float | None,
    event_hms: str | None,
) -> float | None:
    if start_epoch is not None and event_epoch is not None:
        return round(event_epoch - start_epoch, 3)
    if start_hms is not None and event_hms is not None:
        delta = _hms_to_seconds(event_hms) - _hms_to_seconds(start_hms)
        if delta < -43200:
            delta += 86400
        return float(delta)
    return None


def parse_vibe_ui_log(
    text: str,
    *,
    since_epoch: float | None = None,
    since_hms: str | None = None,
    lift_epoch: float | None = None,
    lift_hms: str | None = None,
    target_selected: str | None = None,
    client_filter: str | None = None,
    require_disruption: bool = False,
) -> dict[str, Any]:
    """Parse direct path / rendezvous lines from vibe_ui.log.

    When ``client_filter`` is set (e.g. ``"desktop"``), only path reports and
    ``rendezvous path_use`` lines attributed to that client are counted.
    When ``require_disruption`` is True, ``first_target_elapsed_sec`` is only
    recorded after a disruption event (``phase=close`` or ``selected=relay|unknown``)
    has been observed for that client since ``since_epoch``/``since_hms``, and
    after ``lift_epoch``/``lift_hms`` (if provided).
    Never returns raw hostnames, IPs, generation hashes, or session IDs.
    """
    path_events: list[dict[str, Any]] = []
    latest_selected: str | None = None
    latest_scope: str | None = None
    latest_direct_selected: str | None = None
    active_paths: dict[int, tuple[str, str | None]] = {}
    tunnel_fallback_seen = False
    disruption_seen = False
    first_tunnel_elapsed_sec: float | None = None
    first_direct_elapsed_sec: float | None = None
    first_target_elapsed_sec: float | None = None
    first_target_hms: str | None = None

    ref_lift_epoch = lift_epoch if lift_epoch is not None else since_epoch
    ref_lift_hms = lift_hms if lift_hms is not None else since_hms

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        ev_epoch, ev_hms = _parse_log_timestamp(line)
        rel = _elapsed_between(since_epoch, since_hms, ev_epoch, ev_hms)
        after_mark = True
        if since_epoch is not None and ev_epoch is not None:
            after_mark = ev_epoch >= (since_epoch - 0.5)
        elif since_hms is not None and ev_hms is not None:
            after_mark = rel is not None and rel >= -0.5

        rel_lift = _elapsed_between(ref_lift_epoch, ref_lift_hms, ev_epoch, ev_hms)
        after_lift = True
        if ref_lift_epoch is not None and ev_epoch is not None:
            after_lift = ev_epoch >= (ref_lift_epoch - 0.5)
        elif ref_lift_hms is not None and ev_hms is not None:
            after_lift = rel_lift is not None and rel_lift >= -0.5

        if _DIRECT_RESET_RE.search(line):
            active_paths.clear()
            continue

        m_path = _DIRECT_PATH_RE.search(line) or _SHORT_PATH_RE.search(line)
        if m_path:
            phase = m_path.group("phase")
            selected = m_path.group("selected")
            scope = m_path.group("scope")
            client = m_path.group("client")
            if client_filter is not None and client != client_filter:
                continue
            conn = int(m_path.group("conn"))
            event = {
                "kind": "path",
                "hms": ev_hms,
                "connection": conn,
                "phase": phase,
                "selected": selected,
                "scope": scope,
                "client": client,
            }
            path_events.append(event)
            if phase in ("open", "change"):
                if after_mark:
                    latest_selected = selected
                    latest_scope = scope
                    active_paths.pop(conn, None)
                    active_paths[conn] = (selected, scope)
                    if selected in ("relay", "unknown"):
                        disruption_seen = True
                if selected in _DIRECT_FAMILIES:
                    if after_mark:
                        latest_direct_selected = selected
                        if first_direct_elapsed_sec is None:
                            first_direct_elapsed_sec = max(0.0, rel) if rel is not None else 0.0
                if after_lift and first_target_elapsed_sec is None:
                    if (not require_disruption) or disruption_seen:
                        matches_target = (
                            (target_selected == "direct" and selected in _DIRECT_FAMILIES)
                            or (target_selected is not None and selected == target_selected)
                        )
                        if matches_target:
                            first_target_elapsed_sec = max(0.0, rel_lift) if rel_lift is not None else 0.0
                            first_target_hms = ev_hms
            elif phase == "close":
                if after_mark:
                    active_paths.pop(conn, None)
                    tunnel_fallback_seen = True
                    disruption_seen = True
                    if first_tunnel_elapsed_sec is None:
                        first_tunnel_elapsed_sec = max(0.0, rel) if rel is not None else 0.0
            continue

        m_rv = _RENDEZVOUS_OUTCOME_RE.search(line)
        if m_rv:
            outcome = m_rv.group("outcome")
            reason = m_rv.group("reason")
            if after_mark and outcome == "refused" and reason in _DIRECT_OFF_REASONS:
                active_paths.clear()
                tunnel_fallback_seen = True
                if first_tunnel_elapsed_sec is None:
                    first_tunnel_elapsed_sec = max(0.0, rel) if rel is not None else 0.0
            continue

    active_selected, active_scope = (
        list(active_paths.values())[-1] if active_paths else (None, None)
    )
    return {
        "event_count": len(path_events),
        "latest_selected": latest_selected,
        "latest_scope": latest_scope,
        "active_selected": active_selected,
        "active_scope": active_scope,
        "latest_direct_selected": latest_direct_selected,
        "tunnel_fallback_seen": tunnel_fallback_seen,
        "disruption_seen": disruption_seen,
        "first_tunnel_elapsed_sec": first_tunnel_elapsed_sec,
        "first_direct_elapsed_sec": first_direct_elapsed_sec,
        "first_target_elapsed_sec": first_target_elapsed_sec,
        "first_target_hms": first_target_hms,
    }


def parse_service_status(text: str) -> dict[str, Any]:
    """Parse `vibe status` JSON payload (`running`, `state`).

    `vibe status` always exits 0; callers must inspect the parsed state rather
    than the CLI exit code.
    """
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        return {
            "valid": False,
            "running": False,
            "state": None,
            "reachable": False,
            "stopped": False,
        }
    if not isinstance(data, dict):
        return {
            "valid": False,
            "running": False,
            "state": None,
            "reachable": False,
            "stopped": False,
        }
    running = data.get("running") is True
    raw_state = data.get("state")
    state = raw_state.lower() if isinstance(raw_state, str) else None
    reachable = running and state == "running"
    stopped = (data.get("running") is False) and state != "running"
    return {
        "valid": isinstance(data.get("running"), bool) and state is not None,
        "running": running,
        "state": state,
        "reachable": reachable,
        "stopped": stopped,
    }


def match_process_pids(
    ps_output: str,
    exe_path: str,
    *,
    resolved_exe: str | None = None,
) -> list[str]:
    """Match PIDs from `ps -eo pid=,args=` without splitting paths on spaces.

    Matches when the command string equals a target executable path or starts
    with that path followed by whitespace (command-line arguments).
    """
    candidates: list[str] = []
    for path in (exe_path, resolved_exe):
        if path and path not in candidates:
            candidates.append(path)

    pids: list[str] = []
    for raw_line in ps_output.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue
        parts = stripped.split(None, 1)
        if len(parts) < 2:
            continue
        pid_str, args_str = parts
        if not pid_str.isdigit():
            continue
        for cand in candidates:
            if args_str == cand or args_str.startswith(cand + " ") or args_str.startswith(cand + "\t"):
                pids.append(pid_str)
                break
    return pids


def parse_direct_status(text: str) -> dict[str, Any]:
    """Parse `vibe remote direct status` stdout/stderr."""
    m_state = _DIRECT_STATUS_STATE_RE.search(text)
    m_reason = _DIRECT_STATUS_REASON_RE.search(text)
    m_transport = _DIRECT_STATUS_TRANSPORT_RE.search(text)
    return {
        "state": m_state.group(1).lower() if m_state else None,
        "reason": m_reason.group(1).lower() if m_reason else None,
        "transport": m_transport.group(1).lower() if m_transport else None,
    }


def parse_info_plist_bytes(raw: bytes) -> dict[str, Any]:
    """Parse macOS Info.plist XML or binary bytes using stdlib plistlib."""
    try:
        data = plistlib.loads(raw)
    except Exception:
        return {"valid": False, "version": None, "bundle_id": None}
    if not isinstance(data, dict):
        return {"valid": False, "version": None, "bundle_id": None}
    version = data.get("CFBundleShortVersionString")
    bundle_id = data.get("CFBundleIdentifier")
    return {
        "valid": isinstance(version, str) and bool(version.strip()),
        "version": version.strip() if isinstance(version, str) else None,
        "bundle_id": bundle_id.strip() if isinstance(bundle_id, str) else None,
    }


def parse_codesign_dvv(text: str, *, expected_team_id: str | None = None) -> dict[str, Any]:
    """Parse `codesign -dvv` output without printing raw team IDs or names."""
    team_id: str | None = None
    signature_adhoc = False
    has_authority = False

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if line.startswith("TeamIdentifier="):
            val = line.split("=", 1)[1].strip()
            if val and val.lower() != "not set":
                team_id = val
        elif line.startswith("Signature=") and "adhoc" in line.lower():
            signature_adhoc = True
        elif line.startswith("Authority="):
            has_authority = True

    present = team_id is not None and not signature_adhoc
    matches_expected: bool | None = None
    if expected_team_id:
        matches_expected = present and team_id == expected_team_id

    return {
        "team_identifier_present": present,
        "team_identifier_state": (
            "matches_expected"
            if matches_expected is True
            else ("mismatch" if matches_expected is False else ("present" if present else "not_set"))
        ),
        "adhoc": signature_adhoc,
        "has_authority": has_authority,
    }


def parse_xattr_quarantine(text: str) -> dict[str, Any]:
    """Count com.apple.quarantine occurrences in `xattr -r -l` / `xattr -l` output."""
    count = sum(1 for line in text.splitlines() if "com.apple.quarantine" in line)
    return {
        "quarantine_count": count,
        "quarantine_absent": count == 0,
    }


def _parse_json_or_str(raw: str) -> Any:
    try:
        return json.loads(raw)
    except ValueError:
        return raw


def _cmd_emit(args: argparse.Namespace) -> int:
    passed = args.passed.lower() in ("true", "1", "yes", "pass")
    observed = _parse_json_or_str(args.observed)
    expected = _parse_json_or_str(args.expected)
    print(
        format_result_line(
            check=args.check,
            passed=passed,
            observed=observed,
            expected=expected,
            evidence=args.evidence,
        )
    )
    return 0


def _cmd_parse_record(args: argparse.Namespace) -> int:
    result = parse_record_file(args.path)
    if args.field:
        val = result.get(args.field)
        if val is None:
            print("null")
        elif isinstance(val, bool):
            print("true" if val else "false")
        else:
            print(val)
    else:
        print(json.dumps(result, separators=(",", ":"), ensure_ascii=True))
    return 0


def _cmd_parse_stderr(args: argparse.Namespace) -> int:
    path = Path(args.path)
    text = path.read_text(encoding="utf-8", errors="replace") if path.exists() else ""
    result = parse_desktop_stderr(text)
    if args.field:
        val = result.get(args.field)
        if val is None:
            print("null")
        elif isinstance(val, bool):
            print("true" if val else "false")
        elif isinstance(val, list):
            print(",".join(str(x) for x in val))
        else:
            print(val)
    else:
        print(json.dumps(result, separators=(",", ":"), ensure_ascii=True))
    return 0


# Keep in sync with the fixed destination rules in gate_block_private_paths.
_PF_RANGES = {
    "ipv4": tuple(
        ipaddress.IPv4Network(cidr)
        for cidr in ("10.0.0.0/8", "100.64.0.0/10", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16")
    ),
    "ipv6": (ipaddress.IPv6Network("fc00::/7"), ipaddress.IPv6Network("fe80::/10")),
}


def pf_covers_guest_prefixes(text: str, family: str) -> bool:
    """A local peer can be on any guest prefix. Never guess which one from the log."""
    tag = "inet" if family == "ipv4" else "inet6"
    found = False
    for line in text.splitlines():
        fields = line.split()
        if not fields or fields[0] != tag:
            continue
        if len(fields) < 4:
            return False
        _, address, kind, mask = fields[:4]
        try:
            if family == "ipv4":
                if kind != "netmask" or not re.fullmatch(r"0x[0-9a-fA-F]{8}", mask):
                    return False
                netmask = ipaddress.IPv4Address(int(mask, 16))
                prefix = ipaddress.IPv4Network((address, str(netmask)), strict=False)
                if prefix.netmask != netmask:  # Reject host masks accepted by ipaddress.
                    return False
            else:
                if kind != "prefixlen" or not re.fullmatch(r"[0-9]{1,3}", mask):
                    return False
                # macOS appends an interface zone to link-local addresses.
                address, zone, interface = address.partition("%")
                if zone and not re.fullmatch(r"[a-zA-Z0-9_.-]+", interface):
                    return False
                prefix = ipaddress.IPv6Network((address, int(mask)), strict=False)
        except ValueError:
            return False
        if prefix.is_loopback:
            continue
        if not any(prefix.subnet_of(rule) for rule in _PF_RANGES[family]):
            return False
        found = True
    return found


def _cmd_check_pf_prefixes(args: argparse.Namespace) -> int:
    return 0 if pf_covers_guest_prefixes(sys.stdin.read(), args.family) else 1


def _cmd_parse_vibe_ui_log(args: argparse.Namespace) -> int:
    path = Path(args.path)
    start_line = max(0, args.from_line)
    current_text = path.read_text(encoding="utf-8", errors="replace") if path.exists() else ""
    if args.include_backups and start_line == 0 and not _DIRECT_RESET_RE.search(current_text):
        backup_chunks: list[str] = []
        for index in range(1, 6):
            backup = path.with_name(f"{path.name}.{index}")
            if not backup.exists():
                continue
            chunk = backup.read_text(encoding="utf-8", errors="replace")
            backup_chunks.append(chunk)
            if _DIRECT_RESET_RE.search(chunk):
                break
        text = "\n".join([*reversed(backup_chunks), current_text])
    else:
        text = "\n".join(current_text.splitlines()[start_line:])
    result = parse_vibe_ui_log(
        text,
        since_epoch=args.since_epoch,
        since_hms=args.since_hms,
        lift_epoch=args.lift_epoch,
        lift_hms=args.lift_hms,
        target_selected=args.target_selected,
        client_filter=args.client,
        require_disruption=args.require_disruption,
    )
    if args.field == "latest_path":
        # Return both from one snapshot even if the log is growing.
        print(result["latest_selected"] or "null", result["latest_scope"] or "null")
    elif args.field == "active_path":
        print(result["active_selected"] or "null", result["active_scope"] or "null")
    elif args.field:
        val = result.get(args.field)
        if val is None:
            print("null")
        elif isinstance(val, bool):
            print("true" if val else "false")
        else:
            print(val)
    else:
        print(json.dumps(result, separators=(",", ":"), ensure_ascii=True))
    return 0


def _cmd_parse_direct_status(args: argparse.Namespace) -> int:
    text = sys.stdin.read() if args.path == "-" else Path(args.path).read_text(encoding="utf-8", errors="replace")
    result = parse_direct_status(text)
    if args.field:
        val = result.get(args.field)
        print("null" if val is None else val)
    else:
        print(json.dumps(result, separators=(",", ":"), ensure_ascii=True))
    return 0


def _cmd_parse_service_status(args: argparse.Namespace) -> int:
    text = sys.stdin.read() if args.path == "-" else Path(args.path).read_text(encoding="utf-8", errors="replace")
    result = parse_service_status(text)
    if args.field:
        val = result.get(args.field)
        if val is None:
            print("null")
        elif isinstance(val, bool):
            print("true" if val else "false")
        else:
            print(val)
    else:
        print(json.dumps(result, separators=(",", ":"), ensure_ascii=True))
    return 0


def _cmd_match_pids(args: argparse.Namespace) -> int:
    ps_output = sys.stdin.read() if args.ps_file == "-" else Path(args.ps_file).read_text(encoding="utf-8", errors="replace")
    resolved = os.path.realpath(args.exe_path) if os.path.exists(args.exe_path) else None
    for pid in match_process_pids(ps_output, args.exe_path, resolved_exe=resolved):
        print(pid)
    return 0


def _cmd_parse_plist(args: argparse.Namespace) -> int:
    path = Path(args.path)
    raw = path.read_bytes() if path.exists() else b""
    result = parse_info_plist_bytes(raw)
    if args.field:
        val = result.get(args.field)
        if val is None:
            print("null")
        elif isinstance(val, bool):
            print("true" if val else "false")
        else:
            print(val)
    else:
        print(json.dumps(result, separators=(",", ":"), ensure_ascii=True))
    return 0


def _cmd_parse_codesign(args: argparse.Namespace) -> int:
    text = sys.stdin.read() if args.path == "-" else Path(args.path).read_text(encoding="utf-8", errors="replace")
    expected_team = args.expected_team_id or os.environ.get("AVIBE_GATE_EXPECTED_TEAM_ID") or None
    result = parse_codesign_dvv(text, expected_team_id=expected_team)
    if args.field:
        val = result.get(args.field)
        if val is None:
            print("null")
        elif isinstance(val, bool):
            print("true" if val else "false")
        else:
            print(val)
    else:
        print(json.dumps(result, separators=(",", ":"), ensure_ascii=True))
    return 0


def _cmd_parse_xattr(args: argparse.Namespace) -> int:
    text = sys.stdin.read() if args.path == "-" else Path(args.path).read_text(encoding="utf-8", errors="replace")
    result = parse_xattr_quarantine(text)
    if args.field:
        val = result.get(args.field)
        if isinstance(val, bool):
            print("true" if val else "false")
        else:
            print(val)
    else:
        print(json.dumps(result, separators=(",", ":"), ensure_ascii=True))
    return 0


def _cmd_sanitize(args: argparse.Namespace) -> int:
    text = sys.stdin.read() if args.text is None else args.text
    print(sanitize_text(text))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Desktop gate pure parser and JSON emitter")
    sub = parser.add_subparsers(dest="command", required=True)

    p_emit = sub.add_parser("emit", help="Emit one redacted JSON check result line")
    p_emit.add_argument("--check", required=True)
    p_emit.add_argument("--pass", dest="passed", required=True)
    p_emit.add_argument("--observed", required=True)
    p_emit.add_argument("--expected", required=True)
    p_emit.add_argument("--evidence", default="")
    p_emit.set_defaults(func=_cmd_emit)

    p_rec = sub.add_parser("parse-record", help="Parse instance-client.json")
    p_rec.add_argument("path")
    p_rec.add_argument("--field", default=None)
    p_rec.set_defaults(func=_cmd_parse_record)

    p_err = sub.add_parser("parse-stderr", help="Parse Desktop stderr log")
    p_err.add_argument("path")
    p_err.add_argument("--field", default=None)
    p_err.set_defaults(func=_cmd_parse_stderr)

    p_pf = sub.add_parser("check-pf-prefixes", help="Check macOS ifconfig -a input against the built-in block")
    p_pf.add_argument("family", choices=tuple(_PF_RANGES))
    p_pf.set_defaults(func=_cmd_check_pf_prefixes)

    p_ui = sub.add_parser("parse-ui-log", help="Parse vibe_ui.log direct lines")
    p_ui.add_argument("path")
    p_ui.add_argument("--from-line", type=int, default=0)
    p_ui.add_argument("--include-backups", action="store_true")
    p_ui.add_argument("--since-epoch", type=float, default=None)
    p_ui.add_argument("--since-hms", default=None)
    p_ui.add_argument("--lift-epoch", type=float, default=None)
    p_ui.add_argument("--lift-hms", default=None)
    p_ui.add_argument("--target-selected", default=None)
    p_ui.add_argument("--client", default=None)
    p_ui.add_argument("--require-disruption", action="store_true")
    p_ui.add_argument("--field", default=None)
    p_ui.set_defaults(func=_cmd_parse_vibe_ui_log)

    p_ds = sub.add_parser("parse-direct-status", help="Parse vibe remote direct status")
    p_ds.add_argument("path", default="-", nargs="?")
    p_ds.add_argument("--field", default=None)
    p_ds.set_defaults(func=_cmd_parse_direct_status)

    p_ss = sub.add_parser("parse-service-status", help="Parse vibe status JSON payload")
    p_ss.add_argument("path", default="-", nargs="?")
    p_ss.add_argument("--field", default=None)
    p_ss.set_defaults(func=_cmd_parse_service_status)

    p_mp = sub.add_parser("match-pids", help="Match exact executable path in ps output")
    p_mp.add_argument("exe_path")
    p_mp.add_argument("--ps-file", default="-")
    p_mp.set_defaults(func=_cmd_match_pids)

    p_pl = sub.add_parser("parse-plist", help="Parse Info.plist version")
    p_pl.add_argument("path")
    p_pl.add_argument("--field", default=None)
    p_pl.set_defaults(func=_cmd_parse_plist)

    p_cs = sub.add_parser("parse-codesign", help="Parse codesign -dvv output")
    p_cs.add_argument("path", default="-", nargs="?")
    p_cs.add_argument("--expected-team-id", default=None)
    p_cs.add_argument("--field", default=None)
    p_cs.set_defaults(func=_cmd_parse_codesign)

    p_xa = sub.add_parser("parse-xattr", help="Parse xattr quarantine output")
    p_xa.add_argument("path", default="-", nargs="?")
    p_xa.add_argument("--field", default=None)
    p_xa.set_defaults(func=_cmd_parse_xattr)

    p_san = sub.add_parser("sanitize", help="Redact sensitive tokens/URLs/IDs from text")
    p_san.add_argument("text", nargs="?", default=None)
    p_san.set_defaults(func=_cmd_sanitize)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
