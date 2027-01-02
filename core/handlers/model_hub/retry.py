"""Service-owned, identity-scoped recovery admission for pending inference."""

from __future__ import annotations

import asyncio
import logging
import random
import re
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Awaitable, Callable, Mapping

from config.v2_config import ModelHubConfig, ModelHubSourceConfig

from .adapter import RawCallOutcome
from .claude_rate_limits import _MAX_RESET_WINDOW, claude_subscription_reset
from .classification import ResolutionDecision
from .provenance import QuotaCutEvidence, QuotaNotice, TurnUpstreamFailure, supply_blocker_reason, turn_clock
from .resolver import ModelHubTurnResolution, SourceRecoveryAnnotation, parse_model_hub_timestamp


logger = logging.getLogger(__name__)
MAX_RETRY_AFTER = timedelta(minutes=10)
RECOVERY_WINDOW_SECONDS = 120.0
# A wait must end with time left to attempt inside the window. Retry-After has one-second resolution, and the window
# opens at the refusal, after the response its advice counts from: advice equal to the window lands a few
# milliseconds inside it, and the attempt it was waited for would find the window closed. So a retry due within the
# window's last second is one the window does not admit.
RECOVERY_ADMISSION_MARGIN_SECONDS = 1.0
RECOVERY_EXHAUSTED_CODE = "model_hub_recovery_exhausted"
# What a request waits for on a new machine whose engine is still being fetched, and how often it tries itself.
ENGINE_MISSING = "engine_missing"
ENGINE_HAS_NO_ROOM = "engine_has_no_room"
ENGINE_IS_REPLACED = "engine_is_replaced"  # Taken back: the answers being written end first, then the older one is fetched.
ENGINE_DOES_NOT_START = "engine_does_not_start"  # It was given up, and is tried again ever more rarely.
ENGINE_MISSING_RETRY_SECONDS = 30.0
ENGINE_TRIES_APART_SECONDS = 60.0  # However many messages come.
ENGINE_BUSY_SECONDS = 60.0  # Another request is starting it, which has thirty seconds for that.
#: Claude Code drops a stream that carries only keep-alives after nine minutes (ours opens at four, then five of its idle
#: time), asks anew twice, and fails in words of its own. Work under way in it ends with ours before the first of these. A
#: new message waits before it is handed over, without a limit (``modules.agents.model_hub``).
ENGINE_WAIT_INSIDE_CLAUDE_SECONDS = 480.0
ENGINE_SOON_SECONDS = 3.0  # An engine that is here has started by then, and nothing needs saying.
RECOVERY_EXHAUSTED_MESSAGE = "Automatic recovery has ended. Try again or choose another model."
RETRY_DELAYS = {
    "network": (1, 2, 4, 8, 16, 30),
    "server_error": (30, 60, 120),
    "rate_limited": (60, 120, 240, 300),
    "quota_exhausted": (300,),  # Where the provider does not say when it returns.
}
# Where it does, it is taken at its word, with two minutes as the least. Refused again when such a rest is over, the
# least grows by the distances of an unnamed one (``record_quota_distance``): nobody knocks every two minutes all night.
NAMED_QUOTA_LEAST = (120, 300, 600, 1200, 1800)
# What a provider that is away answers, if anything. Its chats wait as they do for a quota.
AWAY_REASONS = frozenset(RETRY_DELAYS) - {"quota_exhausted"}


def source_identity(source: ModelHubSourceConfig) -> tuple:
    """Configuration identity, independent of mutable health, inventory and verification.

    Every credential or endpoint change mints a new ``credential_generation``, which verification keeps, so the
    identity changes once per change and never reverts: not when the change is verified, and not when OAuth
    reauthentication keeps the credential's handle. Released Sources keep their digests: a verified one has no
    generation where its identity held a ``None`` marker, and a pending one's marker becomes its generation
    (``ModelHubSourceConfig``).
    """

    return (
        source.kind, source.vendor, source.protocol, source.supply_channel,
        source.base_url, source.credential_ref, source.credential_generation,
    )


def retry_after_deadline(
    value: str | None,
    received_at: datetime,
    *,
    milliseconds: int | None = None,
) -> datetime | None:
    """Ordinary retry advice cannot defer an attempt for more than ten minutes."""
    deadline = parse_retry_advice(value, received_at, milliseconds=milliseconds)
    return min(deadline, received_at + MAX_RETRY_AFTER) if deadline else None


