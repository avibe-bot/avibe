"""Engine-only admission leases, including continuations during a drain.

All state is owned by the controller asyncio loop. A drain holds neither the
routing nor installation lock, so already admitted OAuth/config work can finish.
"""
from __future__ import annotations

import asyncio
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from functools import wraps
from inspect import isawaitable
from typing import Any, Callable

from vibe.model_hub_runtime.supervisor import EngineUnavailableError

_CURRENT: ContextVar[tuple[EngineAdmission, EngineLease] | None] = ContextVar("engine_admission", default=None)

# How long a source/credential operation waits for a routine engine swap (the
# startup activation window included) to reopen admission before refusing.
ENGINE_OPERATION_ORDERS_WAIT_SECONDS = 10.0
# Source and credential operations wait out a routine swap: a source added in
# the first seconds after a start must not see a transient engine_updating as
# engine_down. Transcript-time and cancellation operations keep their immediate
# refusal.
_ENGINE_OPERATION_WAITS_FOR_ORDERS = frozenset({
    "activate_oauth_credential",
    "check_api_key_models",
    "credential_address",
    "credential_auth_scheme",
    "credential_supports_refresh",
    "discover_models",
    "observe_source",
    "provision_oauth_credential",
    "provision_transient_credential",
    "retarget_api_key_credential",
    "start_oauth",
    "validate_oauth_credential",
    "_provision_engine_credential",
})


@dataclass(eq=False)
class EngineLease:
    active: bool = True
    references: int = 0
    retiring: bool = False
    interrupted: bool = False
    tasks: set[asyncio.Task] = field(default_factory=set)
    abort: Callable[[], Any] | None = None


class EngineAdmission:
    def __init__(self) -> None:
        self.reason: str | None = None
        self.leases: set[EngineLease] = set()
        self._closures: set[asyncio.Task] = set()
        self.withdrawn = asyncio.Event()
        self.idle = asyncio.Event()
        self.idle.set()
        self._changed = asyncio.Event()

    def acquire(self, continuation: EngineLease | None = None) -> tuple[EngineLease, bool]:
        inherited = _CURRENT.get()
        lease = continuation or (inherited[1] if inherited and inherited[0] is self else None)
        if lease is not None and lease.active and lease in self.leases:
            if lease.interrupted:
                raise EngineUnavailableError("models.engine.withdrawn", reason="engine_withdrawn")
            return lease, False
        if self.reason is not None:
            raise EngineUnavailableError(
                "models.engine.withdrawn" if self.reason == "engine_withdrawn" else "models.engine.install_failed",
                reason=self.reason,
            )
        lease = EngineLease()
        self.leases.add(lease)
        self.idle.clear()
        return lease, True

    def retain(self) -> EngineLease:
        """An independently owned transport/flow continuation of admitted work."""
        inherited = _CURRENT.get()
        if inherited and inherited[0] is self and inherited[1].interrupted:
            raise EngineUnavailableError("models.engine.withdrawn", reason="engine_withdrawn")
        if self.reason and not (inherited and inherited[0] is self and inherited[1].active):
            raise EngineUnavailableError("models.engine.install_failed", reason=self.reason)
        lease = EngineLease()
        self.leases.add(lease)
        self.idle.clear()
        return lease

    def release(self, lease: EngineLease) -> None:
        if not lease.active:
            return
        if lease.references:
            lease.retiring = True
            return
        lease.active = False
        self.leases.discard(lease)
        if not self.leases:
            self.idle.set()

    def close(self, reason: str) -> None:
        self.reason = reason
        if reason == "engine_withdrawn":
            self.withdrawn.set()
        self._changed.set()

    def reopen(self) -> None:
        self.reason = None
        self.withdrawn.clear()
        self._changed.set()

    async def wait_until_open(self, timeout: float) -> bool:
        """Wait, bounded, for a routine swap to reopen admission.

        Only ``engine_updating`` is transient. A withdrawal or another closed
        state returns at once so the caller still refuses it.
        """
        if self.reason is None:
            return True
        if self.reason != "engine_updating":
            return False
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.0, timeout)
        while self.reason == "engine_updating":
            remaining = deadline - loop.time()
            if remaining <= 0:
                return False
            self._changed.clear()
            try:
                await asyncio.wait_for(self._changed.wait(), remaining)
            except asyncio.TimeoutError:
                return False
        return self.reason is None

    async def interrupt(self) -> None:
        """One terminal signal per admitted unit, never an upstream replay."""
        current = asyncio.current_task()
        for lease in tuple(self.leases):
            if lease.interrupted:
                continue
            lease.interrupted = True
            for task in tuple(lease.tasks):
                if task is not current and not task.done():
                    task.cancel("engine_withdrawn")
            if lease.abort is not None:
                callback, lease.abort = lease.abort, None
                # Reserve BEFORE a synchronous callback can release the lease.
                lease.references += 1
                try:
                    result = callback()
                except Exception:
                    # A broken closer keeps this reference fenced; it is not
                    # permission to admit a replacement process or leave other
                    # admitted work unsignalled.
                    continue
                if isawaitable(result):
                    # Signal now, join cleanup separately. Its retained lease
                    # still forbids a replacement real-auth start while a close
                    # or cancelled mutable worker has not actually finished.
                    task = asyncio.create_task(self._close(result, lease))
                    self._closures.add(task)
                    task.add_done_callback(self._closures.discard)
                else:
                    lease.references -= 1
                    if lease.retiring:
                        self.release(lease)
        await asyncio.sleep(0)

    async def _close(self, result, lease: EngineLease) -> None:
        try:
            await result
        except Exception:
            pass  # terminal outcome is already published; admission stays fenced
        finally:
            lease.references -= 1
            if lease.retiring:
                self.release(lease)

    async def join_interruptions(self) -> None:
        tasks = tuple(self._closures)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


