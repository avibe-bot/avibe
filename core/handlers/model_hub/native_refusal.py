"""Closed, credential-free outcomes of live native Responses launch admission."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import Enum


class NativeRefusal(Enum):
    GATEWAY_CLOSED = "gateway_closed"
    NO_GENERATION = "no_managed_generation"
    SCOPE = "scope_mismatch"
    ROUTE = "not_hub_route"
    TOKEN = "missing_route_credential"
    TURN = "turn_not_live"
    TURN_CONTEXT = "turn_context_mismatch"
    SESSION = "session_mismatch"
    TIER = "processing_tier"
    WITNESS = "turn_witness_unavailable"
    PROJECTION = "engine_route_unavailable"
    STALE_ROUTE = "engine_route_not_current"
    CONFIG_READ = "config_read_failed"
    CONFIG_INVALID = "config_invalid"
    REVOCATION_READ = "revocation_journal_read_failed"
    REVOCATION_INVALID = "revocation_journal_invalid"
    REVOCATION_PENDING = "revocation_pending"
    SYNC = "engine_not_synced"
    MODE = "not_hub_mode"
    NO_HOP = "no_runnable_hop"
    HOP = "hop_mismatch"
    KIND = "not_api_key"
    PROTOCOL = "not_responses"
    CREDENTIAL = "credential_mismatch"
    IDENTITY = "source_identity_mismatch"
    FIRST_BIND = "first_bind_changed"
    CAPACITY = "launch_capacity"
    RESTING = "connection_rests"


@dataclass(frozen=True, repr=False)
class PendingFirstBind:
    """A process-local recheck, not a grant. Never serializable into a hop or a request."""

    finish: Callable[[], Awaitable[str | NativeRefusal | None]] = field(repr=False)