def parse_retry_advice(value: str | None, received_at: datetime, *, milliseconds: int | None = None) -> datetime | None:
    """Parse wire values independently of inference policy (also used by web tools)."""

    deadlines: list[datetime] = []
    if value is not None:
        try:
            if not isinstance(value, str) or len(value) > 128 or not value.isascii():
                raise ValueError
            value = value.strip()
            if value.isdecimal():
                deadlines.append(received_at + timedelta(seconds=int(value)))
            else:
                deadline = parsedate_to_datetime(value)
                if deadline.tzinfo is None:
                    raise ValueError
                deadlines.append(deadline)
        except (ValueError, TypeError, OverflowError):
            logger.debug("Ignored invalid or past Model Hub Retry-After advice")
    if type(milliseconds) is int and milliseconds >= 0:
        try:
            deadlines.append(received_at + timedelta(milliseconds=milliseconds))
        except (OverflowError, ValueError):
            logger.debug("Ignored invalid Model Hub Retry-After-Ms advice")
    future = [deadline for deadline in deadlines if deadline >= received_at]
    return max(future) if future else None


def provider_quota_reset(
    upstream_retry_at: datetime | None, quota_reset_advice: str | None, received: datetime,
) -> datetime | None:
    """A usage cap's own reset, from validated provider evidence only.

    Two sources qualify: the shared-cap reset parsed from Claude's bounded
    rate-limit headers (``ResolutionDecision.retry_at``) and the cap envelope's
    own reset (``quota_reset_advice``). Retry-After, a backoff and prose never do.
    """

    candidates = (upstream_retry_at, parse_retry_advice(quota_reset_advice, received))
    valid = [candidate for candidate in candidates if candidate and received < candidate <= received + _MAX_RESET_WINDOW]
    return max(valid).astimezone(timezone.utc) if valid else None


def attempt_quota_cut(
    decision: ResolutionDecision, outcome: RawCallOutcome, *,
    requested_model: str, source_id: str, source_label: str, reset_at: datetime | None,
) -> QuotaCutEvidence | None:
    """The cut one attempt's own classification proves, or ``None``.

    A used-up quota, or a provider that is away: out of reach, failing, or asking for less. A rate limit is a quota only
    where its message is the one ``quota_notice`` knows. ``reset_at`` is ``RecoveryPolicy.quota_until``: the chat names
    the time at which it goes on.
    """

    declared = quota_notice(source_label, decision, outcome) if decision.reason == "rate_limited" else None
    if declared is not None:
        reset_at = declared.reset_at
    elif decision.reason in AWAY_REASONS:
        return QuotaCutEvidence(
            requested_model=requested_model, source_id=source_id, source_label=source_label,
            stream_started=outcome.stream_started, away=True,
        )
    elif decision.reason != "quota_exhausted":
        return None
    return QuotaCutEvidence(
        requested_model=requested_model, source_id=source_id, source_label=source_label,
        reset_at=reset_at, stream_started=outcome.stream_started, paced=declared is not None,
    )


def quota_reset_evidence(decision: ResolutionDecision, outcome: RawCallOutcome | None) -> datetime | None:
    """The validated reset a ``quota_exhausted`` answer carries for its own Source, for quota-cut facts only.

    A quota already classified by its code still reads Claude's shared-cap
    headers here; cooldown deadlines keep using ``decision.retry_at`` alone.
    """

    received = outcome.response_received_at if outcome is not None else None
    if decision.reason != "quota_exhausted" or received is None or received.tzinfo is None:
        return None
    assert outcome is not None
    return provider_quota_reset(
        decision.retry_at or claude_subscription_reset(outcome), outcome.quota_reset_advice, received,
    )


