"""Instance-local exclusive ownership for a linked browser's ``tab`` capability."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
import json
import logging
import secrets
import threading
import time

from core.device_capability_versions import (
    CapabilityManifestError,
    compatibility,
    offered_versions,
)
from core.mobile_health_contract import MobileError
from storage import device_channel_registry

logger = logging.getLogger(__name__)

BROWSER_DEVICE_KIND = "browser_extension"
TAB_CAPABILITY = "tab"
END_REASONS = frozenset({
    "agent_released",
    "browser_cancelled",
    "device_disconnected",
    "device_removed",
    "instance_restarted",
    "request_cancelled",
    "round_finished",
    "switch_disabled",
    "taken_back",
    "user_reply_timeout",
})


class BrowserHoldError(RuntimeError):
    def __init__(self, code: str, *, update_side: str | None = None):
        super().__init__(code)
        self.code = code
        self.update_side = update_side


@dataclass(frozen=True)
class BrowserLink:
    account_id: str
    device_id: str
    link_epoch: str
    capability_version: int


@dataclass(frozen=True)
class BrowserHold:
    id: str
    account_id: str
    device_id: str
    link_epoch: str
    session_id: str
    root_run_chain_id: str
    capability_version: int
    started_at: float


@dataclass(frozen=True)
class BrowserHoldEnd:
    hold_id: str
    account_id: str
    device_id: str
    link_epoch: str
    session_id: str
    root_run_chain_id: str
    reason: str
    ended_at: float


@dataclass
class _ActiveHold:
    hold: BrowserHold
    run_chain_members: set[str] = field(default_factory=set)


@dataclass
class _Handover:
    request_id: str
    link: BrowserLink
    session_id: str
    run_chain_id: str
    hold_id: str | None = None
    canceled: bool = False


def linked_browser(
    conn,
    credential: str,
    *,
    account_id: str,
    now: int,
    instance_versions: tuple[int, ...] = (1,),
) -> BrowserLink:
    """Resolve one current browser link and only the requested capability."""
    try:
        row = device_channel_registry.known_device(
            conn, credential, now, expected_kind=BROWSER_DEVICE_KIND,
        )
    except MobileError as error:
        raise BrowserHoldError(error.code) from None
    if row["subject"] != account_id:
        raise BrowserHoldError("account_mismatch")
    try:
        manifest = json.loads(row["manifest"]) if isinstance(row["manifest"], str) else None
        if not isinstance(manifest, Mapping):
            raise CapabilityManifestError("manifest missing")
        versions = offered_versions(BROWSER_DEVICE_KIND, manifest).get(TAB_CAPABILITY)
        result = compatibility(TAB_CAPABILITY, versions, instance_versions)
    except (CapabilityManifestError, ValueError, json.JSONDecodeError):
        raise BrowserHoldError("capability_manifest_invalid") from None
    if result.state == "unavailable":
        raise BrowserHoldError("capability_unavailable")
    if result.state == "update_required":
        raise BrowserHoldError("update_required", update_side=result.update_side)
    return BrowserLink(
        account_id=row["subject"],
        device_id=row["device_id"],
        link_epoch=row["epoch"],
        capability_version=result.version or 1,
    )


class BrowserTabHoldService:
    """One browser, one holder, with explicit lifecycle events and no clock expiry."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.time,
        on_end: Callable[[BrowserHoldEnd], None] | None = None,
    ):
        self._clock = clock
        self._on_end = on_end
        self._lock = threading.RLock()
        self._active_by_device: dict[str, _ActiveHold] = {}
        self._holds: dict[str, _ActiveHold] = {}
        self._ended: dict[str, BrowserHoldEnd] = {}
        self._handovers: dict[str, _Handover] = {}

    @staticmethod
    def _text(value: str, name: str) -> str:
        if not isinstance(value, str) or not value:
            raise BrowserHoldError(f"invalid_{name}")
        return value

    @staticmethod
    def _same_link(left: BrowserLink, right: BrowserLink) -> bool:
        return (
            left.account_id,
            left.device_id,
            left.link_epoch,
        ) == (
            right.account_id,
            right.device_id,
            right.link_epoch,
        )

    def register_handover(
        self,
        request_id: str,
        link: BrowserLink,
        *,
        session_id: str,
        run_chain_id: str,
    ) -> None:
        request_id = self._text(request_id, "request")
        session_id = self._text(session_id, "session")
        run_chain_id = self._text(run_chain_id, "run_chain")
        candidate = _Handover(request_id, link, session_id, run_chain_id)
        with self._lock:
            existing = self._handovers.get(request_id)
            if existing is not None:
                if (
                    existing.link != candidate.link
                    or existing.session_id != candidate.session_id
                    or existing.run_chain_id != candidate.run_chain_id
                ):
                    raise BrowserHoldError("request_conflict")
                return
            self._handovers[request_id] = candidate

    def accept_handover(self, request_id: str, link: BrowserLink) -> BrowserHold:
        request_id = self._text(request_id, "request")
        with self._lock:
            request = self._handovers.get(request_id)
            if request is None or request.canceled:
                raise BrowserHoldError("request_inactive")
            if not self._same_link(request.link, link):
                raise BrowserHoldError("link_changed")
            if request.hold_id is not None:
                active = self._holds.get(request.hold_id)
                if active is None:
                    raise BrowserHoldError("request_inactive")
                return active.hold
            hold = self._acquire_locked(
                link, session_id=request.session_id, run_chain_id=request.run_chain_id,
            )
            request.hold_id = hold.id
            return hold

    def cancel_handover(self, request_id: str) -> BrowserHoldEnd | None:
        request_id = self._text(request_id, "request")
        event = None
        with self._lock:
            request = self._handovers.get(request_id)
            if request is None:
                return None
            if request.canceled:
                return self._ended.get(request.hold_id) if request.hold_id else None
            request.canceled = True
            if request.hold_id is not None:
                event = self._end_locked(request.hold_id, "request_cancelled")
        self._emit(event)
        return event

    def acquire_direct(
        self,
        link: BrowserLink,
        *,
        session_id: str,
        run_chain_id: str,
    ) -> BrowserHold:
        session_id = self._text(session_id, "session")
        run_chain_id = self._text(run_chain_id, "run_chain")
        with self._lock:
            return self._acquire_locked(link, session_id=session_id, run_chain_id=run_chain_id)

    def _acquire_locked(
        self,
        link: BrowserLink,
        *,
        session_id: str,
        run_chain_id: str,
    ) -> BrowserHold:
        if link.device_id in self._active_by_device:
            raise BrowserHoldError("busy")
        hold = BrowserHold(
            id="bhold_" + secrets.token_hex(16),
            account_id=link.account_id,
            device_id=link.device_id,
            link_epoch=link.link_epoch,
            session_id=session_id,
            root_run_chain_id=run_chain_id,
            capability_version=link.capability_version,
            started_at=self._clock(),
        )
        active = _ActiveHold(hold, {run_chain_id})
        self._active_by_device[link.device_id] = active
        self._holds[hold.id] = active
        return hold

    def authorize(
        self,
        hold_id: str,
        link: BrowserLink,
        *,
        session_id: str,
        run_chain_id: str,
    ) -> BrowserHold:
        with self._lock:
            active = self._holds.get(hold_id)
            if active is None:
                raise BrowserHoldError("hold_inactive")
            hold = active.hold
            if not self._same_link(
                BrowserLink(
                    hold.account_id, hold.device_id, hold.link_epoch, hold.capability_version,
                ),
                link,
            ):
                raise BrowserHoldError("link_changed")
            if hold.session_id != session_id:
                raise BrowserHoldError("session_mismatch")
            if run_chain_id not in active.run_chain_members:
                raise BrowserHoldError("run_chain_mismatch")
            return hold

    def register_continuation(
        self,
        hold_id: str,
        link: BrowserLink,
        *,
        session_id: str,
        parent_run_chain_id: str,
        continuation_run_chain_id: str,
    ) -> None:
        continuation_run_chain_id = self._text(continuation_run_chain_id, "run_chain")
        with self._lock:
            self.authorize(
                hold_id,
                link,
                session_id=session_id,
                run_chain_id=parent_run_chain_id,
            )
            self._holds[hold_id].run_chain_members.add(continuation_run_chain_id)

    def finish_run_chain_member(
        self,
        hold_id: str,
        *,
        session_id: str,
        run_chain_id: str,
    ) -> BrowserHoldEnd | None:
        event = None
        with self._lock:
            active = self._holds.get(hold_id)
            if active is None:
                return self._ended.get(hold_id)
            if active.hold.session_id != session_id or run_chain_id not in active.run_chain_members:
                raise BrowserHoldError("run_chain_mismatch")
            active.run_chain_members.remove(run_chain_id)
            if not active.run_chain_members:
                event = self._end_locked(hold_id, "round_finished")
        self._emit(event)
        return event

    def release(self, hold_id: str, *, session_id: str, reason: str = "agent_released") -> BrowserHoldEnd:
        self._reason(reason)
        event = None
        with self._lock:
            active = self._holds.get(hold_id)
            if active is None:
                ended = self._ended.get(hold_id)
                if ended is None:
                    raise BrowserHoldError("hold_inactive")
                return ended
            if active.hold.session_id != session_id:
                raise BrowserHoldError("session_mismatch")
            event = self._end_locked(hold_id, reason)
        self._emit(event)
        assert event is not None
        return event

    def end_device(
        self,
        hold_id: str,
        *,
        device_id: str,
        link_epoch: str,
        reason: str,
    ) -> BrowserHoldEnd | None:
        """End only the hold named by a browser lifecycle event."""
        self._reason(reason)
        event = None
        with self._lock:
            active = self._holds.get(hold_id)
            if active is None:
                ended = self._ended.get(hold_id)
                if (
                    ended is not None
                    and ended.device_id == device_id
                    and ended.link_epoch == link_epoch
                ):
                    return ended
                return None
            if (
                active.hold.device_id == device_id
                and active.hold.link_epoch == link_epoch
            ):
                event = self._end_locked(hold_id, reason)
        self._emit(event)
        return event

    def revoke_link(
        self,
        device_id: str,
        *,
        link_epoch: str,
    ) -> BrowserHoldEnd | None:
        """End the current hold after the owning browser link is revoked."""
        event = None
        with self._lock:
            active = self._active_by_device.get(device_id)
            if active is not None and active.hold.link_epoch == link_epoch:
                event = self._end_locked(active.hold.id, "device_removed")
        self._emit(event)
        return event

    def shutdown(self) -> tuple[BrowserHoldEnd, ...]:
        with self._lock:
            events = tuple(
                self._end_locked(active.hold.id, "instance_restarted")
                for active in list(self._active_by_device.values())
            )
        for event in events:
            self._emit(event)
        return tuple(event for event in events if event is not None)

    def _end_locked(self, hold_id: str, reason: str) -> BrowserHoldEnd | None:
        active = self._holds.pop(hold_id, None)
        if active is None:
            return None
        hold = active.hold
        current = self._active_by_device.get(hold.device_id)
        if current is active:
            del self._active_by_device[hold.device_id]
        event = BrowserHoldEnd(
            hold_id=hold.id,
            account_id=hold.account_id,
            device_id=hold.device_id,
            link_epoch=hold.link_epoch,
            session_id=hold.session_id,
            root_run_chain_id=hold.root_run_chain_id,
            reason=reason,
            ended_at=self._clock(),
        )
        self._ended[hold.id] = event
        return event

    @staticmethod
    def _reason(reason: str) -> str:
        if reason not in END_REASONS:
            raise BrowserHoldError("invalid_end_reason")
        return reason

    def _emit(self, event: BrowserHoldEnd | None) -> None:
        if event is None or self._on_end is None:
            return
        try:
            self._on_end(event)
        except Exception:
            logger.exception("Browser hold end sink failed")