def engine_operation(function):
    """Lease the complete operation, not merely the acquisition of a client."""
    @wraps(function)
    async def leased(self, *args, **kwargs):
        gate = self._engine_admission
        flow = None
        if function.__name__ in {"oauth_status", "submit_oauth", "cancel_oauth"}:
            flow_id = args[0] if args else kwargs.get("flow_id")
            flow = self._oauth_flows.get(flow_id)
        if function.__name__ == "oauth_status" and flow is not None and flow.state in {"success", "failed", "cancelled"}:
            # A terminal loop-owned snapshot is not fresh engine work. In
            # particular, its failure/material disposition remains observable
            # while recovery or withdrawal blocks every execution capability.
            return flow.snapshot()
        if self.lifecycle is not None:
            await self.recover_lifecycle()
            self._gate_known_withdrawal()
        if function.__name__ == "oauth_status" and flow is not None and flow.state in {"success", "failed", "cancelled"}:
            return flow.snapshot()  # withdrawal may have settled it during recovery
        continuation = getattr(flow, "lease", None)
        inherited = _CURRENT.get()
        held = continuation or (inherited[1] if inherited and inherited[0] is gate else None)
        already_leased = held is not None and held.active and held in gate.leases
        if (
            function.__name__ in _ENGINE_OPERATION_WAITS_FOR_ORDERS
            and gate.reason == "engine_updating"
            and not already_leased
        ):
            await gate.wait_until_open(ENGINE_OPERATION_ORDERS_WAIT_SECONDS)
        lease, owned = gate.acquire(continuation)
        task = asyncio.current_task()
        already_present = task in lease.tasks
        lease.tasks.add(task)
        lease.references += 1
        context = _CURRENT.set((gate, lease))
        try:
            result = await function(self, *args, **kwargs)
            # The lease is still held: a later swap cannot change the stamp of
            # a result whose service-side persistence happens after release.
            from core.handlers.model_hub.adapter import ModelInventory, OAuthFlowState, SourceObservation

            release = self.engine_release()
            if isinstance(result, (OAuthFlowState, SourceObservation)):
                result = replace(result, engine_release=result.engine_release or release)
            elif function.__name__ == "discover_models":
                result = ModelInventory(result, engine_release=release)
            return result
        except asyncio.CancelledError as exc:
            if gate.reason == "engine_withdrawn":
                raise EngineUnavailableError("models.engine.withdrawn", reason="engine_withdrawn") from exc
            raise
        finally:
            _CURRENT.reset(context)
            if not already_present:
                lease.tasks.discard(task)
            lease.references -= 1
            if owned or lease.retiring:
                gate.release(lease)
    return leased