def blocked_quota_cut(resolution: ModelHubTurnResolution, recovery: "RecoveryPolicy") -> QuotaCutEvidence | None:
    """The cut a route proves when every hop waits for its provider, or ``None``.

    All for a quota: names the first hop in route order. Some because the provider is away: names the first of those,
    for nobody knows which comes back first. A hop blocked for another reason, a Source outside the Hub channel, or,
    for a quota, a hop whose cooldown is over (a half-open trial another request holds keeps only its display reason)
    leaves the cause ambiguous.
    """

    def reason(hop) -> str | None:
        why = supply_blocker_reason(hop)
        # A rate limit that declared itself a quota (``quota_notice``) is one for everybody who waits for it.
        declared = why == "rate_limited" and hop.source and hop.model_id and recovery.waiting_quota(hop.source, hop.model_id)
        return "quota_exhausted" if declared else why

    hops = resolution.inspected_hops
    if resolution.supply_status == "waiting" and hops and all(
        hop.source is not None and hop.source.supply_channel == "hub" and hop.temporary_blocker
        and reason(hop) in RETRY_DELAYS for hop in hops
    ) and (away := next((hop for hop in hops if reason(hop) in AWAY_REASONS), None)) is not None:
        assert away.source is not None
        return QuotaCutEvidence(
            requested_model=resolution.requested_model or resolution.target_model,
            source_id=away.source.id, source_label=away.source.display_name, away=True,
        )
    if resolution.supply_status != "waiting" or not hops or any(
        hop.runnable or hop.source is None or hop.model_id is None
        # A person's question may be out at it. Until that is answered the quota is what everybody waits for.
        or not (hop.cooldown or recovery.questioned(hop.source.id, hop.model_id))
        or hop.source.supply_channel != "hub" or reason(hop) != "quota_exhausted"
        for hop in hops
    ):
        return None
    first = hops[0]
    assert first.source is not None and first.model_id is not None
    return QuotaCutEvidence(
        requested_model=resolution.requested_model or resolution.target_model,
        source_id=first.source.id, source_label=first.source.display_name,
        reset_at=recovery.quota_reset(first.source, first.model_id)
        or getattr(recovery.waiting_quota(first.source, first.model_id), "reset_at", None),
        paced=supply_blocker_reason(first) != "quota_exhausted",
    )


def quota_notice(source: str, decision: ResolutionDecision, outcome: RawCallOutcome | None) -> QuotaNotice | None:
    """Display only. Neither a 429 nor a retry deadline establishes a quota reset."""
    if decision.reason not in {"quota_exhausted", "rate_limited"}:
        return None
    detail = (outcome.upstream_detail or "") if outcome is not None else ""
    # Some providers declare the cap only in their 429 message. Keep the existing
    # rate-limit ladder and extract only the explicit declaration and duration.
    if decision.reason == "rate_limited" and not (
        outcome is not None and outcome.http_status == 429 and detail.startswith("Individual quota reached.")
    ):
        return None
    received = outcome.response_received_at if outcome else None
    reset = decision.retry_at
    if outcome and received and received.tzinfo is not None:
        if decision.reason == "quota_exhausted" and outcome.quota_reset_advice:
            reset = parse_retry_advice(outcome.quota_reset_advice, received)
            if reset and reset - received > _MAX_RESET_WINDOW:
                reset = None
        elif reset is None:
            duration = re.search(r"(?:^|\. )Resets in (?:([0-9]{1,3})h)?(?:([0-5]?[0-9])m)?([0-5]?[0-9])s\.\Z", detail)
            if duration and detail.count("Resets in ") == 1:
                h, m, s = map(int, duration.groups("0"))
                reset = received + timedelta(hours=h, minutes=m, seconds=s)
        if reset and not timedelta(0) < reset - received <= timedelta(days=31):
            reset = None
    return QuotaNotice(source, reset)


@dataclass(frozen=True, eq=False)
class PersonQuestion:
    """One Turn's leave to ask one resting hop, checked again where the call is admitted."""

    source_id: str
    model_id: str
    opened_at: float


