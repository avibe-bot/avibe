"""Controller-owned device authority for one execution, never for a Session ID."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
import hashlib
import secrets
import time
from typing import TYPE_CHECKING
from uuid import uuid4

if TYPE_CHECKING:
    from vibe.authorization import AuthorizationContext

DEVICE_RUN_TOKEN_ENV = "AVIBE_DEVICE_RUN_TOKEN"


@dataclass(frozen=True)
class RunInvocation:
    session_id: str | None
    run_id: str
    turn_id: str | None
    authority: AuthorizationContext
    here: str | None = None
    unattended: bool = False


@dataclass(frozen=True)
class VerifiedRun:
    chain_id: str
    invocation: RunInvocation


@dataclass(frozen=True)
class RunCredential:
    """Transient transport held by the exact runtime request, not its metadata."""

    token: str = field(repr=False)

    def environment(self) -> dict[str, str]:
        return {DEVICE_RUN_TOKEN_ENV: self.token}


@dataclass
class _RunChain:
    run: VerifiedRun
    active: bytes | None
    quiet_until: float | None = None
    pending: dict[str, float] = field(default_factory=dict)


class RunCapabilityRegistry:
    """Owned by the controller loop. Restart invalidates all live capabilities."""

    def __init__(
        self, *, clock: Callable[[], float] = time.monotonic, quiet_period: float = 5
    ) -> None:
        self._clock = clock
        self._quiet_period = quiet_period
        self._chains: dict[str, _RunChain] = {}
        self._active: dict[bytes, VerifiedRun] = {}

    @staticmethod
    def _digest(token: str) -> bytes:
        return hashlib.sha256(token.encode()).digest()

    def _prune(self) -> None:
        now = self._clock()
        for chain_id, chain in tuple(self._chains.items()):
            if chain.quiet_until is None or chain.quiet_until > now:
                continue
            chain.pending = {key: end for key, end in chain.pending.items() if end > now}
            if not chain.pending:
                del self._chains[chain_id]

    def _activate(self, chain_id: str, invocation: RunInvocation) -> RunCredential:
        credential = RunCredential(secrets.token_urlsafe(32))
        digest = self._digest(credential.token)
        run = VerifiedRun(chain_id, invocation)
        if chain_id in self._chains:
            chain = self._chains[chain_id]
            chain.run, chain.active, chain.quiet_until = run, digest, None
        else:
            self._chains[chain_id] = _RunChain(run, digest)
        self._active[digest] = run
        return credential

    def start(self, invocation: RunInvocation) -> RunCredential:
        self._prune()
        return self._activate(uuid4().hex, invocation)

    def resolve(self, token: str | None) -> VerifiedRun | None:
        if not isinstance(token, str) or len(token) != 43 or not token.isascii():
            return None
        return self._active.get(self._digest(token))

    def finish(self, credential: RunCredential) -> None:
        run = self._active.pop(self._digest(credential.token), None)
        if run is not None:
            chain = self._chains[run.chain_id]
            chain.active = None
            chain.quiet_until = self._clock() + self._quiet_period
        self._prune()

    def arm_continuation(self, chain_id: str, continuation_id: str, *, until: float) -> bool:
        """Reserve a controller-proven continuation while the originating turn is live."""
        chain = self._chains.get(chain_id)
        if chain is None or chain.active is None or until <= self._clock():
            return False
        chain.pending[continuation_id] = until
        return True

    def resume(
        self, chain_id: str, continuation_id: str, invocation: RunInvocation
    ) -> RunCredential | None:
        self._prune()
        chain = self._chains.get(chain_id)
        if chain is None or chain.active is not None:
            return None
        previous = chain.run.invocation
        expires = chain.pending.get(continuation_id)
        if (
            expires is None or expires <= self._clock()
            or invocation.session_id != previous.session_id
            or invocation.authority != previous.authority
        ):
            return None
        del chain.pending[continuation_id]
        return self._activate(chain_id, invocation)

    def chain_is_live(self, chain_id: str) -> bool:
        self._prune()
        return chain_id in self._chains
