"""Rendezvous for remote direct paths.

An authorized remote client asks this instance, over the existing authenticated
origin, how to dial it directly: the instance's transport endpoint ID and the
addresses it can be reached on. Contract: ``docs/plans/remote-direct-rendezvous.md``.

The answer is public endpoint information for one authenticated session. It is
not a credential: a client that connects still passes the strict ingress and the
ordinary remote authentication. Nothing here holds or returns a private key.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import logging
import re
import secrets
import threading
import time
from collections import OrderedDict
from contextlib import suppress
from dataclasses import dataclass, field
from time import monotonic_ns
from typing import Any, Callable, Mapping
from urllib.parse import quote

from vibe.connection_settings import suspend_elapsed
from vibe.home_statement import Statement

logger = logging.getLogger(__name__)
# Publication reasons may originate in sidecar messages. Never log an arbitrary string.
_LOG_REFUSALS = frozenset({
    "owner_required", "no_reachable_address", "not_running", "starting", "stopped",
    "setting_off", "unpaired", "permission_denied", "permission_required", "permission_expired", "certificate_not_ready",
    "transport_installing", "transport_install_failed", "transport_not_installed", "transport_start_failed", "state_changed", "sidecar_exited",
})

RENDEZVOUS_VERSION = 1
# Application protocol the instance endpoint accepts and the client must offer.
DIRECT_ALPN = "avibe-direct/1"
RENDEZVOUS_TTL_SECONDS = 300
# How long a client waits before asking again when no endpoint is available.
UNAVAILABLE_RETRY_SECONDS = 60

_MAX_ADDRESSES = 8
_MAX_ADMISSIONS = 256
_MAX_ADMISSIONS_PER_SUBJECT = 8
# Client keys whose admission this instance renews by itself (``_Lasting``):
# one for each session, this many for the instance, the one unused longest
# dropped first. Requests that have not proved their key yet have as many
# places of their own and never take one of these.
_MAX_LASTING = 32
# How often the lifecycle asks whether each lasting key's session still counts.
# Under the sidecar's own 300 seconds, so a missed round ends nothing.
LASTING_RENEW_SECONDS = 120
# An endpoint ID is an Ed25519 public key in iroh's canonical lowercase hex.
_ENDPOINT_ID_RE = re.compile(r"[0-9a-f]{64}")
_SOCKET_ADDRESS_RE = re.compile(r"(?:\[(?P<v6>[0-9A-Fa-f:.]+)\]|(?P<v4>[0-9.]+)):(?P<port>[0-9]{1,5})")

_LAN_NETWORKS_V4 = tuple(ipaddress.ip_network(value) for value in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
_UNIQUE_LOCAL_V6 = ipaddress.ip_network("fc00::/7")
_KIND_ORDER = {"lan": 0, "ipv6": 1}


def log_listener_faults(faults: Any) -> None:
    """Log a valid batch after the shared decoder has accepted the request body.

    Listener faults obey the same body limits as every other field. Bodies the
    decoder rejects are still rejected; a malformed or over-five batch in a
    decoded request is ignored in full and does not change the offer.

    ``late`` is not a failure: the listener's first bind was confirmed after
    the page's first load had gone ahead without a route, and ``code`` is how
    long that bind took, in milliseconds (never negative).
    """
    if not isinstance(faults, list) or len(faults) > 5:
        return
    for fault in faults:
        if (
            not isinstance(fault, dict)
            or fault.keys() != {"step", "code", "background_seconds"}
            or fault["step"] not in ("bind", "waiting", "ownership", "deadline", "foreign", "socket", "late")
            or type(fault["code"]) is not int
            or not -(2**31) <= fault["code"] < 2**31
            or (fault["step"] == "late" and fault["code"] < 0)
            or type(fault["background_seconds"]) is not int
            or not 0 <= fault["background_seconds"] < 2**31
        ):
            return
    for fault in faults:
        logger.info(
            "direct rendezvous listener_fault step=%s code=%d background_seconds=%d",
            fault["step"], fault["code"], fault["background_seconds"],
        )


# What a desktop client may say of a direct leg that did not end in a working
# stream. Fixed words only: nothing a client sends is logged as it came. They
# are the desktop transport's own classification (`Stage` and `FaultCode` in
# desktop/src-tauri/src/direct/transport.rs), in snake case.
_LEG_FAULT_STAGES = ("rendezvous", "dial", "open", "connect", "tls", "health", "handover", "revert")
_LEG_FAULT_CODES = (
    "timeout", "refused", "unreachable", "denied", "status", "closed_by_page", "closed_by_peer",
    "lost_race", "proxy_auth", "expired", "other", "invalid_offer", "no_permitted_path",
    "listener_closed", "superseded", "not_ready", "connection_ended", "invalid_head",
    # The instance itself answered that it has nothing to dial, by the family
    # of the reason it gave.
    "not_ready_certificate", "not_ready_owner_required", "not_ready_not_running", "not_ready_permission",
    "not_ready_transport", "not_ready_disabled", "not_ready_no_address", "not_ready_other",
    # What `no_permitted_path` used to cover, told apart: the connection had
    # no selected path at all, or its selected path's address was one the
    # offer does not permit, by the class of that address (`AddressClass` in
    # desktop/src-tauri/src/direct/path.rs). A class, never an address.
    "path_unselected",
    "path_refused_relay", "path_refused_private", "path_refused_cgnat", "path_refused_ula",
    "path_refused_linklocal", "path_refused_loopback", "path_refused_public", "path_refused_global",
    "path_refused_nat64", "path_refused_mapped", "path_refused_other",
)
_LEG_FAULT_PATHS = ("lan", "punched", "relay", "none")


def log_leg_faults(faults: Any) -> None:
    """Log a desktop client's last failed direct legs and strict-mode reverts.

    ``leg_faults`` is at most five entries, each with exactly ``stage``,
    ``code`` and ``path`` (one of the fixed words above), ``strict`` (a
    Boolean: the leg ran with only the direct path and the relay allowed),
    ``ms`` (how long the stage ran) and ``count`` (how many equal entries in a
    row this one stands for). A malformed, empty or over-five batch is ignored
    in full. Like ``listener_faults`` it changes neither the answer nor the
    admission, and nothing of it is kept.
    """
    if not isinstance(faults, list) or not 0 < len(faults) <= 5:
        return
    for fault in faults:
        if (
            not isinstance(fault, dict)
            or fault.keys() != {"stage", "code", "path", "strict", "ms", "count"}
            or not isinstance(fault["stage"], str) or fault["stage"] not in _LEG_FAULT_STAGES
            or not isinstance(fault["code"], str) or fault["code"] not in _LEG_FAULT_CODES
            or not isinstance(fault["path"], str) or fault["path"] not in _LEG_FAULT_PATHS
            or type(fault["strict"]) is not bool
            or type(fault["ms"]) is not int
            or not 0 <= fault["ms"] < 2**31
            or type(fault["count"]) is not int
            or not 1 <= fault["count"] < 2**31
        ):
            return
    for fault in faults:
        logger.info(
            "direct rendezvous leg_fault stage=%s code=%s path=%s strict=%s ms=%d count=%d",
            fault["stage"], fault["code"], fault["path"], "yes" if fault["strict"] else "no",
            fault["ms"], fault["count"],
        )


# What a client may say of how its page's connections were carried, per minute
# and per direct path present. Fixed words and bounded integers only.
_PATH_USE_CLIENTS = ("ios", "desktop")
_PATH_USE_COUNTS = (
    # Connections each leg carried.
    "direct", "tunnel",
    # The race, and why there was none.
    "raced", "direct_won", "tunnel_won", "no_direct", "sticky", "strict", "tunnel_only",
    "direct_failed", "direct_timed_out",
    # Hand-overs, and links withdrawn.
    "handover_asked", "handover_done", "handover_refused", "retired",
)
# Optional page-load and live-stream reconnect counts (iOS diagnostics).
# Kept optional so desktop and older iOS builds pass unchanged, and quiet
# minutes omit zero fields. Unknown fields still drop the batch.
_PATH_USE_PAGE_COUNTS = (
    "page_loads", "load_fg", "load_bg",
    "load_first_fg", "load_first_bg",
    "load_process_ended_fg", "load_process_ended_bg",
    "load_cut_while_loading_fg", "load_cut_while_loading_bg",
    "load_stale_replacement_fg", "load_stale_replacement_bg",
    "load_return_fg", "load_return_bg",
    "load_user_fg", "load_user_bg",
    "load_other_fg", "load_other_bg",
    "page_upgrade_reload", "page_login_redirect", "page_error_reload",
    "stream_reconnects",
    "stream_link_ended", "stream_error", "stream_liveness", "stream_other",
)
# The winner's median time to ready, in milliseconds. A loser is cancelled
# when the other wins, so its own time, and a margin, are not known.
_PATH_USE_MILLISECONDS = ("direct_ms", "tunnel_ms")
_PATH_USE_HANDOVER_RULES = ("none", "not_usable", "other_documents", "relay_path", "spacing", "cap", "fruitless")
# Why most links of the minute were withdrawn: a client's own rule, or the
# desktop transport's code for it.
_PATH_USE_RETIRED_RULES = (
    "none", "path_monitor", "lease", "revocation", "strict_revert", "idle", "background", "network_change",
) + _LEG_FAULT_CODES
_APP_BUILD = re.compile(r"[\x20-\x7e]{1,32}")
_PATH_USE_KEYS = frozenset(
    ("client", "age_min", "path", "handover_rule", "retired_rule") + _PATH_USE_COUNTS + _PATH_USE_MILLISECONDS
)
_PATH_USE_OPTIONAL_KEYS = frozenset(("app",) + _PATH_USE_PAGE_COUNTS)


def log_path_use(entries: Any) -> None:
    """Log a client's per-minute account of which leg carried its page's connections.

    ``path_use`` is at most ten entries, one for a minute and a direct path
    present in it (``path``: none, lan, punched or relay). Each has exactly:
    ``client`` (ios or desktop); ``age_min`` (minutes before the report);
    ``path``; the counts and milliseconds named above; ``handover_rule`` (the
    rule that refused most hand-overs, or none) and ``retired_rule`` (why most
    links were withdrawn, or none). Optional ``app`` is a self-reported build,
    1–32 printable ASCII bytes; optional ``_PATH_USE_PAGE_COUNTS`` carry
    bounded integer page-load and live-stream reconnect counts. A malformed,
    empty or over-ten batch is ignored in full. It changes neither the answer
    nor the admission, and nothing of it is kept. The unit is a connection the
    page opened through the client's own listener, not a request: what never
    reached that listener is not in it (see ``direct_path_use`` for the
    instance's own count of requests).
    """
    if not isinstance(entries, list) or not 0 < len(entries) <= 10:
        return
    for entry in entries:
        if not isinstance(entry, dict) or entry.keys() - _PATH_USE_OPTIONAL_KEYS != _PATH_USE_KEYS:
            return
        if "app" in entry and (not isinstance(entry["app"], str) or not _APP_BUILD.fullmatch(entry["app"])):
            return
        for key, words in (
            ("client", _PATH_USE_CLIENTS), ("path", _LEG_FAULT_PATHS),
            ("handover_rule", _PATH_USE_HANDOVER_RULES), ("retired_rule", _PATH_USE_RETIRED_RULES),
        ):
            if not isinstance(entry[key], str) or entry[key] not in words:
                return
        if type(entry["age_min"]) is not int or not 0 <= entry["age_min"] <= 1440:
            return
        for key in _PATH_USE_COUNTS + _PATH_USE_MILLISECONDS:
            if type(entry[key]) is not int or not 0 <= entry[key] < 2**31:
                return
        for key in _PATH_USE_PAGE_COUNTS:
            if key in entry and (type(entry[key]) is not int or not 0 <= entry[key] < 2**31):
                return
    for entry in entries:
        page_suffix = "".join(f" {key}={entry[key]}" for key in _PATH_USE_PAGE_COUNTS if key in entry)
        logger.info(
            "direct rendezvous path_use client=%s age_min=%d path=%s"
            " direct=%d tunnel=%d raced=%d direct_won=%d tunnel_won=%d direct_ms=%d tunnel_ms=%d"
            " no_direct=%d sticky=%d strict=%d tunnel_only=%d direct_failed=%d direct_timed_out=%d"
            " handover_asked=%d handover_done=%d handover_refused=%d handover_rule=%s"
            " retired=%d retired_rule=%s%s%s",
            entry["client"], entry["age_min"], entry["path"],
            entry["direct"], entry["tunnel"], entry["raced"], entry["direct_won"], entry["tunnel_won"],
            entry["direct_ms"], entry["tunnel_ms"],
            entry["no_direct"], entry["sticky"], entry["strict"], entry["tunnel_only"],
            entry["direct_failed"], entry["direct_timed_out"],
            entry["handover_asked"], entry["handover_done"], entry["handover_refused"], entry["handover_rule"],
            entry["retired"], entry["retired_rule"],
            " app=" + quote(entry["app"], safe="+") if "app" in entry else "",
            page_suffix,
        )


_RETURN_LIMIT = 8
_RETURN_MS = (
    "off_ms", "bind_ms", "on_ms", "select_ms", "usable_ms", "pref_ms", "release_ms", "connect_ms", "first_ms", "end_ms",
)
_RETURN_WORDS = {
    "bg": ("off", "kept", "reopened"),
    "reason": ("bind", "pref", "negative", "deadline", "stale", "none"),
    "backend": ("public", "direct", "none"),
    "result": ("direct", "other_only", "idle", "unknown"),
}
# Optional: what kept a path that had become usable from being preferred at
# that moment. A row without it, or with another word, is logged without it.
_RETURN_LACKS = ("probation", "account", "listener", "route", "other")


def _return_fields(row: Any) -> dict[str, int | str] | None:
    if not isinstance(row, dict) or row.get("client", "ios") != "ios":
        return None
    age, old = row.get("age_s"), row.get("old_public")
    if type(age) is not int or type(old) is not int or old not in (-1, 0, 1):
        return None
    fields: dict[str, int | str] = {"age_s": max(0, min(age, 86400)), "old_public": old}
    for key, allowed in _RETURN_WORDS.items():
        word = row.get(key)
        if not isinstance(word, str) or word not in allowed:
            return None
        fields[key] = word
    for key in _RETURN_MS:
        value = row.get(key)
        if type(value) is not int:
            return None
        fields[key] = max(-1, min(value, 600000))
    app = row.get("app")
    fields["app"] = app if isinstance(app, str) and re.fullmatch(r"[0-9.]{1,32}", app) else "unknown"
    lack = row.get("lack")
    fields["lack"] = f" lack={lack}" if isinstance(lack, str) and lack in _RETURN_LACKS else ""
    return fields


def log_returns(entries: Any) -> None:
    """Inspect only the newest eight slots, independently of each other and path_use."""
    if not isinstance(entries, list):
        logger.info("direct return dropped=1")
        return
    recent = entries[-_RETURN_LIMIT:]
    dropped = len(entries) - len(recent)
    for row in recent:
        fields = _return_fields(row)
        if fields is None:
            dropped += 1
            continue
        logger.info(
            "direct return age_s=%(age_s)d bg=%(bg)s off_ms=%(off_ms)d bind_ms=%(bind_ms)d on_ms=%(on_ms)d"
            " select_ms=%(select_ms)d usable_ms=%(usable_ms)d pref_ms=%(pref_ms)d release_ms=%(release_ms)d"
            " reason=%(reason)s old_public=%(old_public)d connect_ms=%(connect_ms)d backend=%(backend)s"
            " first_ms=%(first_ms)d end_ms=%(end_ms)d result=%(result)s app=%(app)s client=ios%(lack)s",
            fields,
        )
    if dropped:
        logger.info("direct return dropped=%d", min(dropped, 99))


_TURN_CARD_LIMIT = 8
_TURN_CARD_MS = ("lookup_ms", "running_ms")
_TURN_CARD_WORDS = {
    "outcome": (
        "would_start",
        "started",
        "create_failed",
        "already_starting",
        "setting_off",
        "system_off",
        "not_active",
        "not_running",
        "other_instance",
        "not_confirmed",
        "no_turn",
        "already_shown",
        "no_push_registration",
    ),
    "lookup": (
        "none",
        "pending",
        "ok",
        "no_active_turn",
        "refused",
        "no_answer",
        "bad_answer",
    ),
}


def _turn_card_fields(row: Any) -> dict[str, int | str] | None:
    if not isinstance(row, dict) or row.get("client", "ios") != "ios":
        return None
    age = row.get("age_s")
    if type(age) is not int:
        return None
    fields: dict[str, int | str] = {"age_s": max(0, min(age, 86400))}
    for key, allowed in _TURN_CARD_WORDS.items():
        word = row.get(key)
        if not isinstance(word, str) or word not in allowed:
            return None
        fields[key] = word
    for key in _TURN_CARD_MS:
        value = row.get(key)
        if type(value) is not int:
            return None
        fields[key] = max(-1, min(value, 600000))
    app = row.get("app")
    fields["app"] = app if isinstance(app, str) and re.fullmatch(r"[0-9.]{1,32}", app) else "unknown"
    return fields


def log_turn_card(entries: Any) -> None:
    """Inspect only the newest eight slots, independently of each other and sibling reports."""
    if not isinstance(entries, list):
        logger.info("turn card dropped=1")
        return
    recent = entries[-_TURN_CARD_LIMIT:]
    dropped = len(entries) - len(recent)
    for row in recent:
        fields = _turn_card_fields(row)
        if fields is None:
            dropped += 1
            continue
        logger.info(
            "turn card age_s=%(age_s)d outcome=%(outcome)s lookup=%(lookup)s"
            " lookup_ms=%(lookup_ms)d running_ms=%(running_ms)d app=%(app)s client=ios",
            fields,
        )
    if dropped:
        logger.info("turn card dropped=%d", min(dropped, 99))


_PUBLIC_FAULT_CAUSES = (
    "address_benchmark", "address_private", "address_other", "dns_failed",
    "connect_timeout", "connect_refused", "connect_other",
)
_ROUTE_FALLBACK_REASONS = ("open_failed", "open_timed_out", "retry")


def _log_counts(entries: Any, name: str, key: str, allowed: tuple[str, ...], *, unique: bool) -> None:
    if not isinstance(entries, list) or not 1 <= len(entries) <= 5:
        return
    seen: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict) or entry.keys() != {key, "count"}:
            return
        word, count = entry[key], entry["count"]
        if not isinstance(word, str) or word not in allowed or type(count) is not int or not 1 <= count < 2**31:
            return
        if unique and word in seen:
            return
        seen.add(word)
    for entry in entries:
        logger.info("direct rendezvous %s %s=%s count=%d", name, key, entry[key], entry["count"])


def log_public_faults(entries: Any) -> None:
    _log_counts(entries, "public_fault", "cause", _PUBLIC_FAULT_CAUSES, unique=True)


def log_route_fallbacks(entries: Any) -> None:
    _log_counts(entries, "route_fallback", "reason", _ROUTE_FALLBACK_REASONS, unique=False)


# Why a dial of the iPhone App ended without a link, by one fixed word each,
# and whether it dialled what it remembered or what an answer had just named.
_DIAL_FAULT_WORDS = (
    "no_answer",    # nothing came back from any address or relay in time
    "refused",      # the instance closed the connection: this key is not admitted
    "no_200",       # connected, and the probe's CONNECT got no 200
    "bind",         # the App could not open its own endpoint
    "key_changed",  # dialled from memory, and the next answer named another endpoint key
    "wrong_peer",   # something else answered under that address
    "given_up",     # the App withdrew the dial itself (left, another selection, a newer answer)
    "other",
)
_DIAL_FAULT_SOURCES = ("memory", "answer")


def _log_fault_counts(entries: Any, key: str, words: tuple[str, ...], values: tuple[str, ...], line: str) -> None:
    """Log one batch of the App's fault counts, or nothing.

    A batch is 1 to 8 rows of exactly ``word``, ``key`` and ``count``; a pair
    of word and ``key`` value may appear once. No address, key or time. A
    malformed batch is ignored in full and changes nothing else.
    """
    if not isinstance(entries, list) or not 1 <= len(entries) <= 8:
        return
    seen: set[tuple[str, str]] = set()
    for row in entries:
        if not isinstance(row, dict) or row.keys() != {"word", key, "count"}:
            return
        word, value, count = row["word"], row[key], row["count"]
        if (not isinstance(word, str) or word not in words
                or not isinstance(value, str) or value not in values
                or type(count) is not int or not 1 <= count < 2**31 or (word, value) in seen):
            return
        seen.add((word, value))
    for row in entries:
        logger.info(line, row["word"], row[key], row["count"])


def log_dial_faults(entries: Any) -> None:
    """Log the App's count of dials that ended without a link, by word and source (``from``)."""
    _log_fault_counts(entries, "from", _DIAL_FAULT_WORDS, _DIAL_FAULT_SOURCES,
                      "direct rendezvous dial_fault word=%s from=%s count=%d client=ios")


# Why a rendezvous request of the iPhone App ended without an accepted answer,
# by one fixed word each, and what stood at that moment: which wait follows on
# the phone depends on both.
_REQUEST_FAULT_WORDS = (
    "page_not_ready",  # the page was not there to ask through: nothing was asked
    "refused_401",     # the instance asked for a sign-in
    "refused_403",
    "refused",         # any other answer that was not 200
    "controlled",      # a service worker controlled the page
    "failed",          # the network, the page's deadline, a redirect, an answer too large
    "timed_out",       # the App's own bound passed
    "cancelled",       # broken off: the App left, or another request replaced it
    "stale",
    "rejected",        # an answer came and the App did not accept it
    "other",
)
_REQUEST_FAULT_STANDING = ("path", "dial", "none")


def log_request_faults(entries: Any) -> None:
    """Log the App's count of rendezvous requests that ended without an accepted answer, by word and what stood (``with``)."""
    _log_fault_counts(entries, "with", _REQUEST_FAULT_WORDS, _REQUEST_FAULT_STANDING,
                      "direct rendezvous request_fault word=%s with=%s count=%d client=ios")


_MEMORY_RETURN_MS = ("asked_ms", "answered_ms", "dialled_ms", "carried_ms")
# `ahead`: the path began to carry reads before the yes of that stay had come.
_MEMORY_RETURN_WORDS = ("yes", "answer", "ahead")


def log_memory_returns(entries: Any) -> None:
    """Log what the iPhone App's returns on a path from memory consisted of.

    ``memory_returns`` is 1 to 8 rows of exactly ``asked_ms``, ``answered_ms``,
    ``dialled_ms``, ``carried_ms`` and ``word``: milliseconds from the dial to
    the public name's question asked and answered, the dial through and the
    first carrying (-1 where that did not happen), and on whose word the path
    began to carry. Numbers and one fixed word; no address, key or time of
    day. A malformed batch is ignored in full and changes nothing else.
    """
    if not isinstance(entries, list) or not 1 <= len(entries) <= 8:
        return
    for row in entries:
        if not isinstance(row, dict) or row.keys() != {*_MEMORY_RETURN_MS, "word"}:
            return
        if (not isinstance(row["word"], str) or row["word"] not in _MEMORY_RETURN_WORDS
                or any(type(row[key]) is not int or not -1 <= row[key] <= 600000 for key in _MEMORY_RETURN_MS)):
            return
    for row in entries:
        logger.info(
            "direct rendezvous return_from_memory asked_ms=%(asked_ms)d answered_ms=%(answered_ms)d"
            " dialled_ms=%(dialled_ms)d carried_ms=%(carried_ms)d word=%(word)s client=ios", row,
        )


def log_path_guard(entries: Any) -> None:
    """A separate optional batch: never invalidate a legacy path_use report."""
    if not isinstance(entries, list) or not 1 <= len(entries) <= 10:
        return
    for row in entries:
        if not isinstance(row, dict) or row.keys() != {"client", "age_min", "path", "guard_level_s", "guard_rose", "held"}:
            return
        level, rose = row["guard_level_s"], row["guard_rose"]
        if (row["client"] not in _PATH_USE_CLIENTS or row["path"] not in _LEG_FAULT_PATHS
                or type(level) is not int or level not in (0, 30, 600)
                or rose not in ("none", "adopted", "probation") or (level == 0) != (rose == "none")):
            return
        if type(row["age_min"]) is not int or not 0 <= row["age_min"] <= 1440:
            return
        if type(row["held"]) is not int or not 0 <= row["held"] < 2**31:
            return
    for row in entries:
        logger.info(
            "direct rendezvous path_guard client=%s age_min=%d path=%s guard_level_s=%d guard_rose=%s held=%d",
            row["client"], row["age_min"], row["path"], row["guard_level_s"], row["guard_rose"], row["held"],
        )


def log_handovers(entries: Any) -> None:
    """Log the client's bounded per-ask observations without changing rendezvous state."""
    if not isinstance(entries, list) or not 1 <= len(entries) <= 8:
        return
    for entry in entries:
        if not isinstance(entry, dict) or entry.keys() != {"age_s", "ms", "refused", "other", "closed", "kept", "path"}:
            return
        if (entry["refused"] not in ("none", "not_usable", "other_documents")
                or entry["other"] not in ("none", "voice", "child", "runtime", "unloaded", "unknown")
                or (entry["refused"] == "other_documents") != (entry["other"] != "none")
                or entry["path"] not in _LEG_FAULT_PATHS):
            return
        for key, maximum in (("age_s", 86400), ("ms", 2**31 - 1), ("closed", 2**31 - 1), ("kept", 2**31 - 1)):
            if type(entry[key]) is not int or not 0 <= entry[key] <= maximum:
                return
    for entry in entries:
        logger.info(
            "direct rendezvous handover age_s=%d ms=%d refused=%s other=%s closed=%d kept=%d path=%s",
            entry["age_s"], entry["ms"], entry["refused"], entry["other"], entry["closed"], entry["kept"], entry["path"],
        )


def log_startup(entries: Any) -> None:
    """One bounded observation per restored cold start with both measurements."""
    if not isinstance(entries, list) or not 1 <= len(entries) <= 5:
        return
    for entry in entries:
        if not isinstance(entry, dict) or entry.keys() != {"bind_ms", "visible_ms", "late", "visible"}:
            return
        if type(entry["late"]) is not bool or entry["visible"] not in ("cached", "live"):
            return
        for key in ("bind_ms", "visible_ms"):
            if type(entry[key]) is not int or not 0 <= entry[key] < 2**31:
                return
    for entry in entries:
        logger.info("direct rendezvous startup bind_ms=%d visible_ms=%d late=%s visible=%s",
                    entry["bind_ms"], entry["visible_ms"], "yes" if entry["late"] else "no", entry["visible"])


def log_slow_store_removals(durations: Any) -> None:
    """Log how long the iPhone App's slow WebKit store removals took.

    ``slow_store_removals_ms`` is at most five non-negative integers, in
    milliseconds. Anything else is ignored in full and changes nothing.
    """
    if not isinstance(durations, list) or not 0 < len(durations) <= 5:
        return
    if any(type(value) is not int or not 0 <= value < 2**31 for value in durations):
        return
    for value in durations:
        logger.info("direct rendezvous slow_store_removal ms=%d", value)


_CONFIRM_LABEL = b"avibe-direct-confirm/1\x00"
_SIGN_IN_LABEL = b"avibe-direct-sign-in/1\x00"


def confirm_proof(nonce: bytes, endpoint_id: str) -> str:
    """What a client that remembers ``endpoint_id`` sends to ask whether it is still published."""
    return hashlib.sha256(_CONFIRM_LABEL + nonce + bytes.fromhex(endpoint_id)).hexdigest()


def sign_in_tag(session: tuple[str, str]) -> str:
    """An opaque name for one sign-in, for the client that holds it to tell two apart.

    A client that remembers an endpoint forgets it when another sign-in names
    its key. The tag is a hash of the pairing binding and the session's ID,
    never either of them.
    """
    binding, session_id = session
    return hashlib.sha256(_SIGN_IN_LABEL + binding.encode() + b"\x00" + session_id.encode()).hexdigest()[:32]


def is_endpoint_id(value: Any) -> bool:
    return isinstance(value, str) and _ENDPOINT_ID_RE.fullmatch(value) is not None


def classify_address(value: str) -> dict[str, str] | None:
    """Return the candidate a client may be told about, or None to withhold it.

    ``lan`` is a private IPv4 or unique-local IPv6 address: reachable only from
    the same network. ``ipv6`` is a global IPv6 address: reachable from anywhere
    the path allows. Loopback, link-local, unspecified, multicast, shared
    (CGNAT), documentation, and public IPv4 addresses are withheld; nothing in
    this phase can make a path to them work.
    """

    match = _SOCKET_ADDRESS_RE.fullmatch(value or "")
    if match is None:
        return None
    port = int(match["port"])
    if not 1 <= port <= 65535:
        return None
    try:
        address = ipaddress.ip_address(match["v6"] or match["v4"])
    except ValueError:
        return None
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is not None:
            return None
        if address in _UNIQUE_LOCAL_V6:
            kind = "lan"
        elif address.is_global and not address.is_multicast:
            kind = "ipv6"
        else:
            return None
        return {"kind": kind, "address": f"[{address.compressed}]:{port}"}
    if any(address in network for network in _LAN_NETWORKS_V4):
        return {"kind": "lan", "address": f"{address}:{port}"}
    return None


@dataclass(frozen=True)
class DirectEndpoint:
    """What the transport publishes about its endpoint: public information only."""

    endpoint_id: str
    # Socket addresses the endpoint is bound to, as "ip:port" or "[ip]:port".
    addresses: tuple[str, ...]
    # Set only for a connected relay selected by this generation's supervisor.
    relay_origin: str | None = None
    relay_policy: str | None = None


PUBLIC_TRIAL = "public-trial-v1"
PUBLIC_TRIAL_RELAYS = frozenset(f"https://{region}-1.relay.n0.iroh.link./" for region in ("use1", "usw1", "euc1", "aps1"))

AdmissionListener = Callable[[str, int, int], None]
# A route's template as the code declares it (``/api/sessions/{session_id}/read``), or one fixed word.
_ROUTE_NAME = re.compile(r"[A-Za-z0-9_/{}.:\-]{1,120}")
# The App's own request, made from inside its WebView: the page's hold does not hold it.
RENDEZVOUS_ROUTE = "/api/direct/rendezvous"


def log_first_write_answer(named: str, status: Any, after_ms: int) -> None:
    """One line for how the instance answered a link's first write: the status and nothing of the answer."""
    code = status if type(status) is int and 100 <= status <= 599 else 0
    logger.info("direct first_write answered status=%d after_ms=%d%s", code, max(0, min(after_ms, 600000)), named)
# V2 observers refresh unchanged paths at least every five seconds.
_PATH_MAX_AGE = 10.0


@dataclass
class _Admission:
    subject: str
    until: int
    session: tuple[str, str] | None  # (pairing binding, authenticated browser session)
    epoch: int  # zero disables attribution, not transport admission
    client: str  # coarse kind only; never part of admission identity
    connections: dict[int, tuple[float, dict | None]] = field(default_factory=dict)


@dataclass
class _Lasting:
    """A client key the instance keeps admitted for as long as its session counts.

    The App keeps one transport key and asks for this (``lasting`` in its
    request). It is given only once that key has itself carried a request of
    the same signed session through the direct ingress (``carried``): a page
    that names a key of its choosing gets the ordinary 300 seconds and no more.
    Nothing here is a credential, and nothing is kept on disk: it ends with the
    session, with the instance endpoint key, and with the process.
    """

    subject: str
    session: tuple[str, str]  # (pairing binding, authenticated browser session)
    # The session identity of the last request that named the key: what the
    # renewal asks the session check about. Never renewed by the renewal itself.
    identity: Mapping[str, Any]
    # A number no other identity of this process ever had: given when the
    # entry is made and again whenever ``identity`` is replaced. A verdict
    # names the one it was asked about, so one about an older identity (a
    # cookie since renewed) or about an entry of an endpoint since withdrawn
    # (the same phone and session, proved anew) is told from one about this.
    revision: int = 0


def key_limited_ttl(retire_at: float | None, ttl: int) -> int:
    """Whole seconds safe to offer on this process's suspend-inclusive clock."""
    return ttl if retire_at is None else max(0, min(ttl, int(retire_at - suspend_elapsed())))


@dataclass
class _PeerHistory:
    offered: int | None = None
    closed: int | None = None
    yes: int | None = None
    forgotten_links: int = 0
    # What this key, and no other, was last told: the generation a ready answer named, and
    # when an answer last named one it had not been told before. A client that is told a new
    # generation lets its link go and dials what it was told.
    generation: str | None = None
    told_new: int | None = None
    # When its newest link opened, and the word that link had when it closed.
    opened: int | None = None
    closed_word: tuple[str, int] | None = None


@dataclass
class _Link:
    opened: int
    kind: str
    asked_ms: int
    word: tuple[str, int] | None
    written: bool = False
    told: str = "none"


class _FirstWrites:
    """Web-process observations only, under the rendezvous lock. Times are monotonic ns."""

    def __init__(self) -> None:
        self.history: OrderedDict[str, _PeerHistory] = OrderedDict()
        self.links: OrderedDict[tuple[str, int], _Link] = OrderedDict()
        self.last_lost_offer: int | None = None

    def peer(self, peer: str) -> _PeerHistory:
        history = self.history.setdefault(peer, _PeerHistory())
        self.history.move_to_end(peer)
        if len(self.history) > _MAX_ADMISSIONS:
            _, lost = self.history.popitem(last=False)
            if lost.offered is not None:
                self.last_lost_offer = max(self.last_lost_offer or 0, lost.offered)
        return history

    def path(self, peer: str, ordinal: int, phase: str, client: str | None = "ios") -> None:
        key = (peer, ordinal)
        if phase == "close":
            history = self.peer(peer)
            closing = self.links.pop(key, None)
            if closing is None and history.forgotten_links:
                history.forgotten_links -= 1
            history.closed, history.yes = monotonic_ns(), None
            history.closed_word = closing.word if closing is not None else None
        elif phase == "open" and key not in self.links:
            history = self.peer(peer)
            now = monotonic_ns()
            # Without a previous close, use the ordinary offer lifetime. Never
            # turn an evicted, possibly recent offer into evidence of memory.
            since = history.closed if history.closed is not None else now - RENDEZVOUS_TTL_SECONDS * 1_000_000_000
            offered = history.offered
            kind = "asked" if offered is not None and offered >= since else "memory"
            if offered is None and self.last_lost_offer is not None and self.last_lost_offer >= since:
                kind = "unknown"
            if kind == "memory" and client != "ios":
                # Only the iPhone App dials what it remembers. The desktop app has no memory:
                # its link was asked for, also where the answer came before its last link
                # closed (it asks over the old link, lets it go and dials what it was told).
                # Where the admission's kind is not known, the line calls the link neither.
                kind = "asked" if client == "desktop" else "unknown"
            # What this key was told since its previous link opened, before this opening:
            # a generation it had not been told before (`new`), only the one it knew (`same`),
            # or nothing (`none`). Told a new one, the client let that link go and dialled the
            # answer: this link was asked for, whichever of the answer and the close came first,
            # and the stay's word, given while the old link stood, is this link's too. An answer
            # that repeats what the key knew changes nothing: a return inside the answer's
            # lifetime stays a link from memory.
            # Nothing is dialled under an answer that has run out: an older one says nothing here.
            told_since = max(history.opened if history.opened is not None else since,
                             now - RENDEZVOUS_TTL_SECONDS * 1_000_000_000)
            told = "none"
            if offered is not None and offered >= told_since:
                told = "new" if history.told_new is not None and history.told_new >= told_since else "same"
            word = ("yes", history.yes) if history.yes is not None else None
            if told == "new" and kind == "memory":
                kind = "asked"
                if word is None:
                    word = history.closed_word
            history.opened, history.closed_word = now, None
            asked_ms = -1 if offered is None else (now - offered) // 1_000_000
            self.links[key] = _Link(now, kind, asked_ms, word, told=told)
            if len(self.links) > 64:  # sidecar connection limit
                (old_peer, _), _ = self.links.popitem(last=False)
                self.peer(old_peer).forgotten_links += 1

    def clear_paths(self) -> None:
        self.links.clear()
        for history in self.history.values():
            history.closed = history.yes = None
            history.forgotten_links = 0

    def offered(self, peer: str, *, direct_ingress: bool, generation: str | None = None) -> None:
        now = monotonic_ns()
        history = self.peer(peer)
        history.offered = now
        if generation is not None and generation != history.generation:
            # New to this key only where it is known what the key was told before: its first
            # answer here (a fresh process, a history that was dropped) proves no change.
            if history.generation is not None:
                history.told_new = now
            history.generation = generation
        if not direct_ingress:
            for (owner, _), link in self.links.items():
                if owner == peer and link.word is None:
                    link.word = ("answer", now)

    def confirmed(self) -> None:
        now = monotonic_ns()
        for history in self.history.values():
            if history.closed is not None and history.yes is None:
                history.yes = now
        for link in self.links.values():
            if link.word is None:
                link.word = ("yes", now)

    def take(self, peer: str) -> tuple[str, int, int, str, int, str, str] | None:
        # The stream names a peer, not an ordinal. Consume all candidates
        # together so no later write can be mistaken for their first.
        links = [link for (owner, _), link in self.links.items() if owner == peer]
        if not links or all(link.written for link in links):
            return None
        for link in links:
            link.written = True
        history = self.history.get(peer)
        if len(links) != 1 or (history and history.forgotten_links) or links[0].kind == "unknown":
            return "unknown", -1, -1, "none", -1, "na", "none"
        link = links[0]
        now = monotonic_ns()
        word, at = link.word or ("none", None)
        word_ms = -1 if at is None else (now - at) // 1_000_000
        before = "na" if link.kind == "asked" else "yes" if at is None else "no"
        return link.kind, (now - link.opened) // 1_000_000, link.asked_ms, word, word_ms, before, link.told


class DirectRendezvous:
    """The published endpoint and the client endpoints admitted to dial it.

    The transport calls :meth:`publish` whenever its endpoint or addresses
    change and :meth:`is_admitted` when a peer connects. The Web UI calls
    :meth:`offer` for an authenticated remote session.
    """

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self._lock = threading.RLock()
        self._publisher: object | None = None
        self._statement: tuple[Statement, dict[str, str]] | None = None
        # Key by authenticated caller, never by its freely replaceable endpoint key.
        self._log_callers: OrderedDict[str, tuple[tuple, float, int]] = OrderedDict()
        # Distinguishes this process's generations from any earlier process's.
        self._boot = secrets.token_hex(8)
        self._revision = 0
        self._last_dial: tuple | None = None
        self._next_epoch = 1
        self._endpoint: DirectEndpoint | None = None
        self._retire_at: float | None = None
        self._candidates: tuple[dict[str, str], ...] = ()
        self._unavailable_reason = "not_running"
        self._first_writes = _FirstWrites()
        # client endpoint ID -> (subject, admitted_until), oldest first.
        self._admissions: dict[str, _Admission] = {}
        # client endpoint ID -> the session that keeps it admitted, oldest first.
        self._lasting: dict[str, _Lasting] = {}
        # Requests for a lasting admission whose key has not carried its session yet.
        self._asked: dict[str, _Lasting] = {}
        self._lasting_allowed = True
        self._lasting_revision = 0
        self._admission_listener: AdmissionListener | None = None

    def claim_publisher(self) -> object:
        """Transfer publication to one lifecycle, atomically with offer and cleanup."""
        with self._lock:
            self.publish(None, reason="not_running", publisher=self._publisher)
            self._admission_listener = None
            self._publisher = object()
            return self._publisher

    def set_admission_listener(self, listener: AdmissionListener | None, *, publisher: object | None = None) -> None:
        """Set the optional non-blocking hook for admission notices.

        The hook is called after the in-memory admission change and before
        :meth:`offer` returns. It receives an endpoint ID and a TTL in seconds;
        a zero TTL means the admission was dropped early. The listener is
        intentionally not replayed when installed, so a new sidecar starts
        with an empty set.
        """

        with self._lock:
            if publisher is self._publisher:
                self._admission_listener = listener

    def publish(self, endpoint: DirectEndpoint | None, *, reason: str = "not_running", retire_at: float | None = None,
                publisher: object | None = None) -> None:
        """Replace the published endpoint; ``None`` withdraws it for ``reason``.

        Only ready offers advance the generation. Withdrawal, rekeying or a
        policy change also ends every admission, even between offers.
        """

        candidates: tuple[dict[str, str], ...] = ()
        if endpoint is not None:
            if not is_endpoint_id(endpoint.endpoint_id):
                raise ValueError("endpoint_id must be 64 lowercase hex characters")
            seen: dict[str, dict[str, str]] = {}
            for address in endpoint.addresses:
                candidate = classify_address(address)
                if candidate is not None:
                    seen.setdefault(candidate["address"], candidate)
            # One canonical order, so the order a transport happens to list
            # its sockets in is not a change of address set.
            ordered = sorted(seen.values(), key=lambda item: (_KIND_ORDER[item["kind"]], item["address"]))
            candidates = tuple(ordered[:_MAX_ADDRESSES])
        with self._lock:
            if publisher is not self._publisher:
                return
            previous_id = self._endpoint.endpoint_id if self._endpoint is not None else None
            current_id = endpoint.endpoint_id if endpoint is not None else None
            previous_policy = self._endpoint.relay_policy if self._endpoint else None
            current_policy = endpoint.relay_policy if endpoint else None
            if current_policy not in (None, PUBLIC_TRIAL) or (endpoint and endpoint.relay_origin is not None and (current_policy != PUBLIC_TRIAL or endpoint.relay_origin not in PUBLIC_TRIAL_RELAYS)):
                raise ValueError("invalid relay publication")
            if previous_id != current_id or previous_policy != current_policy:
                self._statement = None
                if self._admission_listener:
                    for key in self._admissions:
                        self._admission_listener(key, 0, 0)
                self._admissions.clear()
                self._first_writes = _FirstWrites()
                self._lasting.clear()
                self._asked.clear()
                # Never renew a route across a break in admission authority.
                self._last_dial = None
            self._endpoint = endpoint
            self._retire_at = retire_at if endpoint is not None else None
            self._candidates = candidates
            self._unavailable_reason = reason

    def set_retirement(self, retire_at: float | None, *, publisher: object | None = None) -> None:
        """Move the published endpoint's retirement; ``None`` lifts it. No admission changes."""
        with self._lock:
            if publisher is self._publisher and self._endpoint is not None:
                self._retire_at = retire_at

    def offer(
        self,
        *,
        instance_id: str,
        hostname: str,
        subject: str,
        client_endpoint_id: str,
        is_owner: bool = False,
        session: tuple[str, str] | None = None,
        session_kind: str | None = None,
        lasting: Mapping[str, Any] | None = None,
        direct_ingress: bool = False,
    ) -> dict[str, Any]:
        """Describe the endpoint to one authenticated session and admit its client.

        ``lasting`` is the caller's session identity when its request asked for
        a lasting admission, else ``None``.
        """

        now = int(self._clock())
        base = {"version": RENDEZVOUS_VERSION, "instance_id": instance_id, "hostname": hostname}
        with self._lock:
            response = self._offer_locked(base, now, subject, client_endpoint_id, is_owner, session, session_kind)
            if response["status"] == "ready":
                with suppress(Exception):  # Observations must not cost a ready answer.
                    self._first_writes.offered(
                        client_endpoint_id, direct_ingress=direct_ingress, generation=response.get("generation"))
                if self._statement and self._statement[0].instance_id == instance_id:
                    if statement := self.home_statement():
                        response['home_statement'] = statement
                if self._name_lasting(client_endpoint_id, subject, session, session_kind, lasting):
                    response["client"]["lasting"] = True
            summary = self._log_summary(response, self._generation)
            tick = time.monotonic()
            previous = self._log_callers.pop(subject, None)
            suppressed = previous[2] if previous else 0
            emit = previous is None or previous[0] != summary or tick - previous[1] >= 60
            self._log_callers[subject] = (summary, tick, 0) if emit else (summary, previous[1], suppressed + 1)
            if len(self._log_callers) > _MAX_ADMISSIONS:
                self._log_callers.popitem(last=False)
        if emit:
            logger.info(
                "direct rendezvous generation=%s public_trial_v1=%s lan=%d ipv6=%d outcome=%s reason=%s suppressed=%d",
                *summary, suppressed,
            )
        return response

    @staticmethod
    def _log_summary(response, generation):
        offered = response["status"] == "ready"
        endpoint_info = response.get("endpoint", {})
        addresses = endpoint_info.get("addresses", ())
        reason = response.get("reason")
        return (
            generation, "yes" if endpoint_info.get("relay") else "no",
            sum(c["kind"] == "lan" for c in addresses), sum(c["kind"] == "ipv6" for c in addresses),
            "offered" if offered else "refused", "none" if offered else reason if reason in _LOG_REFUSALS else "unavailable",
        )

    @property
    def _generation(self) -> str:
        return f"{self._boot}:{self._revision}"

    def _offer_locked(self, base, now, subject, client_endpoint_id, is_owner, session, session_kind):
        endpoint = self._endpoint
        relay = None
        if endpoint and endpoint.relay_policy == PUBLIC_TRIAL:
            if not is_owner:
                return unavailable(instance_id=base["instance_id"], hostname=base["hostname"], reason="owner_required")
            if endpoint.relay_origin is not None:
                relay = {"policy": PUBLIC_TRIAL, "url": endpoint.relay_origin}
        if endpoint is None or (not self._candidates and relay is None):
            reason = self._unavailable_reason if endpoint is None else "no_reachable_address"
            return unavailable(instance_id=base["instance_id"], hostname=base["hostname"], reason=reason)
        ttl = key_limited_ttl(self._retire_at, RENDEZVOUS_TTL_SECONDS)
        if not ttl:
            return unavailable(instance_id=base['instance_id'], hostname=base['hostname'], reason='not_running')
        expires_at = now + ttl
        notifications = self._admit(client_endpoint_id, subject, expires_at, now, session, session_kind)
        if self._admission_listener is not None:
            # Schedule on the loop in mutation order while holding the lock.
            for endpoint_id, ttl_seconds in notifications:
                grant = self._admissions.get(endpoint_id)
                self._admission_listener(endpoint_id, ttl_seconds, grant.epoch if ttl_seconds and grant else 0)
        # Compare consecutive ready offers, not sidecar observations. An unseen
        # A → B → A needs no redial; issuing B must permanently retire A's generation.
        dial = (base["version"], DIRECT_ALPN, endpoint.endpoint_id, self._candidates, endpoint.relay_origin, endpoint.relay_policy)
        if dial != self._last_dial:
            self._revision += 1
            self._last_dial = dial
        return {
            **base, "status": "ready", "generation": self._generation, "issued_at": now, "expires_at": expires_at,
            "alpn": DIRECT_ALPN,
            "endpoint": {"id": endpoint.endpoint_id, "addresses": [dict(c) for c in self._candidates], "relay": relay},
            "client": {
                "endpoint_id": client_endpoint_id, "admitted_until": expires_at,
                **({"sign_in": sign_in_tag(session)} if session else {}),
            },
        }

    def publish_statement(self, publication: tuple[Statement, dict[str, str]] | None, *, publisher: object) -> None:
        with self._lock:
            if publisher is self._publisher:
                self._statement = publication

    def home_statement(self, *, peer: str | None = None) -> dict[str, str] | None:
        with self._lock:
            if not self._statement or not self._endpoint or not key_limited_ttl(self._retire_at, 1):
                return None
            fields, wire = self._statement
            if (fields.endpoint_id != self._endpoint.endpoint_id or not fields.issued_at <= self._clock() < fields.expires_at
                    or (peer is not None and not self.is_admitted(peer))):
                return None
            return wire.copy()

    def confirms(self, nonce: bytes, proof: str) -> bool | None:
        """Whether the published endpoint is the one the asker remembers.

        The asker shows ``confirm_proof`` of the endpoint ID it remembers, so
        it learns one bit about an ID it already has and nothing about any
        other. ``None`` while nothing is published (starting, withdrawn,
        direct off, past the key's limit): that is "not now", never a no.
        """
        with self._lock:
            endpoint = self._endpoint
            if endpoint is None or not key_limited_ttl(self._retire_at, 1):
                return None
            endpoint_id = endpoint.endpoint_id
        return hmac.compare_digest(confirm_proof(nonce, endpoint_id), proof)

    def _name_lasting(self, key, subject, session, session_kind, identity) -> bool:
        """Record or refresh the request for a lasting admission; whether it is one now.

        A request is kept apart from the lasting keys (``_asked``) until the
        key carries the session (``carried``). So nothing a request does can
        take a lasting key from anybody: page content that names a key of its
        choosing, or any number of sessions that ask and never prove.
        """
        entry = self._lasting.get(key)
        if identity is None or session is None or session_kind != "iphone_app" or not self._lasting_allowed:
            # Named as an ordinary key. By its own session that changes nothing;
            # by another one it is no longer that session's key alone.
            self._asked.pop(key, None)
            if entry is not None and entry.session != session:
                del self._lasting[key]
            return False
        if entry is not None:
            if entry.session == session and entry.subject == subject:
                entry.identity, entry.revision = dict(identity), self._next_lasting_revision()
                # Most recently used last: the limit drops the one unused longest.
                self._lasting[key] = self._lasting.pop(key)
                return True
            del self._lasting[key]
        now = self._clock()
        for other in [k for k, asked in self._asked.items() if k == key or asked.session == session
                      or k not in self._admissions or self._admissions[k].until <= now]:
            del self._asked[other]
        while len(self._asked) >= _MAX_LASTING:
            del self._asked[next(iter(self._asked))]
        self._asked[key] = _Lasting(subject, session, dict(identity), self._next_lasting_revision())
        return False

    def _next_lasting_revision(self) -> int:
        self._lasting_revision += 1
        return self._lasting_revision

    def carried(self, peer: str, session: tuple[str, str]) -> None:
        """A request of ``session`` was accepted from transport peer ``peer`` on the direct ingress.

        That is the proof a lasting admission waits for: the key holds a
        connection of its own and a signed session travelled in it. Called for
        every such request, so the common case is one dictionary read.
        """
        asked = self._asked.get(peer)
        if asked is None or asked.session != session:
            return
        with self._lock:
            asked = self._asked.get(peer)
            admission = self._admissions.get(peer)
            if (asked is None or asked.session != session or admission is None
                    or admission.session != session or admission.until <= self._clock()
                    or not key_limited_ttl(self._retire_at, 1)):
                return
            del self._asked[peer]
            # One key for each session: the one it proved last.
            for other in [k for k, held in self._lasting.items() if k == peer or held.session == session]:
                del self._lasting[other]
            while len(self._lasting) >= _MAX_LASTING:
                del self._lasting[next(iter(self._lasting))]
            self._lasting[peer] = asked
            total = len(self._lasting)
        # Until now only the end of a lasting admission left a line, so a log
        # could not say whether one had ever been given. A count, no key.
        logger.info("direct lasting admissions given=1 total=%d", total)

    def allow_lasting(self, allowed: bool, *, publisher: object | None = None) -> None:
        """The server's word on lasting admission as a whole; off ends every one of them."""
        with self._lock:
            if publisher is not self._publisher or allowed == self._lasting_allowed:
                return
            self._lasting_allowed = allowed
            if not allowed:
                self._asked.clear()
                for key in list(self._lasting):
                    self._end(key)

    def lasting_sessions(self, *, publisher: object | None = None) -> list[tuple[str, tuple, dict[str, Any]]]:
        """The lasting keys to ask the session check about: (key, asked, identity).

        ``asked`` names exactly what the identity belongs to, the session and
        the revision of its identity; a verdict is applied only while both
        still stand (``renew_lasting``).
        """
        with self._lock:
            if publisher is not self._publisher or self._endpoint is None:
                return []
            return [(key, (held.session, held.revision), dict(held.identity)) for key, held in self._lasting.items()]

    def renew_lasting(self, verdicts: Mapping[str, tuple[tuple, bool | None, bool]], *,
                      publisher: object | None = None) -> tuple[int, int, int]:
        """Apply the session check's verdicts: (renewed, ended, could not tell).

        ``verdicts`` maps a key to what it was asked about (``asked`` of
        ``lasting_sessions``), whether that session still counts (``None``: the
        check could not tell) and whether it is the Owner's. A yes admits for
        another 300 seconds; a no ends the admission and closes its
        connections; "cannot tell" renews nothing, so the admission runs out by
        itself unless a later round can tell. A verdict about a session or an
        identity that was replaced while the check ran says nothing: the
        session has shown a newer cookie since, and the next round asks about that.
        """
        renewed = ended = unknown = 0
        now = int(self._clock())
        with self._lock:
            endpoint = self._endpoint
            if publisher is not self._publisher or endpoint is None:
                return 0, 0, 0
            ttl = key_limited_ttl(self._retire_at, RENDEZVOUS_TTL_SECONDS)
            for key, (asked, counts, is_owner) in verdicts.items():
                entry = self._lasting.get(key)
                if entry is None or (entry.session, entry.revision) != asked:
                    continue  # Named anew, shown a newer identity, or ended, while the check ran.
                if counts is None:
                    unknown += 1
                    continue
                if not counts or (endpoint.relay_policy == PUBLIC_TRIAL and not is_owner):
                    ended += 1
                    self._end(key)
                    continue
                if not ttl:
                    continue
                renewed += 1
                notifications = self._admit(key, entry.subject, now + ttl, now, entry.session, "iphone_app")
                if self._admission_listener is not None:
                    for endpoint_id, ttl_seconds in notifications:
                        grant = self._admissions.get(endpoint_id)
                        self._admission_listener(endpoint_id, ttl_seconds, grant.epoch if ttl_seconds and grant else 0)
        return renewed, ended, unknown

    def end_session(self, browser_session_id: str) -> int:
        """A session was signed out: its keys are admitted no longer, and their connections close."""
        with self._lock:
            keys = {key for key, held in self._lasting.items() if held.session[1] == browser_session_id}
            for key in [k for k, asked in self._asked.items() if asked.session[1] == browser_session_id]:
                del self._asked[key]
            keys.update(key for key, grant in self._admissions.items()
                        if grant.session is not None and grant.session[1] == browser_session_id)
            for key in keys:
                self._end(key)
            return len(keys)

    def _end(self, key: str) -> None:
        self._lasting.pop(key, None)
        self._asked.pop(key, None)
        if self._admissions.pop(key, None) is not None and self._admission_listener is not None:
            self._admission_listener(key, 0, 0)

    def relay_connected(self) -> bool:
        """Actual validated publication, not the policy selection or an offer/admission."""
        with self._lock:
            return bool(self._endpoint and key_limited_ttl(self._retire_at, 1)
                        and self._endpoint.relay_policy == PUBLIC_TRIAL and self._endpoint.relay_origin)

    def is_admitted(self, client_endpoint_id: str) -> bool:
        """Whether a transport peer with this endpoint ID may open streams now."""

        now = int(self._clock())
        with self._lock:
            admission = self._admissions.get(client_endpoint_id)
            return admission is not None and admission.until > now and bool(key_limited_ttl(self._retire_at, 1))

    def limit_admission_ttl(self, ttl: int, *, publisher: object | None = None) -> int:
        with self._lock:
            return key_limited_ttl(self._retire_at, ttl) if self._endpoint and publisher is self._publisher else 0

    def note_public_yes(self) -> None:
        with self._lock:
            self._first_writes.confirmed()

    def note_write(self, peer: str, client: str, route: Callable[[], str] | None = None) -> str | None:
        """Log a link's first write. ``route`` names the request, asked only for that one.

        It is called after the lock is given back: under the lock nothing but memory.
        Its answer is logged only as a route's own fixed template, never an address or a value,
        and with it whether the request was the App's own rendezvous request. Returns what was
        logged behind the line (for the line of its answer), or None when this was no first write.
        """
        with self._lock:
            sample = self._first_writes.take(peer)
        if sample is None:
            return None
        name = ""
        if route is not None:
            try:
                found = route()
            except Exception:
                found = "other"
            if not isinstance(found, str) or not _ROUTE_NAME.fullmatch(found):
                found = "other"
            name = f" route={found} rendezvous={'yes' if found == RENDEZVOUS_ROUTE else 'no'}"
        logger.info(
            "direct first_write client=%s link=%s after_open_ms=%d asked_before_open_ms=%d "
            "word=%s word_before_write_ms=%d before_yes=%s told=%s%s",
            client if client in ("ios", "desktop") else "web", *sample, name,
        )
        return name

    def clear_paths(self, *, publisher: object | None = None) -> None:
        with self._lock:
            if publisher is not self._publisher:
                return
            self._first_writes.clear_paths()
            for admission in self._admissions.values():
                admission.connections.clear()

    def observe_path(self, peer: str, epoch: int, ordinal: int, phase: str, path: dict | None, *,
                     publisher: object | None = None) -> str:
        """Project the observation and label it from the same live admission."""
        with self._lock:
            if publisher is not self._publisher:
                return "unknown"
            # The transport peer and ordinal do not require a session label.
            admission = self._admissions.get(peer)
            with suppress(Exception):
                self._first_writes.path(peer, ordinal, phase, admission.client if admission else None)
            if (not admission or not admission.session or not epoch or admission.epoch != epoch
                    or admission.until <= self._clock() or not key_limited_ttl(self._retire_at, 1)):
                return "unknown"
            connections = admission.connections
            if phase == "close":
                connections.pop(ordinal, None)
            elif (phase == "open" and len(connections) < 32) or ordinal in connections:
                connections[ordinal] = (time.monotonic(), path)
            return admission.client

    def session_paths(self, binding: str) -> dict[tuple[str, str], dict]:
        """Snapshot for the registry's already-visible rows, never a list of devices."""
        latest = {}
        with self._lock:
            now = self._clock()
            if not key_limited_ttl(self._retire_at, 1):
                return latest
            cutoff = time.monotonic() - _PATH_MAX_AGE
            for admission in self._admissions.values():
                session = admission.session
                if not session or session[0] != binding or admission.until <= now:
                    continue
                key = (admission.subject, session[1])
                for stamp, path in admission.connections.values():
                    if path and stamp > cutoff and (key not in latest or stamp > latest[key][0]):
                        latest[key] = (stamp, path)
        return {key: dict(value[1]) for key, value in latest.items()}

    def _admit(
        self,
        client_endpoint_id: str,
        subject: str,
        admitted_until: int,
        now: int,
        session: tuple[str, str] | None,
        session_kind: str | None,
    ) -> list[tuple[str, int]]:
        client = {"iphone_app": "ios", "desktop_app": "desktop", "browser": "browser",
                  "home_screen_app": "browser"}.get(session_kind, "unknown")
        admissions = self._admissions
        notifications: list[tuple[str, int]] = []
        for endpoint_id in [key for key, grant in admissions.items() if grant.until <= now]:
            del admissions[endpoint_id]
            if endpoint_id != client_endpoint_id:
                notifications.append((endpoint_id, 0))
        previous = admissions.pop(client_endpoint_id, None)
        # A key that loses its place to the limits is lasting no longer: a
        # renewal that brought it back would push the next one out, and so on
        # round after round, closing a connection each time.
        own = [key for key, grant in admissions.items() if grant.subject == subject]
        for endpoint_id in own[: max(0, len(own) - _MAX_ADMISSIONS_PER_SUBJECT + 1)]:
            del admissions[endpoint_id]
            self._lasting.pop(endpoint_id, None)
            notifications.append((endpoint_id, 0))
        while len(admissions) >= _MAX_ADMISSIONS:
            endpoint_id = next(iter(admissions))
            del admissions[endpoint_id]
            self._lasting.pop(endpoint_id, None)
            notifications.append((endpoint_id, 0))
        if previous and previous.subject == subject and previous.session == session:
            # A renewal preserves the epoch, including zero for a conflict.
            previous.until = admitted_until
            previous.client = client
            admissions[client_endpoint_id] = previous
        else:
            # Only a fresh admission can start attribution. Replacing a live
            # session is ambiguous for the rest of this continuous admission.
            epoch = 0
            if previous is None and session:
                epoch = self._next_epoch
                self._next_epoch += 1
            admissions[client_endpoint_id] = _Admission(subject, admitted_until, session, epoch, client)
        notifications.append((client_endpoint_id, max(0, min(RENDEZVOUS_TTL_SECONDS, admitted_until - now))))
        return notifications

def unavailable(*, instance_id: str, hostname: str, reason: str) -> dict[str, Any]:
    """The answer when there is no endpoint to dial; the client stays on the tunnel."""

    return {
        "version": RENDEZVOUS_VERSION,
        "instance_id": instance_id,
        "hostname": hostname,
        "status": "unavailable",
        "reason": reason,
        "retry_after_seconds": UNAVAILABLE_RETRY_SECONDS,
    }


# The one rendezvous of this process. The Web UI server process owns both the
# transport and this state.
rendezvous = DirectRendezvous()


def current_home_statement(*, peer: str | None = None) -> dict[str, str] | None:
    """Read the process's current publication. Direct readers supply their ingress peer."""
    return rendezvous.home_statement(peer=peer)