@dataclass
class RecoveryRequest:
    policy: RecoveryPolicy
    started: float | None = None
    started_at: datetime | None = None
    window_end: datetime | None = None
    attempt_count: int = 0
    source_id: str | None = None
    reason: str | None = None
    observer: Callable[[dict | None], None] | None = None
    # Private request-local snapshot, never published or persisted. Final admission
    # refuses a replay if re-rendering changes the payload (e.g. opaque history).
    buffered_body: Mapping[str, Any] | None = field(default=None, repr=False)
    resending: bool = False
    # An unrelated refusal must not cancel a cut hop's patient re-admission.
    # Removed on admission, not when a candidate is merely inspected.
    owed_hops: set[tuple[str, str]] = field(default_factory=set)
    non_retryable_failure: bool = False
    # Hops whose Source does not serve the model, or refuses this one request (``alone``). Not asked again for this
    # request, and no reason to give up on a hop that only stumbled.
    unoffered_hops: set[tuple[str, str]] = field(default_factory=set)
    alone: bool = False  # Refused where others get through (``OpeningTurn.tries_alone``).
    # Carried across walks so a later blocked walk still names what failed.
    last_upstream_failure: TurnUpstreamFailure | None = None
    quota: QuotaNotice | None = None
    # The newest failed attempt's quota cut, carried like ``last_upstream_failure``.
    quota_cut: QuotaCutEvidence | None = None
    # What a person's message asks in this walk, and whether it asked at all. Whatever the answer, the
    # request ends as one that found the route at rest: the wait itself names its cut.
    asking: PersonQuestion | None = None
    asked: bool = False
    # Whether this walk has handed a request to the engine: then it may have run, whatever became of it.
    sent: bool = False
    # The trial slot of an attempt this request has not handed on or settled: an exit in between frees it.
    claim: tuple[str, str, int] | None = None

    def start(self, *, after_first_byte_cut: bool = False) -> None:
        # A previous attempt may have consumed the whole admission window.
        # Only actual progress with an unserved short cut can renew it.
        if self.started is None or (after_first_byte_cut and self.expired):
            self.started = self.policy.monotonic()
            self.started_at = self.policy.now()
            self.window_end = self.started_at + timedelta(seconds=self.policy.window_seconds)

    @property
    def remaining(self) -> float:
        if self.started is None:
            return self.policy.window_seconds
        return max(0.0, self.policy.window_seconds - (self.policy.monotonic() - self.started))

    @property
    def expired(self) -> bool:
        return self.started is not None and self.remaining <= 0

    def publish(self, phase: str, *, next_eligible_at: str | None = None) -> None:
        if self.observer is not None and self.started is not None:
            self.observer({
                "phase": phase,
                "started_at": self.started_at.isoformat() if self.started_at else None,
                "attempt_count": self.attempt_count,
                "source_id": self.source_id,
                "reason": self.reason,
                "next_eligible_at": next_eligible_at,
                "window_end": self.window_end.isoformat() if self.window_end else None,
            })

    def clear(self) -> None:
        if self.observer is not None:
            self.observer(None)


@dataclass
class _SourceRecovery:
    identity: tuple
    reason: str
    failures: int
    retry_at: datetime
    eligible_at: float
    owner: int | None = None
    failed_generation: int | None = None
    quota: QuotaNotice | None = None
    # When a live quota failure that named its reset (``quota_reset_evidence``) is over,
    # for quota-cut facts only. A cooldown restored from saved state never has one.
    provider_reset: datetime | None = None
    refusals: int = 1  # Quota refusals in a row, each at the end of a rest.
    brief: bool = False  # See ``RecoveryPolicy.rests_briefly``.
    # When this process last heard a refusal (``turn_clock``); the question asked last and its attempt; and the
    # Turns that asked during this rest, whether or not they were answered.
    refused_at: float | None = None
    question: PersonQuestion | None = None
    asked_generation: int | None = None
    asked_turns: set[float] = field(default_factory=set)


class RecoveryPolicy:
    """Live deadlines and half-open ownership; the service supplies synchronization."""

    def __init__(
        self,
        *,
        now: Callable[[], datetime],
        monotonic: Callable[[], float] = time.monotonic,
        jitter: Callable[[float, float], float] = random.uniform,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        window_seconds: float = RECOVERY_WINDOW_SECONDS,
    ):
        self.now = now
        self.monotonic = monotonic
        self.jitter = jitter
        self.sleep = sleep
        self.window_seconds = window_seconds
        self._sources: dict[tuple[str, str], _SourceRecovery] = {}
        # Exact persisted observations superseded by verified inference. Keep
        # them only while a failed save leaves that same cooldown on disk.
        self._retired_cooldowns: dict[tuple[str, str], tuple] = {}
        self.changed = asyncio.Event()
        self.unreadable: Callable[[], frozenset[str]] = frozenset  # Credential refs the engine runs without.

    def notify(self) -> None:
        # Replacing the event avoids lost wakeups and lets all current waiters wake.
        previous, self.changed = self.changed, asyncio.Event()
        previous.set()

    def reconcile(self, config: ModelHubConfig) -> None:
        sources = {source.id: source for source in config.sources if source.supply_channel == "hub"}
        removed = [
            key for key, state in self._sources.items()
            if key[0] not in sources or source_identity(sources[key[0]]) != state.identity
        ]
        for key in removed:
            del self._sources[key]
        retired = [
            key for key, observation in self._retired_cooldowns.items()
            if key[0] not in sources or self._cooldown_observation(sources[key[0]], key[1]) != observation
        ]
        for key in retired:
            del self._retired_cooldowns[key]
        if removed or retired:
            self.notify()

    @staticmethod
    def _cooldown_observation(source: ModelHubSourceConfig, model_id: str) -> tuple | None:
        saved = source.state_for(model_id)
        if saved.status != "cooldown":
            return None
        return source_identity(source), saved.retry_at, saved.detail_key

    def _state(self, source: ModelHubSourceConfig, model_id: str) -> _SourceRecovery | None:
        # Native calls have no HTTP attempt/success owner. Their shipped fixed
        # cooldown and native retry lifecycle remain outside this coordinator.
        if source.supply_channel != "hub":
            return None
        key = source.id, model_id
        saved = source.state_for(model_id)
        state = self._sources.get(key)
        if state is not None and state.identity != source_identity(source):
            del self._sources[key]
            self.notify()
            state = None
        retired = self._retired_cooldowns.get(key)
        if retired is not None:
            if retired == self._cooldown_observation(source, model_id):
                return state
            del self._retired_cooldowns[key]
        # Restore eligibility from shipped cooldowns, never a recovered verdict.
        if state is None and saved.status == "cooldown" and saved.retry_at:
            retry_at = parse_model_hub_timestamp(saved.retry_at)
            reason = (saved.detail_key or "").rsplit(".", 1)[-1]
            remaining = max(0.0, (retry_at - self.now()).total_seconds())
            state = _SourceRecovery(
                source_identity(source), reason, 0, retry_at, self.monotonic() + remaining,
                # Nothing saved says how long the rest was. After a restart many chats wait at once, so it counts as brief.
                brief=reason == "quota_exhausted" and remaining < RETRY_DELAYS[reason][0],
            )
            self._sources[key] = state
        elif (
            state is not None and saved.status == "cooldown"
            and saved.retry_at
        ):
            persisted = parse_model_hub_timestamp(saved.retry_at)
            if persisted > state.retry_at:
                state.retry_at = persisted
                state.eligible_at = max(
                    state.eligible_at,
                    self.monotonic() + max(0.0, (persisted - self.now()).total_seconds()),
                )
        return state

    def inspection_snapshot(self) -> RecoveryPolicy:
        """Isolate annotations: reconciling a worker's config must not change live deadlines or wake waiters."""
        snapshot = RecoveryPolicy(now=self.now, monotonic=self.monotonic)
        snapshot._sources = {key: replace(state) for key, state in self._sources.items()}
        snapshot._retired_cooldowns = self._retired_cooldowns.copy()
        snapshot.unreadable = self.unreadable
        return snapshot

    def annotations(self, config: ModelHubConfig) -> dict[tuple[str, str | None], SourceRecoveryAnnotation]:
        self.reconcile(config)
        sources = {s.id: s for s in config.sources if s.supply_channel == "hub"}
        result = {
            (source.id, None): SourceRecoveryAnnotation(reason="credential_unreadable")
            for source in sources.values() if source.credential_ref in self.unreadable()
        }
        keys = self._sources.keys() | self._retired_cooldowns.keys()
        for source in sources.values():
            keys.update((source.id, target) for target in source.model_states)
            if source.state.status == "cooldown":
                keys.update((source.id, model.id) for model in source.models)
        for key in keys:
            source_id, model_id = key
            state = self._state(sources[source_id], model_id)
            retired = self._retired_cooldowns.get(key)
            if state is None:
                if retired is not None:
                    result[key] = SourceRecoveryAnnotation(
                        reason="recovery", retired_cooldown=retired[1:],
                    )
                continue
            # A question under way holds the one trial slot, as any trial after the rest does.
            remaining = max(0.0, state.eligible_at - self.monotonic()) if state.owner is None else 0.0
            result[key] = SourceRecoveryAnnotation(
                reason=state.reason,
                # Project remaining monotonic time onto the current wall clock.
                retry_at=(self.now() + timedelta(seconds=remaining)).isoformat() if remaining else None,
                in_flight=state.owner is not None,
                retired_cooldown=retired[1:] if retired is not None else None,
            )
        return result

    def waiting_quota(self, source: ModelHubSourceConfig, model_id: str) -> QuotaNotice | None:
        state = self._sources.get((source.id, model_id))
        if state is None or state.identity != source_identity(source):
            return None
        if state.quota is not None:
            return QuotaNotice(source.display_name, state.quota.reset_at)
        # A restored cooldown proves its reason, never a provider reset time.
        return QuotaNotice(source.display_name) if state.reason == "quota_exhausted" else None

    def resting(self, source_id: str, model_id: str) -> bool:
        state = self._sources.get((source_id, model_id))
        return state is not None and state.eligible_at > self.monotonic()

    def rests_briefly(self, source_id: str, model_id: str) -> bool:
        """A quota rest under five minutes. Any request would sit it out within its own window, and all would go at
        once when it ends. Their chats are held instead, and held chats go one after another."""
        state = self._sources.get((source_id, model_id))
        return state is not None and state.brief and state.eligible_at > self.monotonic()

    def on_trial(self, source_id: str, model_id: str) -> bool:
        state = self._sources.get((source_id, model_id))
        return state is not None and state.owner is not None

    def questioned(self, source_id: str, model_id: str) -> bool:
        state = self._sources.get((source_id, model_id))
        return state is not None and state.owner is not None and state.owner == state.asked_generation

    def may_ask(self, question: PersonQuestion) -> bool:
        """Whether the hop still rests for its quota on a refusal older than the Turn. The same moment is not older.

        A Turn asks once. Only the question itself may go out again, to renew a sign-in or leave out a part of
        the history the provider refused.
        """
        state = self._sources.get((question.source_id, question.model_id))
        return (
            state is not None and state.owner is None and state.reason == "quota_exhausted"
            and self.resting(question.source_id, question.model_id)
            and (state.refused_at is None or state.refused_at < question.opened_at)
            and (state.question is question or question.opened_at not in state.asked_turns)
        )

    def outlived_on_disk(self, source: ModelHubSourceConfig, model_id: str) -> bool:
        """Whether the saved cooldown is one this process already replaced but could not overwrite."""
        observation = self._cooldown_observation(source, model_id)
        return observation is not None and self._retired_cooldowns.get((source.id, model_id)) == observation

    def quota_reset(self, source: ModelHubSourceConfig, model_id: str) -> datetime | None:
        """The end of this exact hop's live quota wait, where its provider named one and it is still ahead."""
        state = self._sources.get((source.id, model_id))
        if (
            state is None or state.identity != source_identity(source) or state.reason != "quota_exhausted"
            or state.provider_reset is None or state.provider_reset <= self.now()
        ):
            return None
        return state.provider_reset

    def _refusals(self, state: _SourceRecovery | None) -> int:
        """Counting a refusal that comes now. What was under way while the Source rested is not another one."""
        if state is None or state.reason != "quota_exhausted":
            return 1
        return state.refusals + (state.eligible_at <= self.monotonic())

    def quota_until(
        self, source_id: str, model_id: str, decision: ResolutionDecision, outcome: RawCallOutcome,
        *, generation: int | None = None,
    ) -> datetime | None:
        """When the Source of a cut that names its reset is asked again: what ``failed`` sets for this attempt.

        A cut is recorded before its Source is settled, so this gives the same time before and after. Without a
        ``generation`` the attempt is settled.
        """
        reset = quota_reset_evidence(decision, outcome)
        if reset is None or (decision.retry_at is None and outcome.quota_reset_advice is None):
            return reset
        state = self._sources.get((source_id, model_id))
        resting = state if (
            state is not None and state.reason == "quota_exhausted" and state.eligible_at > self.monotonic()
        ) else None
        question = resting is not None and generation is not None and resting.asked_generation == generation
        if resting is not None and resting.provider_reset is not None and (
            generation is None or (resting.failed_generation is not None and generation <= resting.failed_generation)
        ):
            return resting.provider_reset
        until, _ = self.failure_deadline(
            "quota_exhausted", 1, retry_after=outcome.retry_after, retry_after_ms=outcome.retry_after_ms,
            response_received_at=outcome.response_received_at, upstream_retry_at=decision.retry_at,
            quota_reset_advice=outcome.quota_reset_advice, refusals=1 if question else self._refusals(state),
        )
        return until if resting is None or question else max(until, resting.retry_at)

    def failure_deadline(
        self,
        reason: str,
        failures: int,
        *,
        retry_after: str | None = None,
        retry_after_ms: int | None = None,
        response_received_at: datetime | None = None,
        upstream_retry_at: datetime | None = None,
        quota_reset_advice: str | None = None,
        retry_delays: tuple[int, ...] | None = None,
        refusals: int = 1,
    ) -> tuple[datetime, float]:
        """The same backoff/advice calculation for shared and request-private waits."""
        delays = retry_delays or RETRY_DELAYS[reason]
        base, cap = delays[min(failures - 1, len(delays) - 1)], delays[-1]
        local = self.jitter(base, min(cap, base * 1.2))
        now, mono = self.now(), self.monotonic()
        received = response_received_at
        if received is None or received.tzinfo is None:
            received = now
        upstream = retry_after_deadline(retry_after, received, milliseconds=retry_after_ms)
        ordinary = min(upstream, now + MAX_RETRY_AFTER) if upstream else now
        reset = now
        provider_reset = provider_quota_reset(upstream_retry_at, quota_reset_advice, received) if reason == "quota_exhausted" else None
        if provider_reset is not None:
            reset = max(reset, min(provider_reset, now + _MAX_RESET_WINDOW))
            local = NAMED_QUOTA_LEAST[min(refusals, len(NAMED_QUOTA_LEAST)) - 1]  # No jitter: the chat names this time.
        deadline = max(now + timedelta(seconds=local), ordinary, reset)
        return deadline, mono + (deadline - now).total_seconds()

    def failed(
        self,
        source: ModelHubSourceConfig,
        reason: str,
        *,
        model_id: str,
        generation: int,
        quota: QuotaNotice | None = None,
        retry_after: str | None = None,
        retry_after_ms: int | None = None,
        response_received_at: datetime | None = None,
        upstream_retry_at: datetime | None = None,
        quota_reset_advice: str | None = None,
        retry_delays: tuple[int, ...] | None = None,
        provider_reset: datetime | None = None,
    ) -> tuple[datetime, bool]:
        state = self._state(source, model_id)
        if state is not None and state.failed_generation is not None and generation <= state.failed_generation:
            return state.retry_at, False
        # Refused while it rests is refused together with the one that began the rest: one step, not two.
        failures = max(1, state.failures + (state.eligible_at <= self.monotonic())) if state is not None else 1
        question = state is not None and state.asked_generation == generation
        refusals = self._refusals(state)
        early = question and state is not None and state.eligible_at > self.monotonic()
        deadline, eligible_at = self.failure_deadline(
            reason, failures, retry_after=retry_after, retry_after_ms=retry_after_ms,
            # A question's new time replaces the old one, so it is the one the cut names.
            response_received_at=response_received_at,
            upstream_retry_at=(provider_reset if question else None) or upstream_retry_at,
            retry_delays=retry_delays, quota_reset_advice=quota_reset_advice,
            # A person's question brings a new word of the provider, and is no refusal at the end of a rest.
            refusals=1 if early else refusals,
        )
        now, mono = self.now(), self.monotonic()
        if state is not None and question and state.eligible_at > mono:
            # Asked while at rest. Only a new time from the provider moves the wait, earlier or later; any other
            # failure says nothing about the quota and must not relabel or lengthen what everybody waits for.
            if reason != "quota_exhausted" or provider_reset is None:
                state.refused_at, state.failed_generation = turn_clock(), generation
                self.notify()
                return state.retry_at, False
            if (observation := self._cooldown_observation(source, model_id)) is not None:
                self._retired_cooldowns[source.id, model_id] = observation
        elif state is not None:
            if mono < state.eligible_at and eligible_at <= state.eligible_at:
                # Refused together with the one that began this rest, and it asks for no longer one. What the rest
                # knows stays: a bare 429 must not wipe out the time another answer has named.
                state.refused_at, state.failed_generation = turn_clock(), generation
                self.notify()
                return state.retry_at, False
            eligible_at = max(eligible_at, state.eligible_at)
            deadline = max(deadline, state.retry_at, now + timedelta(seconds=eligible_at - mono))
        if reason != "quota_exhausted":
            provider_reset = None
        elif provider_reset is not None:
            provider_reset = max(provider_reset, deadline)
            if quota is not None and quota.reset_at is not None:
                quota = replace(quota, reset_at=provider_reset)
        self._sources[source.id, model_id] = _SourceRecovery(
            source_identity(source), reason, failures, deadline, eligible_at,
            failed_generation=generation, quota=quota,
            provider_reset=provider_reset, refused_at=turn_clock(), refusals=refusals,
            brief=reason == "quota_exhausted" and eligible_at - mono < RETRY_DELAYS[reason][0],
        )
        self.notify()
        return deadline, True

    def end_away_rest(self, source: ModelHubSourceConfig, model_id: str) -> None:
        """Let the next request ask now. Refused again, its next rest is the longer one, as after any trial."""
        state = self._state(source, model_id)
        if (state is None or state.owner is not None or state.reason not in AWAY_REASONS
                or state.quota is not None  # A rate limit that declared itself a quota.
                or not self.resting(source.id, model_id)):
            return
        if (observation := self._cooldown_observation(source, model_id)) is not None:
            self._retired_cooldowns[source.id, model_id] = observation
        state.eligible_at, state.retry_at = self.monotonic(), self.now()
        self.notify()

    def claim(
        self, source: ModelHubSourceConfig, model_id: str, generation: int, *, question: PersonQuestion | None = None,
    ) -> bool:
        state = self._state(source, model_id)
        if state is None:
            return True
        early = state.eligible_at > self.monotonic()
        if state.owner is not None or (early and (question is None or not self.may_ask(question))):
            return False
        state.owner = generation
        if early and question is not None:
            state.question, state.asked_generation = question, generation
            state.asked_turns.add(question.opened_at)
        self.notify()
        return True

    def owns_claim(self, source_id: str, model_id: str, generation: int | None) -> bool:
        """Only the request holding this exact half-open generation may revalidate its own hop."""
        state = self._sources.get((source_id, model_id))
        return generation is not None and state is not None and state.owner == generation

    def release(self, source_id: str, model_id: str, generation: int | None) -> None:
        state = self._sources.get((source_id, model_id))
        if state is not None and generation is not None and state.owner == generation:
            state.owner = None
            self.notify()

    def has_pending_state(self, source_id: str, model_id: str) -> bool:
        """Include retired disk observations without restoring or reconciling state."""
        key = source_id, model_id
        return key in self._sources or key in self._retired_cooldowns

    def succeeded(self, source: ModelHubSourceConfig, model_id: str) -> bool:
        state = self._state(source, model_id)
        if state is None:
            return False
        del self._sources[source.id, model_id]
        observation = self._cooldown_observation(source, model_id)
        if observation is not None:
            self._retired_cooldowns[source.id, model_id] = observation
        self.notify()
        return True

    def clear_source(self, source_id: str) -> bool:
        removed = False
        for entries in (self._sources, self._retired_cooldowns):
            for key in list(entries):
                if key[0] == source_id:
                    del entries[key]
                    removed = True
        if removed:
            self.notify()
        return removed

    async def wait(self, delay: float, changed: asyncio.Event) -> None:
        """Wait without owning the configuration lock or a transport."""

        timer = asyncio.create_task(self.sleep(delay))
        notification = asyncio.create_task(changed.wait())
        try:
            await asyncio.wait((timer, notification), return_when=asyncio.FIRST_COMPLETED)
        finally:
            timer.cancel()
            notification.cancel()
            await asyncio.gather(timer, notification, return_exceptions=True)
