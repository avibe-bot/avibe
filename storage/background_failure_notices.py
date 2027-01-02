"""Owed failure-notice state machine and definition health projection.

Extracted from ``storage.background`` to keep the SQLite background store modular
while preserving exact SQL query plans, transaction boundaries, and dynamic
monkeypatch seams on ``storage.background``.
"""

from __future__ import annotations

import logging
from contextlib import nullcontext
from datetime import timedelta, timezone
from typing import Any, Optional, Sequence

from sqlalchemy import Integer, Text, and_, case, cast, exists, func, literal, literal_column, or_, select, text, tuple_, update

from storage.job_watch_index import JOB_WATCH_OWNER_KEY, JOB_WATCH_OWNER_PREDICATE
from storage.models import agent_runs, message_deliveries, run_definitions
from storage.sqlite_semantics import sqlite_cast_integer

logger = logging.getLogger(__name__)


def _background():
    from storage import background

    return background


#: ``agent_runs.metadata.owed_failure_notice`` — the durable record that a user
#: still has to be told about one terminal failure.
#:
#: Stamped by whichever UPDATE actually transitions ``status`` to ``failed``, not
#: by a list of call sites: that property is what makes a settlement path added
#: later inherit the notice instead of having to remember it. The one exception is
#: ``stamp_binding_change_notice``, and it is an exception precisely because there
#: is no transition to ride — a rebind whose retry succeeds settles ``succeeded``
#: and still owes the user the news. Guardedness is
#: deliberately NOT part of the test — an ordinary synchronous failure
#: terminalizes through the claimed-request completion, and excluding it would
#: leave the most common failure of all with no notice to deliver.
OWED_FAILURE_NOTICE_KEY = "owed_failure_notice"

#: Expression index serving the drain's eligibility seek. Named here so the query,
#: the migration and the query-plan test cannot drift apart.
OWED_NOTICE_INDEX = "ix_agent_runs_owed_notice"

#: The eligibility expressions, as literal SQL.
#:
#: Literal rather than composed with ``case()``/``func`` because SQLAlchemy renders
#: the ``1`` and the JSON path as bound parameters, and SQLite will not match an
#: index expression against a query expression containing binds — the index gets
#: built and silently ignored.
#:
#: The ``CASE json_valid`` guard does two jobs. In the QUERY it stops one malformed
#: blob from raising ``malformed JSON`` and failing the whole statement, which would
#: silence every failure notification at once. In the INDEX it stops the same thing
#: at WRITE time: an index expression is evaluated on every INSERT/UPDATE, so a bare
#: ``json_extract`` would make a row with an unparseable blob unwritable.
#:
#: Columns are unqualified because SQLite rejects the "." operator inside an index
#: expression. ``20260728_0040`` must keep these byte-identical.
OWED_NOTICE_STATE_SQL = (
    "CASE WHEN (json_valid(metadata_json) = 1) "
    "THEN json_extract(metadata_json, '$.owed_failure_notice.state') END"
)
#: The notice kind is not part of the eligibility index: it only distinguishes the
#: exceptional canceled binding-change row after the indexed pending/backoff seek.
#: Keep the same malformed-JSON guard as the indexed expressions so one damaged row
#: cannot stop every notification from draining.
OWED_NOTICE_KIND_SQL = (
    "CASE WHEN (json_valid(metadata_json) = 1) "
    "THEN json_extract(metadata_json, '$.owed_failure_notice.kind') END"
)
#: ``coalesce(..., '')`` is what keeps this a RANGE term. A missing or null
#: ``next_attempt_at`` means "eligible now", and expressing that as
#: ``(x IS NULL OR x <= now)`` is a disjunction, which SQLite cannot use as an index
#: constraint — the index would be named in the plan while the backoff was still
#: filtered per row. The empty string sorts before every ISO instant, so a null
#: reads as eligible through the same ``<=`` comparison.
#:
#: This also keeps notices stamped before the backoff column existed visible
#: instead of silently unreachable forever.
OWED_NOTICE_NEXT_ATTEMPT_SQL = (
    "CASE WHEN (json_valid(metadata_json) = 1) "
    "THEN coalesce(json_extract(metadata_json, '$.owed_failure_notice.next_attempt_at'), '') END"
)

#: The notice lifecycle, mirroring ``callback_status`` rather than inventing a
#: second vocabulary: ``pending`` owes delivery, ``sent`` has evidence of it,
#: ``skipped`` is a row the drain decided needs no user-visible notice (streak
#: suppression), ``failed`` is a dead letter that exhausted its retries and stays
#: visible instead of retrying forever.
NOTICE_PENDING = "pending"
NOTICE_SENT = "sent"
NOTICE_SKIPPED = "skipped"
NOTICE_FAILED = "failed"
#: Terminal notice states: never delivered again, and no longer blocking a streak.
NOTICE_TERMINAL_STATES = frozenset({NOTICE_SENT, NOTICE_SKIPPED, NOTICE_FAILED})


class _UnstampableInstant(str):
    """A ``next_attempt_at`` that is not JSON text, carried through an expectation.

    A ``str`` subclass so the expectation stays a ``tuple[str, int, str]`` and every
    caller that only passes it through, prints it or compares it keeps working, while
    ``owed_notice_state_unchanged`` can recognize it by TYPE and re-assert the stored
    value the only way SQLite makes reproducible: by its JSON type.

    Why a JSON number cannot be re-asserted by its text. The guard compares
    ``cast(json_extract(...) AS TEXT)`` against a Python string, and SQLite renders a
    REAL with its own 15-significant-digit formatter: ``1e25`` reads back as
    ``'1.0e+25'`` where Python's ``str`` gives ``'1e+25'``, and at the 15th digit the
    two round differently (``-1.5063173670565552e-212`` -> ``...655`` in SQLite,
    ``...656`` in Python). Guessing that text would refuse the write, and a refused
    write on a row the listing ADMITS is the starvation this whole pair exists to
    prevent: the row is selected first every tick — every numeric sorts before every
    ISO instant — consumes a batch slot, and never transitions.

    Asserting the TYPE is not a loosening of what the third element is FOR. It exists
    to catch a concurrent DEFERRAL, which writes an ISO string
    (``notice_write_expectation``'s docstring records why), so "still not text" catches
    every deferral there can be. ``state`` and ``attempts`` are unchanged and still
    carry single-flight: a competing claim consumes the attempt, so only one owner can
    win regardless of how this element compares.
    """

    __slots__ = ()


#: The expectation's ``next_attempt_at`` when the stored value is not JSON text — a
#: shape no stamper writes, so it can only arrive from a hand-edited row or a foreign
#: writer. Interned as one value so the guard has a single spelling to recognize.
_NEXT_ATTEMPT_NOT_TEXT = _UnstampableInstant("<next_attempt_at:not-text>")


def notice_write_expectation(notice: Optional[dict[str, Any]]) -> tuple[str, int, str]:
    """The ``(state, attempts, next_attempt_at)`` an owed-notice write was decided from.

    Pass the result as ``update_owed_failure_notice(..., expect=...)``: one function so
    the reading side and the predicate side normalize identically and cannot drift.
    Never raises — ``attempts`` is JSON and a malformed value must read the same for
    both sides rather than turning a guarded write into an error.

    ALL THREE FIELDS THE DECISION READ, not just the two that identify a delivery
    attempt. Eligibility is a function of ``state`` and ``next_attempt_at``
    (``owed_notice_eligible``) and of ``attempts`` (``core.failure_notices.next_attempt``),
    so a predicate over two of them leaves one way for a write to land on a world that
    moved: a DEFERRAL writes only ``next_attempt_at`` and ``defer_reason``, leaving
    ``(state, attempts)`` untouched, so a claimant that read before a concurrent
    owner's deferral still matched its own expectation, won, and erased the deferral —
    a second notice for one outage in the stale-cutoff lane, and a
    ``DEFERRAL_RECHECK_SECONDS`` that any stale claimant could cancel.

    Why this field and not ``updated_at``, which ``DefinitionWriteExpectation``
    deliberately refuses: a row-version marker refuses benign writes and a freshly
    stamped notice does not carry one at all, whereas ``next_attempt_at`` is stamped
    unconditionally by every stamper (``_owed_failure_notice_for_transition`` and
    ``stamp_binding_change_notice``) and a legacy notice that predates the field reads
    ``""`` identically on both sides — the same ``coalesce(..., '')`` that keeps
    ``OWED_NOTICE_NEXT_ATTEMPT_SQL`` a range term.

    One consequence is recorded rather than hidden: two owners deferring the same
    notice from one read no longer BOTH land — the first moves the field the second
    re-asserts. The refusal is correct, and observationally empty: the notice is
    deferred either way, no attempt is consumed either way, and the two recheck
    instants differ by the microseconds between two owners reading the clock. Pinned by
    ``test_a_second_identical_deferral_loses_the_cas_without_changing_the_outcome``.
    """

    source = notice if isinstance(notice, dict) else {}
    # CAST semantics, not int(): SQLite parses a numeric PREFIX ('3x' → 3,
    # '1e100' → 1) and saturates at the i64 bounds, where int() raises or
    # overflows past what the CAS will read back. A divergent read here is a
    # claim that can never match — the row stays eligible and unchanged on every
    # drain pass, occupying one of the ten batch slots forever.
    attempts = sqlite_cast_integer(source.get("attempts"))
    return (str(source.get("state") or ""), attempts, _expected_next_attempt_at(source))


def _expected_next_attempt_at(source: dict[str, Any]) -> str:
    """``next_attempt_at`` as SQLite will read it back for the guard's comparison.

    Text is taken VERBATIM — not stripped, not re-formatted — because the guard
    compares it against the stored blob through SQLite, which does neither; a stripped
    copy would refuse a write over a padded instant that nobody raced. Missing and
    null both read as ``""``, mirroring the ``coalesce(..., '')`` in
    ``OWED_NOTICE_NEXT_ATTEMPT_SQL``.

    Anything else — a JSON number, ``true``/``false``, an object, an array — is a shape
    no stamper writes and whose SQLite text is not reproducible in Python, so it is
    carried as ``_NEXT_ATTEMPT_NOT_TEXT`` and re-asserted by JSON type instead. Note
    the falsiness traps this avoids by testing the raw value rather than ``or ""``:
    a stored ``0`` is ``'0'`` to SQLite, not ``''``, and a stored ``true`` is ``'1'``,
    not ``'True'`` — both of which read as an unraceable guard on the eligible row
    they belong to.
    """

    raw = source.get("next_attempt_at")
    if raw is None or raw == "":
        return ""
    if isinstance(raw, str):
        return raw
    return _NEXT_ATTEMPT_NOT_TEXT


def owed_notice_eligible(notice: Optional[dict[str, Any]], now: str) -> bool:
    """Whether this notice may be acted on at *now*: ``pending`` and out of its wait.

    The Python twin of ``OWED_NOTICE_STATE_SQL`` / ``OWED_NOTICE_NEXT_ATTEMPT_SQL``,
    and it has to agree with them value for value — same relationship, and same
    hazard, as ``notice_write_expectation`` and ``owed_notice_state_unchanged``. The
    listing query seeks on those two index expressions and then re-checks the decoded
    blob (the index is over a JSON path, so a row whose blob changed between the seek
    and the read is worth re-reading), and ``_deliver_one_failure_notice`` re-reads
    the row again before claiming it. Three copies of "is this eligible" is three
    chances to disagree; one function is none.

    ``next_attempt_at`` missing, null or empty means ELIGIBLE NOW, mirroring the
    ``coalesce(..., '')`` in ``OWED_NOTICE_NEXT_ATTEMPT_SQL`` — the empty string sorts
    before every ISO instant, so both sides read an absent wait through the same
    ``<=``. String comparison, for the same reason every other timestamp comparison
    here is: ISO-8601 in UTC sorts lexicographically.

    Agreement means agreeing with the comparison SQLITE makes, which for a value that
    is not text is not the comparison Python makes. The indexed expression is compared
    RAW, so SQLite compares STORAGE CLASSES: every INTEGER and REAL sorts before every
    TEXT, making a numeric ``next_attempt_at`` eligible at every instant, and SQLite
    never strips, so ``" 9999-01-01..."`` sorts before ``now`` on its leading space.
    Reading those through ``str(...).strip() <= now`` said the opposite, and the
    disagreement is not a difference of opinion the drain absorbs: the seek applies
    ``LIMIT`` BEFORE this re-check, so such a row is selected, dropped without any
    state transition, and selected again on the next tick forever — and because it
    sorts FIRST, ten of them starve every valid notice behind them, silently, in a
    drain that looks busy. So the shapes SQL admits are admitted here too, and the
    drain ADVANCES them: the claim stamps a real instant over the unreadable one.
    Degrade and advance, as ``notice_write_expectation`` does for ``attempts``.

    THE WHOLE DOMAIN, decided explicitly rather than left to whichever of the two
    languages happens to answer first. Only the first two rows are reachable through
    this module's writers; the rest need a hand-edited row or a foreign writer, and are
    given a stated treatment anyway because the failure mode of an unstated one is
    silence:

    ==================== ============ =============================================
    stored value         eligible?    treatment
    ==================== ============ =============================================
    absent / null / ``""`` yes        no wait ever armed — ``coalesce(..., '')``
    text                 ``value <= now``  UNSTRIPPED lexicographic compare, both
                                      sides, because SQLite does not strip: a padded
                                      instant is EARLY (``" 9999-…"`` sorts on its
                                      leading space), never late
    integer / real /     yes          numeric storage class sorts below every text
    ``true`` / ``false``              bound, so SQL admits it at every instant;
                                      admitted here too and NORMALIZED BY THE CLAIM,
                                      which stamps a real instant over it. Bounded
                                      progress: one pass and the row is a normal
                                      notice again
    object / array       NO           reads back as JSON text beginning ``{``/``[``,
                                      which sorts above every ISO instant, so the
                                      SEEK never returns it: it occupies no batch
                                      slot and starves nothing. It also never
                                      delivers. Chosen over admitting it in Python
                                      only, which is the divergence this function
                                      exists to remove; the underlying failure stays
                                      visible through the definition's ``last_error``
                                      and ``definition_health`` (the run is still
                                      ``failed``), so what is lost is the push, not
                                      the record. Pinned by
                                      ``test_a_container_retry_instant_is_ineligible_
                                      on_both_sides_and_starves_nothing``
    ==================== ============ =============================================

    The field carries two things that are one thing to this predicate: the retry
    BACKOFF after a failed attempt, and the LEASE a claimant arms before it performs
    the external send (see ``core.failure_notices.CLAIM_LEASE_SECONDS``). Both mean
    "not this owner, not yet", so both are expressed as a future instant rather than
    as a second column — which is also what makes the claim expire on its own if the
    claimant dies.
    """
    bg = _background()

    if not isinstance(notice, dict) or notice.get("state") != NOTICE_PENDING:
        return False
    raw = notice.get("next_attempt_at")
    if raw is None or raw == "":
        return True
    if isinstance(raw, str):
        return raw <= now
    if isinstance(raw, (int, float)):
        # Numeric storage class, so SQLite sorts it before every TEXT: eligible at any
        # ``now``. ``bool`` is an ``int`` here and is one in SQLite too — ``json_extract``
        # reads JSON ``true``/``false`` back as 1/0.
        return True
    # An object or an array reads back as its JSON TEXT, which begins with a brace or a
    # bracket and therefore sorts above every ISO instant — ineligible on both sides,
    # and spelled out as a comparison rather than hardcoded as ``False`` so the two
    # sides stay one rule rather than two agreeing accidents.
    return bg._json_dumps(raw) <= now


#: ``attempts``, read in SQL. Unlike ``OWED_NOTICE_STATE_SQL`` this one is NOT pinned
#: to an index expression and does not need to be: the guarded write is located by
#: primary key, so this pair is a FILTER on one already-identified row rather than a
#: seek term, and no plan depends on its text.
#:
#: It keeps the ``CASE json_valid`` shape for the WRITE-time reason that constant
#: documents: a bare ``json_extract`` over a malformed blob raises ``malformed JSON``
#: and fails the whole statement, which here would turn "this write lost a race" into
#: an exception the drain logs on every pass.
_OWED_NOTICE_ATTEMPTS_SQL = (
    "CASE WHEN (json_valid(metadata_json) = 1) "
    "THEN json_extract(metadata_json, '$.owed_failure_notice.attempts') END"
)

#: ``next_attempt_at``'s JSON TYPE, read in SQL. The only reproducible way to
#: re-assert a stored value whose TEXT rendering is SQLite's own — see
#: ``_UnstampableInstant``. Not index-pinned, for the reason
#: ``_OWED_NOTICE_ATTEMPTS_SQL`` gives: this is a filter on a row already located by
#: primary key, so no query plan depends on its text.
#:
#: Same ``CASE json_valid`` guard, same reason: ``json_type`` raises ``malformed JSON``
#: on an unparseable blob and would fail the whole statement.
_OWED_NOTICE_NEXT_ATTEMPT_TYPE_SQL = (
    "CASE WHEN (json_valid(metadata_json) = 1) "
    "THEN json_type(metadata_json, '$.owed_failure_notice.next_attempt_at') END"
)


def owed_notice_state_unchanged(expect: tuple[str, int, str]) -> list[Any]:
    """Predicates re-asserting the ``(state, attempts, next_attempt_at)`` of a write.

    The SQL twin of ``notice_write_expectation``, and normalized to agree with it
    value for value — same relationship as ``reclaim_snapshot_marker`` and
    ``_RECLAIM_SNAPSHOT_MARKER_SQL``, for the same reason: a predicate that read the
    stored blob more strictly than the caller read it would refuse writes nobody
    raced. ``coalesce`` because a missing/null key is 0 or ``""`` on the Python side
    and would otherwise be NULL here, and NULL is not false — it would fail the guard
    on every freshly stamped notice. ``CAST`` because JSON is untyped: ``"3"`` and
    ``3.7`` are what ``int(...)`` makes of them.

    Values a notice cannot legally hold (a state stored as a JSON number) may still
    resolve differently on the two sides; when they do, SQL is the STRICTER one, so
    the residue is a refused write and a retried notice, never a lost one.

    THAT ARGUMENT DOES NOT EXTEND TO ``next_attempt_at``, and the exception is why the
    third predicate has two forms. A refused write is harmless only for a row that is
    also ineligible; a row this guard can never match while ``owed_notice_eligible``
    keeps admitting it is selected first by every tick — every JSON number sorts before
    every ISO instant — occupies a batch slot, and never transitions. So for a stored
    value that is not JSON text, whose SQLite TEXT rendering is not reproducible in
    Python, the guard re-asserts the JSON TYPE instead of the text. See
    ``_UnstampableInstant`` for the rendering evidence and for why the type is a
    faithful substitute here.

    The text form reuses ``OWED_NOTICE_NEXT_ATTEMPT_SQL`` VERBATIM under the
    same outer ``coalesce``/``CAST`` shape as the other two, for the reason
    ``owed_notice_absent`` gives: this is a filter on a row located by primary key so
    no plan depends on its text, but a divergent copy of an indexed expression is
    exactly how the eligibility index was built and silently ignored twice.
    """

    state, attempts, next_attempt_at = expect
    if isinstance(next_attempt_at, _UnstampableInstant):
        # The stored value is not JSON text, so its TEXT rendering is SQLite's own and
        # not reproducible here (see ``_UnstampableInstant``): re-assert the type
        # instead. ``coalesce`` to ``'null'`` because an absent key and a malformed blob
        # both read as NULL, and NULL is not false — either would pass a bare
        # ``NOT IN`` and let this guard match a row the caller never read.
        third: Any = cast(
            func.coalesce(literal_column(_OWED_NOTICE_NEXT_ATTEMPT_TYPE_SQL), "null"), Text
        ).notin_(["text", "null"])
    else:
        third = (
            cast(func.coalesce(literal_column(OWED_NOTICE_NEXT_ATTEMPT_SQL), ""), Text)
            == next_attempt_at
        )
    return [
        cast(func.coalesce(literal_column(OWED_NOTICE_STATE_SQL), ""), Text) == state,
        cast(func.coalesce(literal_column(_OWED_NOTICE_ATTEMPTS_SQL), 0), Integer) == attempts,
        third,
    ]


def owed_notice_absent() -> list[Any]:
    """Predicate for "this row owes no notice yet", evaluated by SQLite.

    The SQL twin of the Python pre-check every STAMPING writer makes
    (``_owed_failure_notice_for_transition`` and ``stamp_binding_change_notice``:
    "an existing notice is never overwritten"), and normalized to agree with it —
    ``coalesce`` because an absent key, a null state and a notice stored as
    something other than an object all read as "no notice" on the Python side and
    would be NULL here, and NULL is not false.

    It exists for the writer that has no terminal transition to ride. A stamp folded
    into the UPDATE that moves ``status`` to ``failed`` is already atomic with the
    thing it depends on; ``stamp_binding_change_notice`` runs on a LIVE run, before
    ``complete()``, so its "no existing notice" read and its write are two statements
    and something else can terminalize in between. Same reason
    ``owed_notice_state_unchanged`` exists, same fix.

    Reuses ``OWED_NOTICE_STATE_SQL`` verbatim rather than spelling the JSON path
    again: this is a FILTER on a row located by primary key, so no plan depends on
    its text, but a divergent copy of that expression is exactly how the eligibility
    index was built and silently ignored twice.
    """

    return [cast(func.coalesce(literal_column(OWED_NOTICE_STATE_SQL), ""), Text) == ""]


#: Mirror of ``core.failure_notices.NOTICE_KIND_*``, spelled as literals for the
#: same reason ``RUN_INTERRUPTION_REASONS`` is below: ``core`` imports ``storage``,
#: not the other way round. ``tests/test_harness_failure_visibility.py`` asserts the
#: two agree so they cannot drift.
#:
#: The field is ADDITIVE. A notice stamped before it existed carries no ``kind`` and
#: reads as ``failure``, and neither eligibility expression mentions it, so no index
#: and no migration is involved.
NOTICE_KIND_FAILURE = "failure"
NOTICE_KIND_BINDING_CHANGE = "binding_change"

#: How the drain proved delivery. ``receipt`` is a persisted ``messages`` row;
#: ``delivery_only`` is a transport that returned an id whose row write failed —
#: positive evidence the user was told, recorded explicitly rather than pretending
#: the receipt exists.
ACK_EVIDENCE_RECEIPT = "receipt"
ACK_EVIDENCE_DELIVERY_ONLY = "delivery_only"

#: Mirror of ``core.run_settlement.RUN_INTERRUPTION_REASONS``, spelled as literals
#: for the same reason ``SWEEP_I18N_KEYS`` mirrors this module's sweep reasons:
#: ``core`` imports ``storage``, not the other way round, and this module must stay
#: importable without pulling ``core`` in. ``tests/test_harness_failure_visibility.py``
#: asserts the two sets are equal so they cannot drift.
RUN_INTERRUPTION_REASONS = frozenset(
    {
        "stopped",
        "backend_refresh",
        "backend_disabled",
        "interrupted",
        "evicted",
        "restarted",
        "lifetime_timeout",
        "orphaned",  # matches storage.background.SWEEP_REASON_ORPHANED
    }
)

#: ``metadata.interrupt_reason``, as literal SQL. ONE spelling, shared by every
#: query that has to keep interruptions out of a definition's history — the health
#: window and the failure streak — because a divergent copy is silent: the results
#: stay correct and the planner just declines to match, which is precisely how the
#: eligibility index was built and ignored twice (see ``OWED_NOTICE_STATE_SQL``).
#:
#: Literal, and unqualified, for the same two reasons as the eligibility
#: expressions: SQLAlchemy renders a composed ``case()`` with BOUND PARAMETERS,
#: which no index expression can match, and SQLite rejects the "." operator inside
#: one. Nothing indexes this expression today — the streak's bound comes from
#: ``(definition_id, created_at, id)`` and the interruption filter is evaluated on
#: the handful of rows that seek touches — but keeping it index-shaped is what
#: makes indexing it later a migration rather than a rewrite.
#:
#: The ``CASE json_valid`` guard is not optional: ``json_extract`` raises
#: ``malformed JSON`` and fails the whole STATEMENT, so one unparseable blob would
#: take out health for every definition in a batch, or the streak read for the
#: whole drain. CASE evaluates lazily, so a malformed row degrades to "no interrupt
#: reason" — the same way this module's Python ``_json_loads`` idiom degrades.
INTERRUPT_REASON_SQL = (
    "CASE WHEN (json_valid(metadata_json) = 1) "
    "THEN json_extract(metadata_json, '$.interrupt_reason') END"
)


def _not_an_out_of_band_interruption() -> Any:
    """SQL for "this row is not an out-of-band interruption".

    MEMBERSHIP in ``RUN_INTERRUPTION_REASONS``, never ``interrupt_reason IS NOT
    NULL``. Nullness would also exclude ``no_terminal_result`` /
    ``refused_concurrent_turn`` / ``transport_unavailable`` / ``queue_hold_expired``,
    which are the ordinary per-fire failures this whole feature exists to surface.
    A missed schedule likewise ran no work and cannot suppress later execution failures.
    """

    reason = literal_column(INTERRUPT_REASON_SQL)
    missed = case(
        (func.json_valid(agent_runs.c.metadata_json) == 1,
         func.json_extract(agent_runs.c.metadata_json, "$.owed_failure_notice.schedule_missed")),
        else_=None,
    )
    return and_(
        or_(reason.is_(None), reason.notin_(sorted(RUN_INTERRUPTION_REASONS))),
        func.coalesce(missed, 0) != 1,
    )


def _is_a_definition_verdict() -> Any:
    """SQL for "this row's outcome is an outcome OF the definition it names".

    Shared by name across the health window, the streak scope and the last-success
    read, because those three answer one question -- how is this definition doing --
    and a row class excluded from one but not the others gives the same definition two
    different answers on two surfaces. See ``_NON_VERDICT_RUN_TYPES`` for the members.
    """
    bg = _background()

    return or_(
        agent_runs.c.run_type.is_(None),
        agent_runs.c.run_type.notin_(bg._NON_VERDICT_RUN_TYPES),
    )

#: Derived health, per definition. No new state: both counters come from one
#: indexed query over ``agent_runs``, so nothing has to be kept in sync or
#: backfilled.
HEALTH_FAILING = "failing"
HEALTH_DEGRADED = "degraded"
HEALTH_HEALTHY = "healthy"
#: What a definition reads when its own history cannot be classified — a malformed
#: ``metadata_json`` row, in practice. Distinct from ``healthy`` on purpose: a
#: health signal that cannot be computed must not read as a clean bill.
HEALTH_UNKNOWN = "unknown"

#: Durable provenance for the Agent Run queued by one Watch cycle. The Watch
#: definition owns waiter state while this value says which kind of follow-up the
#: Run is processing, so a failed reporting Turn cannot rewrite a waiter failure as
#: a detected event.
WATCH_HOOK_OUTCOME_METADATA_KEY = "watch_hook_outcome"
WATCH_HOOK_OUTCOME_EVENT = "event"
WATCH_HOOK_OUTCOME_WAITER_FAILURE = "waiter_failure"
WATCH_HOOK_OUTCOME_CIRCUIT_REPAIR = "circuit_repair"
#: A Watch that has kept retrying for long says so once (``core.watches``).
WATCH_HOOK_OUTCOME_RETRYING = "retrying"
# Like a waiting reminder this must not block the next event, but like a
# retirement it belongs to the failure owner, never to the success target.
WATCH_HOOK_OUTCOME_FAILURE_RETRY = "failure_retry"
WATCH_INFORMATIONAL_HOOKS = (WATCH_HOOK_OUTCOME_RETRYING, WATCH_HOOK_OUTCOME_FAILURE_RETRY)
WATCH_FAILURE_BACKOFF = "watch_failure_backoff"
#: The armed episode (``watch_lifetime_started_at``) a Watch's retrying notice was
#: sent for: once per activation, across supervisor restarts and store retries.
WATCH_RETRY_NOTICE_ACTIVATION_METADATA_KEY = "watch_retry_notice_activation"
#: When the current run of consecutive retries began (the first retrying cycle's
#: start); cleared by any other outcome and by a resume.
WATCH_RETRYING_SINCE_METADATA_KEY = "watch_retrying_since"
# Durable Watch admission state. These values move with the Agent Run outbox row,
# so the definition owns them instead of the in-memory supervisor.
WATCH_FOLLOW_UP_RUN_ID_METADATA_KEY = "watch_follow_up_run_id"
WATCH_RECENT_EVENT_TIMESTAMPS_METADATA_KEY = "watch_recent_event_timestamps"
WATCH_CIRCUIT_BREAKER_METADATA_KEY = "watch_circuit_breaker"
WATCH_LIFETIME_STARTED_AT_METADATA_KEY = "watch_lifetime_started_at"
#: What a Watch waits on when it is not a waiter command: an Avibe Agent job handle
#: (plan C-7, target kind ``job``). Lives in ``metadata_json`` so the definition needs
#: no schema change:
#: ``{"kind": "job", "job_id": "job_…", "state_dir": "<absolute job directory>",
#: "command": "<the command as the agent wrote it>"}``, plus ``exit_code`` and
#: ``released_at`` once the Watch has settled the job. A job Watch's waiter columns
#: (``command_json``, ``shell_command``) stay empty on disk, so nothing that reads them,
#: including a release without job targets, can run the command a second time; the
#: read model shows the target's command in ``shell_command`` instead.
WATCH_TARGET_METADATA_KEY = "watch_target"
WATCH_TARGET_KIND_JOB = "job"


def is_watch_failure_report(run_type: Any, metadata: Any) -> bool:
    return run_type == "watch" and isinstance(metadata, dict) and metadata.get(
        WATCH_HOOK_OUTCOME_METADATA_KEY
    ) in (WATCH_HOOK_OUTCOME_WAITER_FAILURE, WATCH_HOOK_OUTCOME_FAILURE_RETRY, WATCH_HOOK_OUTCOME_CIRCUIT_REPAIR)


def watch_job_target(metadata: Any) -> Optional[dict[str, Any]]:
    """The job target in a Watch's metadata, or ``None`` for a waiter-command Watch."""

    if not isinstance(metadata, dict):
        return None
    target = metadata.get(WATCH_TARGET_METADATA_KEY)
    if not isinstance(target, dict) or target.get("kind") != WATCH_TARGET_KIND_JOB:
        return None
    job_id = target.get("job_id")
    return target if isinstance(job_id, str) and job_id else None


def _watch_target_sql(field: str) -> Any:
    """``watch_target.<field>`` of a definition row, read in SQL; NULL for a malformed blob."""

    return case(
        (
            func.json_valid(run_definitions.c.metadata_json) == 1,
            func.json_extract(
                run_definitions.c.metadata_json,
                f"$.{WATCH_TARGET_METADATA_KEY}.{field}",
            ),
        ),
        else_=None,
    )


class JobWatchResumeRefused(RuntimeError):
    """A job Watch is never resumed: once paused or finished it owns no command."""

    code = "job_watch_not_resumable"

    def __init__(self) -> None:
        super().__init__("a Watch on a running command cannot be resumed once it is paused or finished")


def _job_watch_id(conn: Any, job_id: Any) -> Optional[str]:
    """The one lookup of a job's Watch (J6): live and removed rows, the oldest first."""

    if not isinstance(job_id, str) or not job_id:
        return None
    # SQLite matches 0123 only with literal JSON paths and predicate. Leave
    # the index optional so the same lookup works on a pre-upgrade home.
    existing = conn.execute(
        text(
            f"SELECT id FROM run_definitions WHERE {JOB_WATCH_OWNER_PREDICATE} "
            f"AND {JOB_WATCH_OWNER_KEY} = :job_id ORDER BY created_at, id LIMIT 1"
        ),
        {"job_id": job_id},
    ).scalar_one_or_none()
    return str(existing) if existing is not None else None


def watch_activation_unchanged(activation: str):
    """``run_definitions`` predicate: still the armed episode a cycle ran in."""
    return func.coalesce(
        func.json_extract(run_definitions.c.metadata_json, "$.watch_lifetime_started_at"), ""
    ) == activation


def _not_a_retrying_notice():
    """A Watch's retrying notice informs; it fences neither its next cycle nor its
    next report, read side or write side (#4015 review)."""
    return func.coalesce(
        func.json_extract(agent_runs.c.metadata_json, "$.watch_hook_outcome"), ""
    ).not_in(WATCH_INFORMATIONAL_HOOKS)


def watch_metadata_after_resume(
    metadata: dict[str, Any],
    *,
    resumed_at: str,
) -> dict[str, Any]:
    """Start a new armed episode while retaining the repair Run admission fence."""

    if watch_job_target(metadata) is not None:
        # The one refusal point for resuming, which every resume doorway reaches before
        # it writes. A job Watch is disabled only once it no longer owns its job: a
        # pause stops the command, and a report released it. Resuming would replay a
        # released result, or erase a pause the ownership sweep has yet to act on.
        raise JobWatchResumeRefused()
    updated = dict(metadata)
    updated.pop(WATCH_RECENT_EVENT_TIMESTAMPS_METADATA_KEY, None)
    updated.pop(WATCH_RETRYING_SINCE_METADATA_KEY, None)
    updated.pop(WATCH_FAILURE_BACKOFF, None)
    updated[WATCH_LIFETIME_STARTED_AT_METADATA_KEY] = resumed_at
    incident = updated.get(WATCH_CIRCUIT_BREAKER_METADATA_KEY)
    if isinstance(incident, dict) and incident.get("status") == "tripped":
        updated[WATCH_CIRCUIT_BREAKER_METADATA_KEY] = {
            **incident,
            "status": "resumed",
            "resumed_at": resumed_at,
        }
    return updated

#: The health window: the last N verdicts OR the last T hours, whichever is
#: shorter. Both bounds live in the ``WHERE``/``LIMIT`` of one query rather than
#: one of them in prose — bounded only by count, a definition that failed once and
#: then stopped firing would read ``failing`` forever with no user action able to
#: clear it.
HEALTH_WINDOW_RUNS = 10
HEALTH_WINDOW_HOURS = 72


def command_run_failure_policy(run_type: Any, metadata: Any) -> Optional[str]:
    """Use the Run's command/policy snapshot, never today's editable definition."""
    bg = _background()

    if run_type in {"scheduled", "task_run"} and isinstance(metadata, dict) and isinstance(
        metadata.get(bg.COMMAND_SNAPSHOT_METADATA_KEY), dict
    ):
        return str(metadata.get("on_failure") or "").strip().lower() or None
    return None


def command_failure_is_record_only(run_type: Any, metadata: Any) -> bool:
    return command_run_failure_policy(run_type, metadata) == "none"


def _owed_failure_notice_for_transition(
    run_id: str,
    *,
    run_type: str,
    status: Any,
    metadata: dict[str, Any],
    now: str,
) -> Optional[dict[str, Any]]:
    """The notice a terminal transition owes, or ``None`` when it owes nothing.

    Only a ``failed`` transition owes one. ``succeeded`` has nothing to report, and
    ``canceled`` is reserved for explicit user intent (``SETTLEMENT_TERMINAL_STATUS``
    maps only ``stopped`` there, and the guarded writers map a ``cancel_requested``
    row there) — telling a user their run failed because they stopped it is noise.

    An existing notice is never overwritten. Re-stamping would reset ``attempts``
    and resurrect a dead letter, so a row that already carries a notice keeps the
    one it has whatever later writer touches it.

    ``escalation_run_id`` SUPPRESSES the notice, the same shape of decision
    ``_callback_parent_owns_failure_notice`` makes: a command definition configured
    with ``--on-failure agent`` already had one Agent turn queued -- carrying the
    failure report -- in the SAME transaction that stamped its definition, so a notice
    as well is the identical failure told twice, once as a report and once as an alert.

    ACCEPTED CRASH WINDOW, stated rather than hidden. The escalation is durable before
    this settle runs, and the marker only reaches the run row here, so a teardown
    between the atomic stamp+enqueue and this settle loses the marker: the escalation
    still fires AND a notice is stamped. That is the deliberate direction -- both,
    never neither. A cross-row lookup ("does some queued run name me as its parent?")
    would close the duplicate at the cost of the never-silent bias, and the duplicate
    is the cheaper failure.

    A teardown canceling the escalation before settlement ordinarily cancels its
    bound parent too. A provenance-only creator is different: its Session teardown
    records the id of the unavailable report so the still-running, unbound command
    can owe a fallback if it actually settles failed. A user canceling a Run directly
    is still declining that report; that is not Session teardown.
    """
    bg = _background()

    if (bg.normalize_run_status(status) != "failed" or metadata.get("outage_action_summary")
            or metadata.get("quota_event") in ("waiting", "stopped")):
        return None
    existing = metadata.get(OWED_FAILURE_NOTICE_KEY)
    if isinstance(existing, dict) and str(existing.get("state") or "").strip():
        return None
    if command_failure_is_record_only(run_type, metadata) or metadata.get("quiet_command_run_id") == run_id:
        return None
    escalation_id = str(metadata.get("escalation_run_id") or "").strip()
    if escalation_id and metadata.get("unavailable_escalation_run_id") != escalation_id:
        # An escalation is the report, unless its owner's teardown withdrew it.
        return None
    reason = str(metadata.get("interrupt_reason") or "").strip() or None
    turn_notification = metadata.get("turn_failure_notification")
    turn_notification = (
        dict(turn_notification) if isinstance(turn_notification, dict) else {}
    )
    turn_failure_id = str(turn_notification.get("failure_id") or "").strip()
    has_turn_notification = bool(turn_failure_id)
    # ``turn_id`` is broad execution provenance. It becomes notification ownership
    # only when the terminal output also carries the explicit Turn-failure contract.
    # A direct error result (for example the disabled OpenCode question tool) has a
    # Turn id but no separate notification; admitting it here would stamp every linked
    # Run as an ownerless Turn fallback and bypass ordinary definition suppression.
    turn_id = (
        str(metadata.get("turn_id") or "").strip() or None
        if has_turn_notification
        else None
    )
    fallback_run_id = (
        str(turn_notification.get("fallback_run_id") or "").strip()
        if has_turn_notification
        else ""
    )
    participant_run_ids = list(
        dict.fromkeys(
            run_id
            for value in (
                metadata.get(bg.TURN_PARTICIPANT_RUN_IDS_METADATA_KEY)
                if isinstance(
                    metadata.get(bg.TURN_PARTICIPANT_RUN_IDS_METADATA_KEY), list
                )
                else []
            )
            if (run_id := str(value or "").strip())
        )
    )
    return {
        "state": NOTICE_PENDING,
        "attempts": 0,
        # ALWAYS an instant, never ``None``. A nullable column forces the query into
        # ``(x IS NULL OR x <= now)``, and a disjunction cannot be an index range
        # term — which is how the backoff stayed unindexed while the plan still
        # named the index. ``now`` means "eligible immediately".
        "next_attempt_at": now,
        # Run-derived so two drain passes over the same row produce ONE identity,
        # and so the identity is available at drain time at all: deriving it from
        # whatever context a pass happens to build would key it off a per-pass
        # ``task_execution_id`` — or off ``uuid4`` when the rebuild supplies none —
        # and re-send the notice every tick.
        #
        # WHICH run-derived form matters, and the two lanes need different ones.
        #
        # An ordinary failure reuses the bare run id, because that is exactly what
        # the LIVE path's ``_failure_identity`` resolves to (it prefers
        # ``task_execution_id``, which ``_build_context`` sets to the run id). A
        # different spelling here would produce a different ``native_message_id``,
        # so the drain's ``agent_message_exists`` lookup could not see a
        # notification the live path had already delivered — and would send a
        # second one for the same failure, defeating the dedup the whole receipt
        # protocol rests on.
        #
        # An interruption must NOT collide with that. A run terminalized out of band
        # may already carry an ordinary backend-failure notice against the same
        # execution, and a shared identity would let the dedup silently swallow the
        # D1 notice telling the user a deploy killed their run — the notices that
        # matter most, lost to the mechanism meant to prevent duplicates.
        #
        # Which lane this is comes from MEMBERSHIP in ``RUN_INTERRUPTION_REASONS``,
        # never from the presence of a reason. ``interrupt_reason`` is the general
        # marker for "terminalized by something other than its own backend result",
        # and its commonest values — ``no_terminal_result``,
        # ``refused_concurrent_turn``, ``transport_unavailable``,
        # ``queue_hold_expired`` — are ordinary per-fire verdicts that belong in the
        # suppressed failure lane. Minting ``interrupt:{run}:{reason}`` for those gave
        # them an identity the live path never uses, and since the drain's id is
        # AUTHORITATIVE that is one duplicate notification per failure.
        "failure_id": (
            f"interrupt:{run_id}:{reason}"
            if reason in RUN_INTERRUPTION_REASONS
            else (turn_failure_id or run_id)
        ),
        # A Turn is the user-visible failure owner. Every accepted Run keeps its
        # own terminal audit row, while this shared identity and elected fallback
        # owner prevent those rows from becoming duplicate messages.
        "turn_id": turn_id,
        "turn_notification_delivered": bool(turn_notification.get("delivered")),
        **({"dispatcher_owned_start_failure": True} if turn_notification.get("dispatcher_owned_start_failure") is True else {}),
        **({"harness_failure_origin_run_id": origin} if (origin := turn_notification.get("harness_failure_origin_run_id")) else {}),
        "turn_notification_ack_evidence": turn_notification.get("ack_evidence"),
        **({'error_kind': turn_notification['error_kind']} if 'error_kind' in turn_notification else {}),
        **(
            {"local_error_detail": turn_notification["local_error_detail"]}
            if isinstance(turn_notification.get("local_error_detail"), str)
            else {}
        ),
        "turn_fallback_run_id": fallback_run_id or None,
        bg.TURN_PARTICIPANT_RUN_IDS_METADATA_KEY: participant_run_ids if turn_id else [],
        # Optional, and only ever a copy selector. The lane a notice belongs to is
        # decided from this value's membership in ``RUN_INTERRUPTION_REASONS``, not
        # from its presence.
        "interrupt_reason": reason,
        "error": None,
        "ack_evidence": None,
        "stamped_at": now,
    }


def _report_still_needs_handoff(session_id: str) -> Any:
    """Shared teardown predicate: neither user cancellation nor a native write is refusal."""
    bg = _background()
    from storage.delivery_states import RUN_CANCEL_RETIRE_STATES

    return and_(
        agent_runs.c.session_id == session_id,
        agent_runs.c.status.in_(bg.TEARDOWN_CONDEMNED_RUN_STATUSES),
        func.coalesce(agent_runs.c.cancel_requested, 0) == 0,
        or_(agent_runs.c.delivery_id.is_(None), exists().where(
            message_deliveries.c.id == agent_runs.c.delivery_id,
            message_deliveries.c.session_id == session_id,
            message_deliveries.c.state.in_(RUN_CANCEL_RETIRE_STATES),
        )),
    )


def fail_unadmitted_reports_for_session_teardown(conn: Any, session_id: str, *, now: str) -> list[str]:
    """Fail unadmitted reports and return Watch handoffs still owned by a Turn.

    Teardown bars new admissions. For an in-flight Watch report only the exact
    receipt can decide acceptance vs. fallback; don't turn archive into a user
    cancellation before it arrives. Never exempt an existing cancel request.
    Both teardown callers already hold the SQLite writer.
    """
    from storage.delivery_states import DELIVERY_STATE_MATRIX

    bg = _background()
    unresolved = tuple(s for s, policy in DELIVERY_STATE_MATRIX.items() if policy.run_cancel == "turn_owner")
    in_flight = conn.execute(
        select(agent_runs.c.id, agent_runs.c.metadata_json)
        .join(message_deliveries, message_deliveries.c.id == agent_runs.c.delivery_id)
        .where(agent_runs.c.session_id == session_id, message_deliveries.c.session_id == session_id,
               agent_runs.c.run_type == "watch", agent_runs.c.status.in_(bg.TEARDOWN_CONDEMNED_RUN_STATUSES),
               func.coalesce(agent_runs.c.cancel_requested, 0) == 0, message_deliveries.c.state.in_(unresolved))
    ).mappings()
    turn_owned = [row["id"] for row in in_flight
                  if is_watch_failure_report("watch", _decoded_failure_notice_metadata(row["metadata_json"]))]
    rows = conn.execute(
        select(agent_runs.c.id, agent_runs.c.run_type, agent_runs.c.source_kind,
               agent_runs.c.parent_run_id, agent_runs.c.metadata_json)
        .where(_report_still_needs_handoff(session_id),
               or_(agent_runs.c.run_type == "watch", agent_runs.c.source_kind == "harness_failure_report"))
    ).mappings().all()
    failed = []
    for row in rows:
        metadata = _decoded_failure_notice_metadata(row["metadata_json"]) or {}
        if row["source_kind"] != "harness_failure_report" and not is_watch_failure_report(row["run_type"], metadata):
            continue
        values = dict(status="failed", completed_at=now, updated_at=now,
                      error=metadata.get("watch_failure_detail") or "delivery_target_missing")
        bg._merge_owed_failure_notice(
            values, conn=conn, run_id=row["id"], run_type=row["run_type"], status="failed",
            source_kind=row["source_kind"], parent_run_id=row["parent_run_id"],
            row_metadata_json=row["metadata_json"], now=now,
        )
        conn.execute(update(agent_runs).where(agent_runs.c.id == row["id"]).values(**values))
        failed.append(row["id"])
    if failed:
        bg._defer_run_ids_updated_from_connection(conn, failed)
    return turn_owned


def rearm_notices_for_escalations_canceled_with_session(
    conn: Any, session_id: str, *, now: str
) -> list[str]:
    """Give a failed command fire its notice back when teardown kills its escalation.

    An ``--on-failure agent`` fire suppresses its own failure notice because the
    escalation turn IS the report (``_owed_failure_notice_for_transition``). Session
    teardown then cancels every not-yet-terminal run bound to the session -- the
    escalation among them -- and a ``canceled`` run owes nothing. Without this, the
    failure ends up with NO turn and NO notice: the exactly-one-of invariant broken in
    the silent direction, which is the one direction the design refuses. The accepted
    crash window biases towards BOTH reports; this must not bias towards neither.

    A report already accepted by its owner needs no fallback. A scheduler claim,
    on the other hand, can still be awaiting native admission when teardown starts.

    MUST be called inside the SAME transaction as the cancel it compensates for. Two
    commits are not one decision: a teardown that committed the cancel and then failed
    here would leave exactly the silence this closes.

    ``escalation_run_id`` is deliberately LEFT on the parent. It is the audit trail of
    what was attempted, and the row is then honest about both facts -- it escalated,
    the escalation died, a notice is owed. Returns the parents it re-armed.
    """
    bg = _background()

    normalized = str(session_id or "").strip()
    if not normalized:
        return []
    doomed = (
        conn.execute(
            select(agent_runs.c.id, agent_runs.c.parent_run_id)
            .where(_report_still_needs_handoff(normalized), agent_runs.c.run_type == "task_escalation")
        )
        .all()
    )
    rearmed: list[str] = []
    for escalation_id, raw_parent_id in doomed:
        parent_id = str(raw_parent_id or "").strip()
        if not parent_id:
            continue
        parent = (
            conn.execute(
                select(agent_runs.c.status, agent_runs.c.metadata_json)
                .where(agent_runs.c.id == parent_id)
                .limit(1)
            )
            .mappings()
            .first()
        )
        if parent is None:
            continue
        metadata = bg._json_loads(parent["metadata_json"], {})
        if not isinstance(metadata, dict):
            continue
        if bg.normalize_run_status(parent["status"]) in {"running", "queued"}:
            # A creator-owned escalation can target a different Session than the
            # command fire. Teardown cancels the child but not that parent, whose
            # terminal write can still be carrying the original escalation id.
            conn.execute(update(agent_runs).where(agent_runs.c.id == parent_id).values(
                metadata_json=func.json_set(agent_runs.c.metadata_json, "$.unavailable_escalation_run_id", escalation_id),
            ))
            continue
        # The marker is withheld from the BUILDER, not from the row: it exists only to
        # suppress this notice in favour of a turn that is being canceled in this very
        # transaction, so for the purpose of deciding what is owed it no longer applies.
        # Everything else is passed through untouched so the interruption/failure lane
        # still picks the identity the live path would have used.
        notice = _owed_failure_notice_for_transition(
            parent_id,
            run_type="scheduled",
            status=parent["status"],
            metadata={
                key: value
                for key, value in metadata.items()
                if key != "escalation_run_id"
            },
            now=now,
        )
        if notice is None:
            # Not a failure, or it already owes one. Either way nothing is missing.
            continue
        metadata[OWED_FAILURE_NOTICE_KEY] = notice
        conn.execute(
            update(agent_runs)
            .where(agent_runs.c.id == parent_id)
            .values(metadata_json=bg._json_dumps(metadata), updated_at=now)
        )
        rearmed.append(parent_id)
    if rearmed:
        bg._defer_run_ids_updated_from_connection(conn, rearmed)
    return rearmed


def _callback_parent_owns_failure_notice(
    conn: Any,
    *,
    source_kind: Any,
    parent_run_id: Any,
) -> bool:
    """Whether a callback child's parent already owns the user-visible notice."""
    bg = _background()

    if str(source_kind or "").strip() != "callback":
        return False
    parent_id = str(parent_run_id or "").strip()
    if not parent_id:
        return False
    raw_metadata = conn.execute(
        select(agent_runs.c.metadata_json).where(agent_runs.c.id == parent_id).limit(1)
    ).scalar_one_or_none()
    metadata = bg._json_loads(raw_metadata, {})
    notice = metadata.get(OWED_FAILURE_NOTICE_KEY) if isinstance(metadata, dict) else None
    return isinstance(notice, dict) and bool(str(notice.get("state") or "").strip())


def _decoded_failure_notice_metadata(raw: Any) -> Optional[dict[str, Any]]:
    """Return the writable metadata object used by every notice owner decision."""
    bg = _background()

    if isinstance(raw, (bytes, bytearray)):
        raw = bytes(raw).decode("utf-8", "replace")
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return {}
    decoded = bg._json_loads(raw if isinstance(raw, str) else None, None)
    return decoded if isinstance(decoded, dict) else None


def _run_can_own_failure_notice(
    conn: Any,
    row: Any,
    *,
    turn_id: str,
    will_settle_failed: bool,
) -> bool:
    """Whether this transaction leaves the Run owning this Turn's notice."""

    metadata = _decoded_failure_notice_metadata(row["metadata_json"])
    if metadata is None:
        return False
    existing = metadata.get(OWED_FAILURE_NOTICE_KEY)
    if isinstance(existing, dict) and str(existing.get("state") or "").strip():
        return bool(turn_id) and (
            str(existing.get("turn_id") or "").strip() == turn_id
        )
    if not will_settle_failed:
        return False
    if command_failure_is_record_only(row["run_type"], metadata):
        return False
    if metadata.get("quiet_command_run_id") == row["id"]:
        return False
    escalation_id = str(metadata.get("escalation_run_id") or "").strip()
    if escalation_id and metadata.get("unavailable_escalation_run_id") != escalation_id:
        return False
    return not _callback_parent_owns_failure_notice(
        conn,
        source_kind=row["source_kind"],
        parent_run_id=row["parent_run_id"],
    )


def _merge_owed_failure_notice(
    values: dict[str, Any],
    *,
    conn: Any,
    run_id: str,
    run_type: str,
    status: Any,
    source_kind: Any,
    parent_run_id: Any,
    row_metadata_json: Any,
    extra_metadata: Optional[dict[str, Any]] = None,
    now: str,
) -> None:
    """Fold the owed notice into the ``metadata_json`` an UPDATE is about to write.

    In-place on ``values`` so the stamp rides the SAME statement that transitions
    the status. A stamp written by a second UPDATE could be lost to a crash between
    the two, which is the whole failure mode the durable notice exists to close.

    Takes the RAW COLUMN, not a decoded dict, because the decode is a decision this
    choke point has to make rather than inherit. Every caller used to hand it
    ``_json_loads(row["metadata_json"], {})`` and the fallback here turned anything
    that was not a dict into ``{}``, so settling a row whose blob is unparseable — or
    valid JSON that is not an object — REPLACED the column with just the notice.
    Whatever those bytes were is not this feature's to destroy.

    So an unreadable blob is READ-ONLY here: empty or NULL is a fresh ``{}`` base as
    before, and anything non-empty that will not decode to an object skips the
    metadata write ENTIRELY while the caller's terminal status/error/completed_at
    transition still commits. The same answer the three precedents on this path
    already give — the binding stamp refuses malformed rows through ``json_valid``,
    ``update_owed_failure_notice`` returns ``None`` when the metadata is not a dict,
    and ``list_owed_failure_notices`` excludes them ("a row whose metadata will not
    parse cannot hold a readable notice anyway").

    RESIDUAL, stated rather than hidden: such a row settles ``failed`` and never owes
    a notice, so its failure is visible in the run list and in derived health but is
    never delivered as a message. That was ALREADY true — the eligibility query
    excludes malformed rows, so a notice written here would have been durable and
    unreachable — and it is the direction every other reader on this path chose.
    """
    bg = _background()

    merged = _decoded_failure_notice_metadata(row_metadata_json)
    if merged is None:
        logger.warning(
            "run %s has unreadable metadata_json; settling it without touching the "
            "column, so it records no owed failure notice",
            run_id,
        )
        return
    if extra_metadata:
        merged.update(extra_metadata)
    notice = None
    if not _callback_parent_owns_failure_notice(
        conn,
        source_kind=source_kind,
        parent_run_id=parent_run_id,
    ):
        notice = _owed_failure_notice_for_transition(
            run_id,
            run_type=run_type,
            status=status,
            metadata=merged,
            now=now,
        )
    # Participant membership belongs to the notice snapshot, not as a second
    # top-level metadata contract. Deferred settlement reads its local copy before
    # reaching this writer.
    merged.pop(bg.TURN_PARTICIPANT_RUN_IDS_METADATA_KEY, None)
    if notice is None and not extra_metadata:
        return
    if notice is not None:
        merged[OWED_FAILURE_NOTICE_KEY] = notice
    values["metadata_json"] = bg._json_dumps(merged)


_ACK_EVIDENCE_PRIORITY = {"": 0, "delivery_only": 1, "receipt": 2}


def _merge_replayed_turn_delivery_evidence(
    conn: Any,
    *,
    run_id: str,
    row: Any,
    incoming_status: Any,
    provenance: Optional[dict[str, Any]],
    now: str,
) -> bool:
    """Promote same-Turn delivery evidence without resetting a terminal notice."""
    bg = _background()

    notification = (
        provenance.get("turn_failure_notification")
        if isinstance(provenance, dict)
        else None
    )
    turn_id = str((provenance or {}).get("turn_id") or "").strip()
    if (
        not turn_id
        or not isinstance(notification, dict)
        or not bool(notification.get("delivered"))
    ):
        return False
    normalized_incoming_status = bg.normalize_run_status(incoming_status)
    current = row
    for final_attempt in (False, True):
        if bg.normalize_run_status(current["status"]) != normalized_incoming_status:
            return False
        raw_metadata = current["metadata_json"]
        metadata = _decoded_failure_notice_metadata(raw_metadata)
        if metadata is None:
            return False
        notice = metadata.get(OWED_FAILURE_NOTICE_KEY)
        if not isinstance(notice, dict) or str(notice.get("turn_id") or "").strip() != turn_id:
            return False
        incoming_ack = str(notification.get("ack_evidence") or "").strip()
        current_ack = str(notice.get("turn_notification_ack_evidence") or "").strip()
        merged_ack = current_ack
        if _ACK_EVIDENCE_PRIORITY.get(incoming_ack, 1 if incoming_ack else 0) > (
            _ACK_EVIDENCE_PRIORITY.get(current_ack, 1 if current_ack else 0)
        ):
            merged_ack = incoming_ack
        if bool(notice.get("turn_notification_delivered")) and merged_ack == current_ack:
            return False
        merged_notice = dict(notice)
        merged_notice["turn_notification_delivered"] = True
        if merged_ack:
            merged_notice["turn_notification_ack_evidence"] = merged_ack
        metadata[OWED_FAILURE_NOTICE_KEY] = merged_notice
        updated = conn.execute(
            update(agent_runs)
            .where(agent_runs.c.id == run_id)
            .where(agent_runs.c.metadata_json == raw_metadata)
            .where(
                agent_runs.c.status.in_(
                    bg._status_query_values(normalized_incoming_status)
                )
            )
            .values(metadata_json=bg._json_dumps(metadata), updated_at=now)
        )
        if updated.rowcount:
            return True
        if final_attempt:
            return False
        current = (
            conn.execute(
                select(
                    agent_runs.c.status,
                    agent_runs.c.metadata_json,
                )
                .where(agent_runs.c.id == run_id)
                .limit(1)
            )
            .mappings()
            .first()
        )
        if current is None:
            return False
    return False


class _BackgroundFailureNoticeMixin:
    # --- owed failure notices -------------------------------------------------

    def list_owed_failure_notices(
        self,
        *,
        limit: int = 20,
        now: Optional[str] = None,
        after: tuple[str, str, str] | None = None,
    ) -> list[dict[str, Any]]:
        """Runs owing a user-visible failure notice whose backoff has elapsed.

        Ordered by ``(created_at, id)`` so the drain sees a streak's earliest row
        first and the canonical choice is deterministic.

        **Eligibility is decided in SQL, before the limit.** An earlier revision
        filtered the notice state in Python and argued there was no filter-after-LIMIT
        hazard because the limit applied after ordering. That was right about
        correctness and silent about cost, which is the part that mattered: with no
        state predicate and no SQL ``LIMIT``, the steady state — every historical
        failure already ``sent``/``skipped``/``failed`` — made this tick scan and
        JSON-decode the ENTIRE failed-run history every two seconds to return an empty
        list, at a cost growing without bound over the database's lifetime.

        ``json_valid`` guards the extraction inside a ``CASE``, for the same reason as
        the health window and with a sharper consequence: ``json_extract`` raises
        ``malformed JSON`` and fails the whole STATEMENT, so one unparseable blob would
        stop the drain finding ANY owed notice — every failure notification in the
        system silenced by a single bad row. A row whose metadata will not parse cannot
        hold a readable notice anyway, so it is excluded rather than rescued.

        The Python re-check below is kept as a second layer: it tolerates a notice
        stored as something other than a dict, and it is now cheap because only
        eligible rows reach it. It may only re-decide rows whose BLOB CHANGED between
        the seek and the read — it may never be narrower than the predicate above.
        Narrower means a row that is selected inside the limit and dropped outside it,
        with no state transition to stop it being selected again: a permanent hole in
        the batch. ``owed_notice_eligible`` is therefore normalized to the comparison
        SQLite makes here, storage classes and all.
        """
        bg = _background()

        instant = now or bg._utc_now_iso()
        owed: list[dict[str, Any]] = []
        # Literal SQL, NOT a composed ``case(...)``: SQLAlchemy renders the ``1`` and
        # the JSON path as BOUND PARAMETERS, and SQLite cannot match an index
        # expression against a query expression containing binds. The composed form
        # produced a correct result and silently kept the full scan — the index was
        # built, ignored, and nothing said so.
        #
        # These strings must stay byte-identical to the migration's; the query-plan
        # test fails if they drift, which is what keeps the duplication honest.
        notice_state = literal_column(OWED_NOTICE_STATE_SQL)
        notice_kind = literal_column(OWED_NOTICE_KIND_SQL)
        next_attempt_at = literal_column(OWED_NOTICE_NEXT_ATTEMPT_SQL)
        stmt = (
            # Both ordinary terminal VERDICTS, not just ``failed``. A binding-change notice is
            # stamped on the run that recovered the binding, and when the rebound
            # retry works that run settles ``succeeded`` — filtering on ``failed``
            # made the notice durable and permanently unreachable, which is the
            # silent-replacement bug this widening exists to close.
            #
            # ``canceled`` is admitted only for that same notice kind. Stop can land
            # AFTER the rebind and its notice commit but before terminal settlement;
            # the rebind still happened, its durable marker prevents a later restamp,
            # and excluding the row would strand the pending notice forever. Ordinary
            # canceled runs still owe nothing and remain outside the drain.
            #
            # Free of cost and of plan risk: ``ix_agent_runs_owed_notice`` indexes
            # ``(state, next_attempt_at, created_at, id)`` and NOT ``status``, so the
            # seek is on the notice state either way and ``status``/``kind`` stay a
            # post-filter over the handful of rows that actually own a pending notice.
            select(agent_runs)
            .where(
                or_(
                    agent_runs.c.status.in_(
                        [*bg._status_query_values("failed"), *bg._status_query_values("succeeded")]
                    ),
                    and_(
                        agent_runs.c.status.in_(bg._status_query_values("canceled")),
                        notice_kind == NOTICE_KIND_BINDING_CHANGE,
                    ),
                )
            )
            .where(
                or_(
                    agent_runs.c.run_type.is_(None),
                    agent_runs.c.run_type != bg._WATCH_RUNTIME_RUN_TYPE,
                )
            )
            .where(notice_state == NOTICE_PENDING)
            # A pure range term, so the index can CONSTRAIN it instead of the engine
            # filtering every pending entry per row. ISO-8601 in UTC sorts
            # lexicographically, which every other timestamp comparison here relies on.
            .where(next_attempt_at <= instant)
            # Ordered on the index prefix, so there is no temp sort AND the LIMIT can
            # short-circuit. Batch order is not load-bearing for correctness — the
            # canonical notice is chosen by ``failure_streak_decision``, not by arrival
            # order — and least-recently-deferred-first is the fairer sequence anyway.
            .order_by(next_attempt_at, agent_runs.c.created_at, agent_runs.c.id)
        )
        if after is not None:
            stmt = stmt.where(
                tuple_(next_attempt_at, agent_runs.c.created_at, agent_runs.c.id)
                > tuple_(str(after[0]), str(after[1]), str(after[2]))
            )
        stmt = stmt.limit(max(1, limit))
        with self.engine.connect() as conn, conn.execute(stmt) as result:
            for row in result.mappings():
                notice = bg._json_loads(row["metadata_json"], {})
                notice = notice.get(OWED_FAILURE_NOTICE_KEY) if isinstance(notice, dict) else None
                # The same predicate the delivery pass re-checks before it claims, so
                # the listing and the claim cannot disagree about what "eligible" is.
                # A row whose wait has not elapsed is skipped rather than delivered,
                # which is what keeps a failing transport from firing every 2 s — and,
                # since a claimant's lease is written to the same field, what keeps a
                # second owner out of a delivery already in flight.
                if not owed_notice_eligible(notice, instant):
                    continue
                owed.append(self._run_from_row(row))
                if len(owed) >= max(1, limit):
                    break
        return owed

    def next_owed_failure_notice_at(self, *, now: Optional[str] = None) -> Optional[str]:
        """Earliest future retry deadline for an otherwise deliverable notice."""
        bg = _background()

        instant = now or bg._utc_now_iso()
        notice_state = literal_column(OWED_NOTICE_STATE_SQL)
        notice_kind = literal_column(OWED_NOTICE_KIND_SQL)
        next_attempt_at = literal_column(OWED_NOTICE_NEXT_ATTEMPT_SQL)
        stmt = (
            select(next_attempt_at)
            .where(
                or_(
                    agent_runs.c.status.in_(
                        [*bg._status_query_values("failed"), *bg._status_query_values("succeeded")]
                    ),
                    and_(
                        agent_runs.c.status.in_(bg._status_query_values("canceled")),
                        notice_kind == NOTICE_KIND_BINDING_CHANGE,
                    ),
                )
            )
            .where(
                or_(
                    agent_runs.c.run_type.is_(None),
                    agent_runs.c.run_type != bg._WATCH_RUNTIME_RUN_TYPE,
                )
            )
            .where(notice_state == NOTICE_PENDING)
            .where(next_attempt_at > instant)
            .order_by(next_attempt_at)
            .limit(1)
        )
        with self.engine.connect() as conn:
            value = conn.execute(stmt).scalar_one_or_none()
        return str(value) if value else None

    def stamp_binding_change_notice(
        self,
        run_id: str,
        *,
        task_id: str,
        signature: str,
        action: str,
        reason: str,
        previous_session_id: Optional[str],
        new_session_id: Optional[str],
        settings_preserved: bool,
        now: Optional[str] = None,
        _conn: Any = None,
    ) -> Optional[dict[str, Any]]:
        """Owe the user a notice about a session binding that was replaced.

        The one notice a TERMINAL TRANSITION cannot stamp. Every other owed notice is
        folded into the UPDATE that moves a run to ``failed``
        (``_merge_owed_failure_notice``), which is what makes a settlement path added
        later inherit it for free. A rebind whose retry SUCCEEDS produces no failed
        transition at all — ``error`` is ``None`` and the row settles ``succeeded`` —
        so the news that the user's pinned session was swapped had no writer and no
        reader. This is that writer, and it is deliberately the only one. The normal
        caller commits this notice and the definition's durable dedup marker in the
        same transaction, so neither effect can survive without the other.

        Everything downstream is unchanged. The blob has the same shape as a failure
        notice plus an additive ``kind``/``binding``, so the drain's receipt, backoff
        and dead-letter protocol carries it without a parallel path.

        Identity is ``binding:{task_id}:{signature}`` — the transition's own key, not
        the run's. A rebind that somehow re-stamps against a later run therefore
        collides on the notification the user already has, rather than sending a
        second one; and it can never collide with the bare run id an ordinary backend
        failure uses for the SAME run, which is the mistake the interruption lane
        already had to be taught (see ``_owed_failure_notice_for_transition``).

        Never over an existing notice: a genuine failure notice on this row outranks
        the binding news, and re-stamping would reset ``attempts`` and resurrect a
        dead letter.

        And never onto a run something else TERMINALIZED in the meantime. This is the
        one owed-notice writer with no terminal transition to ride — it runs on a live
        run, before ``complete()`` — so its read and its write are two statements, and
        under pysqlite ``engine.begin()`` holds no lock across the first (no ``BEGIN``
        is emitted for a bare SELECT; see ``upsert_definition_in_connection`` and
        ``update_owed_failure_notice``). Round 7 audited this stamp and excused it as
        "a pre-read stamp", which was right about the ORDER and wrong about the
        CONNECTION: a second one can settle the row in that gap, and there are three
        damage directions — two the CAS must refuse, and one it must NOT.

        * The terminal writer settles ``failed`` and stamps its OWN failure notice in
          the same UPDATE (``_merge_owed_failure_notice``), and the whole-blob write
          this used to issue put the binding blob over the top — the user told their
          session was swapped and never told the run failed.
        * The row settles ``canceled`` before this CAS, so the stamp is refused: a Stop
          that already won outranks binding news. This is distinct from Stop landing
          AFTER the stamp committed. In that later ordering the rebind already happened
          and its marker prevents a restamp, so ``list_owed_failure_notices`` admits
          canceled rows carrying this specific notice kind.
        * The row settles ``succeeded`` — the ORDINARY outcome of the rebind this
          notice exists for — and a status CAS that refuses here loses the notice
          PERMANENTLY rather than deferring it. A successful settlement writes no
          notice of its own, so the slot is left empty. The store-level method also
          remains correct when called outside the combined marker transaction: refusing
          this direction would silently lose the news that the pinned session changed.

        So the read is re-asserted in the WHERE clause — the status the SELECT saw,
        verbatim, no cancellation request, plus ``owed_notice_absent()`` — and the
        loss is read off ``rowcount``, the ``DefinitionWriteExpectation`` idiom
        ``update_owed_failure_notice`` already follows. ``json_set`` rather than a
        composed blob for the same atomicity reason one level down: the run is LIVE
        here, so sibling metadata
        keys are being written concurrently (the sweep's ``interrupt_reason``, the
        settler's ``ok`` marker), and a status+notice CAS over a whole-blob write
        would still clobber whichever of those landed in the gap. Only the one key
        this method owns is written.

        A lost CAS then re-reads the row ONCE and decides on the WINNER's status. The
        policy is TOTAL over the terminal statuses, so no outcome falls through to an
        accidental default:

        ================ ==================================================
        winner           outcome
        ================ ==================================================
        ``failed``       refuse — its own failure notice owns the slot and
                         outranks this news
        ``canceled``     refuse — the user's Stop won before this stamp;
                         only a binding notice committed before a later
                         Stop is admitted by the drain
        ``succeeded``    STAMP — no other writer owes anything, the slot is
                         legitimately owed, and
                         ``list_owed_failure_notices`` selects ``succeeded``
                         precisely to carry it
        anything else    refuse — still live (nothing terminalized, so the
                         loss was the notice slot or a malformed blob),
                         slot occupied, or unreadable metadata
        ================ ==================================================

        EXACTLY ONE retry, and the reason is CONVERGENCE rather than luck. It is NOT
        that the first no-op UPDATE holds a write lock — an UPDATE that matches zero
        rows may never escalate to RESERVED, so nothing here can be argued from lock
        acquisition. It is that ``succeeded`` is TERMINAL to every GUARDED writer:
        ``settle_run_terminal`` and the rest of the terminal set are conditioned on a
        non-terminal status, so none of them can move the row once the re-read sees
        ``succeeded``, and the retry's status predicate cannot go stale a second time.
        The notice slot is equally settled: another stamp on this run sees the occupied
        slot, and no terminal transition remains to stamp a failure notice.
        The remaining writer that can touch this row is a sibling-key ``json_set`` (the
        sweep's ``interrupt_reason``), which changes neither the status nor the slot and
        so cannot make the retry lose.

        Not claimed: that the status is IMMUTABLE. ``update_run_status`` writes by id
        with no status predicate, and the cancel-bookkeeping and requeue paths reach it
        (``mark_run_canceled``, ``requeue``); on an already-terminal row that is a
        caller bug, but it is reachable prose-wise and the argument must not pretend
        otherwise. It is harmless HERE either way: such a write inside this window
        moves the status off the re-read value, the retry's CAS matches zero rows, and
        the method returns ``None``. The failure mode of a broken invariant is a lost
        notice, never a notice mis-stamped onto a row that moved — so a second failure
        would mean something upstream is wrong, not that a third attempt would help.
        """
        bg = _background()

        instant = now or bg._utc_now_iso()
        transaction = nullcontext(_conn) if _conn is not None else self.engine.begin()
        with transaction as conn:
            row = conn.execute(
                select(agent_runs).where(agent_runs.c.id == run_id).limit(1)
            ).mappings().first()
            if not row:
                return None
            if bool(row["cancel_requested"]) or bg.normalize_run_status(row["status"]) == "canceled":
                return None
            metadata = bg._json_loads(row["metadata_json"], {})
            if not isinstance(metadata, dict):
                return None
            existing = metadata.get(OWED_FAILURE_NOTICE_KEY)
            if isinstance(existing, dict) and str(existing.get("state") or "").strip():
                return None
            notice = {
                "state": NOTICE_PENDING,
                "attempts": 0,
                # Always an instant, never ``None`` — see the eligibility expressions.
                "next_attempt_at": instant,
                "failure_id": f"binding:{task_id}:{signature}",
                "kind": NOTICE_KIND_BINDING_CHANGE,
                # No interruption: the lane is decided by ``kind``, and leaving this
                # ``None`` keeps ``is_interruption`` answering the same question it
                # always did rather than becoming a two-meaning field.
                "interrupt_reason": None,
                "binding": {
                    "task_id": task_id,
                    "action": action,
                    "reason": reason,
                    "previous_session_id": previous_session_id,
                    "new_session_id": new_session_id,
                    "settings_preserved": bool(settings_preserved),
                },
                "error": None,
                "ack_evidence": None,
                "stamped_at": instant,
            }
            # ``coalesce`` so a row that has never carried metadata is stamped rather
            # than refused: ``json_set(NULL, …)`` is NULL, which would erase the column.
            # ``json_valid`` over the SAME expression so a MALFORMED blob is refused
            # instead of raising ``malformed JSON`` out of the rebind path — the write-time
            # half of the discipline ``OWED_NOTICE_STATE_SQL`` documents (HFR-084). Refused
            # rather than repaired: the previous whole-blob write silently replaced an
            # unreadable blob with a fresh one, discarding whatever else was in it.
            metadata_source = func.coalesce(agent_runs.c.metadata_json, "{}")

            def _stamp_against(observed_status: Any) -> int:
                """The guarded write, conditioned on status and no explicit Stop."""

                return conn.execute(
                    update(agent_runs)
                    .where(agent_runs.c.id == run_id)
                    # The status the SELECT read, verbatim rather than normalized:
                    # this is a compare-and-swap on the value that was actually seen,
                    # and widening it through ``_status_query_values`` would let an
                    # alias transition slip past the guard.
                    .where(agent_runs.c.status == observed_status)
                    # An explicit Stop outranks binding-recovery news. This closes
                    # both shapes: queued Stop already changed the status to canceled;
                    # running Stop changed only cancel_requested.
                    .where(bg.cancel_not_requested())
                    .where(*owed_notice_absent())
                    .where(func.json_valid(metadata_source) == 1)
                    .values(
                        metadata_json=func.json_set(
                            metadata_source,
                            f"$.{OWED_FAILURE_NOTICE_KEY}",
                            func.json(bg._json_dumps(notice)),
                        ),
                        updated_at=instant,
                    )
                ).rowcount

            if _stamp_against(row["status"]):
                return notice

            # The CAS lost. Re-read ONCE and decide on the winner: see the policy
            # table above. Only a ``succeeded`` winner is retried, because it is the
            # only terminal status that writes no notice of its own and so leaves a
            # slot this method legitimately owes.
            settled = (
                conn.execute(
                    select(agent_runs.c.status, agent_runs.c.metadata_json)
                    .where(agent_runs.c.id == run_id)
                    .limit(1)
                )
                .mappings()
                .first()
            )
            winner = bg.normalize_run_status(settled["status"]) if settled else None
            if winner == "succeeded":
                later = bg._json_loads(settled["metadata_json"], {})
                occupant = later.get(OWED_FAILURE_NOTICE_KEY) if isinstance(later, dict) else None
                slot_is_empty = isinstance(later, dict) and not (
                    isinstance(occupant, dict) and str(occupant.get("state") or "").strip()
                )
                # The retry re-asserts the RE-READ status, not the original one, and
                # keeps ``owed_notice_absent()``/``json_valid`` unchanged — so it is
                # the same compare-and-swap over a fresher observation, never a
                # weakened one. Terminal status plus single-stamper marker is what
                # makes one attempt sufficient; there is no loop.
                if slot_is_empty and _stamp_against(settled["status"]):
                    return notice

            # NOTHING was written. Reporting ``None`` rather than the composed notice
            # matters for the same reason it does in ``update_owed_failure_notice``:
            # the caller must not treat its own view as what the row now says.
            logger.debug(
                "binding notice for %s not stamped: read status %r, settled as %r, "
                "and that outcome either owns the notice slot or reserves it",
                run_id,
                row["status"],
                None if settled is None else settled["status"],
            )
            return None

    def update_owed_failure_notice(
        self,
        run_id: str,
        *,
        expect: Optional[tuple[str, int, str]] = None,
        **fields: Any,
    ) -> Optional[dict[str, Any]]:
        """Merge fields into one run's owed notice, in a single guarded write.

        Guarded on the notice still EXISTING rather than on the run's status: the run
        is already terminal by construction, and the thing that must not be clobbered
        is a notice another pass resolved.

        ``expect`` adds the second half of that: the ``(state, attempts,
        next_attempt_at)`` the caller DECIDED FROM, as ``notice_write_expectation`` read
        it, re-asserted here so a write cannot land behind a newer one. Existence alone is not enough for the
        drain, which checks service ownership ONCE at the top of a pass and then
        AWAITS delivery: a lock handoff can lapse the outgoing owner's lease while its
        coroutine is still suspended in that send, so the incoming owner reads the same
        pending notice, delivers it and acknowledges, and the resumed pass then writes
        its stale ``pending`` retry or ``failed`` dead letter over the ``sent``. The
        ``failed`` direction is the one that hurts: it is terminal, so a receipt the
        user already has is buried for good.

        The predicate goes in the UPDATE's WHERE clause, not in Python, for the reason
        ``upsert_definition_in_connection`` spells out: the SELECT below reserves
        nothing — pysqlite emits no ``BEGIN`` for a bare SELECT, so the write lock is
        first taken by the UPDATE — and a comparison made in the gap between them is a
        check-then-act that two passes can both pass. Evaluated by SQLite in the
        writing statement, the loser matches zero rows and is detected by ``rowcount``.
        ``attempts`` is part of the predicate so two passes that both read attempt N
        cannot both consume it. DELIBERATELY NOT ``updated_at`` — see
        ``DefinitionWriteExpectation``: a row-version guard refuses benign writes, and
        a freshly stamped notice carries no such marker at all.

        The loser SILENTLY no-ops (``None``, nothing written) instead of raising. It has
        nothing to repair — the next 2 s tick re-reads whatever the winner settled — and
        an exception would be caught by the drain's per-row handler and logged on every
        handoff. ``expect=None`` keeps the unguarded merge for the stamp/rewind callers,
        which write no predicate and so behave exactly as before.

        ``expect`` is keyword-only AND declared before ``**fields`` on purpose:
        ``fields`` is merged verbatim into the notice blob, so a positional or
        trailing spelling would silently persist the expectation as notice content.
        """
        bg = _background()

        now = bg._utc_now_iso()
        with self.engine.begin() as conn:
            row = conn.execute(
                select(agent_runs).where(agent_runs.c.id == run_id).limit(1)
            ).mappings().first()
            if not row:
                return None
            metadata = bg._json_loads(row["metadata_json"], {})
            if not isinstance(metadata, dict):
                return None
            notice = metadata.get(OWED_FAILURE_NOTICE_KEY)
            if not isinstance(notice, dict):
                return None
            merged = dict(notice)
            merged.update(fields)
            merged["updated_at"] = now
            stmt = update(agent_runs).where(agent_runs.c.id == run_id)
            if expect is not None:
                stmt = stmt.where(*owed_notice_state_unchanged(expect))
            result = conn.execute(
                stmt.values(
                    metadata_json=bg._set_run_metadata(agent_runs.c.metadata_json, {OWED_FAILURE_NOTICE_KEY: merged}),
                    updated_at=now,
                )
            )
            if expect is not None and not result.rowcount:
                # LOST, and nothing was written. Reporting ``None`` rather than the
                # payload matters: the caller must not treat its own merged view as
                # what the row now says.
                logger.debug(
                    "owed failure notice for %s moved from %s; stale write dropped",
                    run_id,
                    expect,
                )
                return None
            return merged

    def owed_failure_notice(self, run_id: str) -> Optional[dict[str, Any]]:
        run = self.get_run(run_id)
        notice = (run or {}).get("metadata") or {}
        notice = notice.get(OWED_FAILURE_NOTICE_KEY) if isinstance(notice, dict) else None
        return notice if isinstance(notice, dict) else None

    def _definition_history_scope(self, definition_id: str, *columns: Any) -> Any:
        """One definition's history, minus every row class that is not a verdict.

        Same exclusions as the health window and for the same reasons — most
        sharply, the watch supervisor heartbeat flips its predecessor to
        ``succeeded`` on every write, and a ``succeeded`` row bearing the watch's
        ``definition_id`` sitting between two failures CLOSES the streak, so every
        watch failure would read as a first failure and notify. Fixing only the
        deferral predicate would trade a permanent silence for daily spam. An
        escalation turn is the same shape one definition type along: it settles
        ``succeeded`` between two failed fires of the command that queued it.

        Interruptions are dropped HERE, in SQL, rather than while classifying: they
        are transparent to a streak — neither joining one nor closing one — so a row
        the classifier would skip must never reach it, exactly as the health window
        argues. Letting one join would absorb a D1 notice into an unrelated streak
        and skip it as a duplicate.
        """

        return (
            select(*columns)
            .where(agent_runs.c.definition_id == definition_id)
            .where(_is_a_definition_verdict())
            .where(_not_an_out_of_band_interruption())
        )

    def consecutive_definition_failures_with_code(
        self,
        definition_id: str,
        failure_code: str,
        *,
        limit: int,
    ) -> int:
        """Count a bounded suffix of failed verdicts carrying ``failure_code``.

        The current run is still ``running`` when binding recovery asks, so this
        reads only prior terminal verdicts. A success or a differently-classified
        failure closes the suffix; canceled and out-of-band interruption rows are
        transparent through ``_definition_history_scope``.
        """
        bg = _background()

        if limit <= 0:
            return 0
        statement = (
            self._definition_history_scope(
                str(definition_id),
                agent_runs.c.status,
                agent_runs.c.metadata_json,
            )
            .where(agent_runs.c.status.in_(bg._status_query_values("succeeded") + bg._status_query_values("failed")))
            .order_by(agent_runs.c.created_at.desc(), agent_runs.c.id.desc())
            .limit(limit)
        )
        with self.engine.connect() as conn:
            rows = conn.execute(statement).all()
        count = 0
        for status, metadata_json in rows:
            if bg.normalize_run_status(status) != "failed":
                break
            metadata = bg._json_loads(metadata_json, {})
            if not isinstance(metadata, dict) or metadata.get("failure_code") != failure_code:
                break
            count += 1
        return count

    def failure_streak_decision(self, definition_id: str, run_id: str, *, match_incident: bool = False) -> dict[str, Any]:
        """The three facts ``core.failure_notices.decide`` needs, in ONE statement.

        Not the streak. The drain never wanted a streak — it wanted to know whether
        this run belongs to one, whether anybody in it has already told the user, and
        which row is the one still trying. Returning the rows themselves was what made
        the read cost the streak's LENGTH and forced the caller to redo the
        classification in Python.

        ``in_streak``
            ``run_id`` is a verdict of this definition — not an interruption, not a
            heartbeat, not another definition's run, not nonterminal. When it is
            ``False`` the other two facts are ``False``/``None`` BY CONSTRUCTION
            rather than by a Python guard: the window predicates carry an
            anchor-membership term, so a run that belongs to no streak yields an empty
            window instead of the definition's whole history.
        ``has_sent_elsewhere``
            some OTHER row of the same streak has notice state ``sent``. Evidence of
            delivery anywhere in the streak makes this row a duplicate.
        ``earliest_pending_id``
            the earliest still-``pending`` row of the streak by ``(created_at, id)``:
            the canonical notice. ``failed`` (dead-lettered) and ``skipped`` rows drop
            out, which is how promotion works — a streak whose canonical exhausted its
            retries still owes the user the news.

        The streak is still exactly what it was: the run of verdicts strictly between
        the two ``succeeded`` rows bracketing this one, so a success on either side
        closes it and the next failure after a recovery notifies again.

        WHY ONE STATEMENT, and this is the whole point of the shape (two reasons, both
        load-bearing):

        1. ONE SNAPSHOT. pysqlite does not open a transaction for reads, so three bare
           ``SELECT``s saw three different databases. A success settling between the
           "following success" seek and the range query MERGES two streaks: the later
           streak's rows are then read as members of the earlier one, and a ``sent``
           notice belonging to the earlier outage makes ``decide`` answer SKIP for a
           LIVE one. That is a lost notice — the D1 direction, not the duplicate
           direction. The previous docstring argued the reads were safe because "every
           row they read is already SETTLED", which is true of each row individually
           and says nothing about which rows the WINDOW contains; the boundaries are
           what moves. One statement is one SQLite read snapshot, so the boundaries and
           the rows inside them are read from the same database.
        2. A BOUNDED READ. The range query materialised every row of the streak and
           JSON-decoded each one. For a definition that has never succeeded the streak
           IS the lifetime, and ``2 * len(streak) + 2`` decodes is O(lifetime) — the
           bound HFR-095 claimed was a bound on the answer, which is only a bound when
           the answer is small. Three scalars cross into Python now and NO metadata
           blob is decoded here at all: the notice states are compared inside SQLite
           through ``OWED_NOTICE_STATE_SQL``.

        Every term is a seek on ``ix_agent_runs_definition_streak``
        (``(definition_id, created_at, id)``, migration ``20260729_0042``): the same
        two row-value boundary seeks as before, then the window itself constrained on
        BOTH ends — ``(definition_id=? AND (created_at,id)>(?,?) AND
        (created_at,id)<(?,?))``.
        """
        bg = _background()

        succeeded = bg._status_query_values("succeeded")
        verdicts = succeeded + bg._status_query_values("failed")
        # The sequence key, as a ROW VALUE. ``created_at`` alone is not a position:
        # these are application-written ISO strings and several writers stamp a whole
        # batch with one value, so a bare ``created_at <`` both loses rows tied with a
        # boundary and can leave a SUCCESS inside the window — which silently merges
        # two streaks into one and skips the second one's notice as a duplicate. A row
        # value keeps the tie-break IN the comparison, and SQLite can constrain
        # ``(created_at, id) < (?, ?)`` with an index instead of sorting.
        position = tuple_(agent_runs.c.created_at, agent_runs.c.id)

        # The anchor's position, as a SUBQUERY rather than a value fetched first. That
        # is the difference between one statement and two, and therefore between one
        # snapshot and two.
        anchor_created = (
            self._definition_history_scope(definition_id, agent_runs.c.created_at)
            .where(agent_runs.c.id == run_id)
            .where(agent_runs.c.status.in_(verdicts))
            .limit(1)
            .scalar_subquery()
        )
        here = tuple_(anchor_created, literal(str(run_id)))

        def _closing_success(column: Any, before: bool) -> Any:
            """One element of the nearest bracketing success's position."""

            stmt = self._definition_history_scope(definition_id, column).where(
                agent_runs.c.status.in_(succeeded)
            )
            if before:
                stmt = stmt.where(position < here).order_by(
                    agent_runs.c.created_at.desc(), agent_runs.c.id.desc()
                )
            else:
                stmt = stmt.where(position > here).order_by(
                    agent_runs.c.created_at, agent_runs.c.id
                )
            return stmt.limit(1).scalar_subquery()

        # AN ABSENT BOUNDARY IS A SENTINEL, NOT A DROPPED PREDICATE. The three-statement
        # form knew at build time whether each seek had found anything and simply
        # omitted the term when it had not; a single statement cannot, and expressing
        # it as ``(boundary IS NULL OR position > boundary)`` would make the term a
        # DISJUNCTION, which SQLite cannot use as an index constraint — the plan would
        # name the index while the range stayed a per-row filter, which is the exact
        # failure ``20260728_0040`` shipped and HFR-086 pinned.
        #
        # Below every position: the empty string, which sorts at or below every value
        # of both keys. The one position it excludes is ``('', '')`` itself — a row
        # with an empty primary key AND an empty ``created_at``, which no writer can
        # produce (``enqueue_run`` stamps an id and an ISO instant on every row).
        #
        # Above every position: the definition's own LAST ``created_at`` with a
        # character appended. This is derived rather than a magic high constant because
        # a constant would have to out-sort every possible ``created_at`` byte string
        # and nothing guarantees that, while ``X < X || 'x'`` holds for every ``X``
        # under BINARY collation (``X`` is a strictly shorter prefix). It is found by
        # the same ``LIMIT 1`` index seek as the boundaries, not by a ``max()`` over
        # the definition.
        above_every_position = func.coalesce(
            select(agent_runs.c.created_at)
            .where(agent_runs.c.definition_id == definition_id)
            .order_by(agent_runs.c.created_at.desc(), agent_runs.c.id.desc())
            .limit(1)
            .scalar_subquery(),
            "",
        ) + literal("x")
        opened = tuple_(
            func.coalesce(_closing_success(agent_runs.c.created_at, True), ""),
            func.coalesce(_closing_success(agent_runs.c.id, True), ""),
        )
        closed = tuple_(
            func.coalesce(_closing_success(agent_runs.c.created_at, False), above_every_position),
            func.coalesce(_closing_success(agent_runs.c.id, False), ""),
        )

        # The notice state, read by SQLite. ``OWED_NOTICE_STATE_SQL`` referenced rather
        # than retyped, under the same ``coalesce``/``CAST`` shape
        # ``owed_notice_state_unchanged`` uses and normalized to agree with the Python
        # side value for value: a notice that is not an object, a state stored as a
        # number, and a malformed blob all read as "not this state" on both sides.
        notice_state = cast(func.coalesce(literal_column(OWED_NOTICE_STATE_SQL), ""), Text)

        def _window(*columns: Any) -> Any:
            return (
                self._definition_history_scope(definition_id, *columns)
                .where(agent_runs.c.status.in_(verdicts))
                # ANCHOR MEMBERSHIP, as a window term. Without it a ``run_id`` that is
                # not a verdict of this definition leaves both boundaries NULL, both
                # sentinels apply, and the "window" becomes the definition's ENTIRE
                # history — unbounded, and answering about a streak the run is not in.
                # The old form got this from an early ``return []``; a single statement
                # has to say it in SQL. It is an uncorrelated term, so SQLite evaluates
                # it once and skips the subquery outright when it is false.
                .where(anchor_created.isnot(None))
                .where(position > opened)
                .where(position < closed)
            )

        if match_incident:
            # A message task's recipient and failure class are part of its
            # incident. A previous self-notice must not suppress a changed
            # execution policy, owner or root cause after a definition edit.
            def signature(table):
                metadata = case((func.json_valid(table.c.metadata_json) == 1, table.c.metadata_json), else_="{}")
                policy = func.coalesce(func.nullif(table.c.session_policy, ""), "existing")
                owner = func.coalesce(
                    func.json_extract(metadata, "$.task_failure_owner.session_id"),
                    case((policy == "existing", table.c.session_id),
                         else_=func.json_extract(metadata, "$.created_by.caller.session_id")),
                )
                failure = func.coalesce(func.nullif(func.json_extract(metadata, "$.failure_code"), ""), table.c.error)
                return func.json_array(policy, owner, table.c.agent_id, table.c.agent_name, table.c.agent_backend, failure)

            anchor = agent_runs.alias("incident_anchor")
            same_incident = signature(agent_runs) == select(signature(anchor)).where(anchor.c.id == run_id).scalar_subquery()
        else:
            same_incident = literal(True)

        statement = select(
            exists(
                self._definition_history_scope(definition_id, literal(1))
                .where(agent_runs.c.id == run_id)
                .where(agent_runs.c.status.in_(verdicts))
            ).label("in_streak"),
            # ``id != run_id``: evidence of delivery by SOMEBODY ELSE. This row's own
            # ``sent`` state is not evidence that it is a duplicate.
            exists(
                _window(literal(1))
                .where(agent_runs.c.id != run_id)
                .where(notice_state == NOTICE_SENT, same_incident)
            ).label("has_sent_elsewhere"),
            _window(agent_runs.c.id)
            .where(notice_state == NOTICE_PENDING, same_incident)
            .order_by(agent_runs.c.created_at, agent_runs.c.id)
            .limit(1)
            .scalar_subquery()
            .label("earliest_pending_id"),
        )

        with self.engine.connect() as conn:
            row = conn.execute(statement).mappings().first()
        earliest = (row or {}).get("earliest_pending_id")
        return {
            "in_streak": bool((row or {}).get("in_streak")),
            "has_sent_elsewhere": bool((row or {}).get("has_sent_elsewhere")),
            "earliest_pending_id": str(earliest) if earliest is not None else None,
        }

    def earliest_unsettled_run_before(
        self,
        definition_id: str,
        *,
        created_at: str,
        run_id: str,
        stale_after_seconds: Optional[float] = None,
        now: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        """An earlier-created execution of this definition that has not settled.

        The streak is only computable over a settled PREFIX. ``create_per_run``
        definitions hold no execution lock, so executions genuinely overlap and
        completion order need not follow ``created_at``: a later-created run can fail
        first, become canonical and send, and then an earlier-created run fails and
        becomes the new earliest — a second notice for one outage.

        ``watch_runtime`` is excluded, and that exclusion is load-bearing in the
        opposite direction from the streak's: the heartbeat is earlier-created and
        permanently nonterminal, so every failed watch run would defer behind its own
        supervisor forever and never deliver a notice at all.

        ``stale_after_seconds`` bounds the wait. The plan's argument for an unbounded
        wait is that "settling every nonterminal run is precisely what PR1/PR2/PR7
        guarantee" — but PR2/PR4/PR7 are not landed, so on the current tree a queued
        row for a paused definition can sit nonterminal indefinitely and the notice
        would never be delivered. Past the cap the row is treated as settled, which
        risks a duplicate notice rather than a lost one; the plan chooses that
        direction explicitly ("a duplicated notice is a papercut, a lost one is the
        D1 violation"). Remove the cap once those PRs land.

        Both filters are SQL TERMS, not a Python ``continue``. This runs once per
        pending owed notice on the two-second drain tick, exactly like the eligibility
        lookup and the streak read, and it was the last read in that path deciding in
        Python what the index could decide for it: selecting every queued/running row
        for the definition made a definition holding a large nonterminal backlog — a
        paused ``create_per_run`` task, a queue drained slower than it fills — pay that
        whole backlog per notice per tick to answer a question whose answer is at most
        one row. Seek on definition and status, not chronology: usually
        there are no blockers at all and the entire history is settled.
        """
        bg = _background()

        instant = bg._parse_iso_instant(now) or bg.datetime.now(timezone.utc)
        # The anchor and the order must both include id for batched timestamps.
        position = tuple_(*bg._UNSETTLED_ORDER)
        here = tuple_(literal(str(created_at)), literal(str(run_id)))
        stmt = (
            select(agent_runs.c.id, agent_runs.c.created_at, agent_runs.c.status)
            .where(agent_runs.c.definition_id == definition_id)
            .where(
                or_(
                    bg._UNSETTLED_TYPE.is_(None),
                    bg._UNSETTLED_TYPE != bg._WATCH_RUNTIME_RUN_TYPE,
                )
            )
            .where(func.unlikely(agent_runs.c.status.in_(
                bg._status_query_values("queued") + bg._status_query_values("running")
            )))
            .where(position < here)
            .order_by(*bg._UNSETTLED_ORDER)
            .limit(1)
        )
        if stale_after_seconds is not None:
            # ONE DOCUMENTED DIVERGENCE from the Python filter this replaces. That one
            # asked ``_parse_iso_instant`` and SKIPPED the staleness test when the
            # answer was ``None``, so a row whose ``created_at`` cannot be parsed read
            # as fresh and blocked the notice for as long as it stayed nonterminal —
            # which, for an unparseable timestamp, is a wait nothing can bound. A
            # lexicographic cutoff has no such escape and may class the same value as
            # stale, treating it as settled. That is the duplicate-not-lost direction
            # the cap itself already chose, so it is the acceptable side to land on.
            # Pinned by ``test_an_unparseable_created_at_reads_as_stale_rather_than_as_a_blocker``.
            #
            # ``>=`` because the Python test skipped on ``> stale_after_seconds``: a row
            # exactly at the cap was kept, and it still is.
            cutoff = (instant - timedelta(seconds=stale_after_seconds)).isoformat()
            stmt = stmt.where(bg._UNSETTLED_ORDER[0] >= cutoff)
        with self.engine.connect() as conn:
            row = conn.execute(stmt).mappings().first()
        if row is None:
            return None
        return {"id": row["id"], "created_at": row["created_at"], "status": row["status"]}

    # --- derived definition health -------------------------------------------
    #
    # ONE STATEMENT, and per definition a BOUNDED SEEK. Those two requirements pull
    # in opposite directions and both are load-bearing, so the shape is not a matter
    # of taste:
    #
    # * one statement, because ``_enrich_definitions`` resolves the whole page here
    #   (see the ``definition health`` lookup: "Derived health for the whole page in
    #   one query") and ``test_a_page_costs_a_fixed_number_of_queries`` pins a page's
    #   statement count at a fixed budget this read holds exactly one slot in. That
    #   budget is #1033's invariant: the per-row enrichment it replaced issued a query
    #   per row, and a 30-row page paid it thirty times over. A statement per
    #   definition here would put it straight back.
    # * a bounded seek, because ``HEALTH_WINDOW_RUNS`` advertises ten verdicts and the
    #   window-function form it replaced had to rank the definition's ENTIRE 72 h
    #   window before ``position <= 10`` could discard anything. On a definition firing
    #   every minute that is thousands of rows examined per list row, and the
    #   settled-time index cannot stop early because ``row_number()`` needs them all.
    #
    # The one shape that does both, SQLite having no ``LATERAL``: iterate the id list
    # as a virtual table (``json_each``) and answer each id with a CORRELATED scalar
    # subquery that seeks ``(definition_id, settled DESC, id DESC)`` and stops at
    # ``LIMIT HEALTH_WINDOW_RUNS``, aggregated into one JSON blob per definition. The
    # measured plan is a bounded ``SEARCH`` with no ``SCAN agent_runs`` and no temp
    # B-tree; the residual ``SCAN d`` walks the id list and ``SCAN recent`` walks the
    # already-limited ten-row co-routine. There is no ranking step left, which is the
    # literal ask: the limit is applied before anything ranks.
    #
    # The honest framing of the trade: the budget invariant counts STATEMENTS because
    # statement dispatch was the per-row cost #1033 removed. N bounded seeks are the
    # irreducible work of answering N health questions — what changed is that each is
    # now a ten-row early exit instead of a full-window rank, paid inside one dispatch.
    #
    # ORDER IS RE-ESTABLISHED IN PYTHON. ``json_group_array`` makes no promise about
    # the order it aggregates in — the inner ``ORDER BY`` is what bounds the seek, not
    # what orders the array — so the blob is sorted by ``(settled, id)`` descending
    # after decoding. Ten entries per definition, so it costs nothing, and relying on
    # the aggregate's incidental order would be a badge that flips between reads with
    # no write in between.
    #
    # ``agent_runs`` filtered to one definition is a history of ROWS, and health is
    # a function of settled OUTCOMES only. Four row classes therefore have to be
    # excluded, and every one of them by predicate rather than while classifying,
    # because the ``LIMIT`` is applied to whatever the predicates let through —
    # anything the classifier would ignore must never reach it:
    #
    # 1. rows that carry a definition's id without being a verdict on it
    #    (``_NON_VERDICT_RUN_TYPES``): the watch supervisor heartbeat, refreshed to the
    #    waiter's ``started_at`` on every restart and flipping its predecessor to
    #    ``succeeded``; and the ``--on-failure agent`` escalation turn, which settles
    #    ``succeeded`` when the Agent answers — on the very failure it was queued to
    #    report. Both present as the newest "run" AND close a failure streak;
    # 2. nonterminal executions: a failing recurring definition's next fire is the
    #    newest row for the definition and is not an outcome, so reading "the latest
    #    run failed" off it reports an actively failing definition as healthy for the
    #    whole duration of its next attempt;
    # 3. ``canceled``: a cancellation is the absence of an outcome, so N cancelled
    #    retries would displace the failure they are supposed to be transparent to;
    # 4. out-of-band interruptions — but by MEMBERSHIP in ``RUN_INTERRUPTION_REASONS``,
    #    never by ``interrupt_reason IS NOT NULL``. Nullness would also exclude
    #    ``no_terminal_result`` / ``refused_concurrent_turn`` / ``transport_unavailable``
    #    / ``queue_hold_expired``, which are the ordinary per-fire failures this
    #    whole feature exists to surface.

    def last_success_settled_at(
        self,
        definition_id: str,
        *,
        conn: Any = None,
    ) -> Optional[str]:
        """When this definition last SUCCEEDED, or ``None`` if it never has.

        D5 requires the failure notice's body to say "when it last succeeded", and no
        read for it existed. This is that read and nothing more: ONE instant, so ONE
        row.

        The seek is the ``_health_rows`` seek with the window predicates removed —
        ``ix_agent_runs_definition_settled`` (``(definition_id, coalesce(completed_at,
        created_at) desc, id desc)``, migration ``20260728_0039``) supplies both the
        equality and the order, so ``LIMIT 1`` early-exits on the index with nothing
        sorted. Every filter is a SQL TERM rather than a Python ``continue``: this runs
        once per notice on the two-second drain tick, and a definition with a long
        history must not pay for it (the HFR-068 lesson).

        THREE SPELLINGS SHARED BY NAME, never retyped — ``_SETTLED_AT`` (the index's own
        second key), ``_status_query_values("succeeded")`` (the column holds legacy
        spellings alongside canonical ones, so a literal ``'succeeded'`` would miss every
        row written as ``completed``) and the ``settled DESC, id DESC`` tie-break (these
        timestamps are application-written ISO strings and several writers stamp a whole
        batch with one value, so without the secondary key "the last success" is whichever
        row SQLite happens to return first).

        NON-VERDICT ROW CLASSES ARE EXCLUDED for the same reason the health window
        excludes them (``_NON_VERDICT_RUN_TYPES``), and this read is where the damage is
        most direct, because the instant it returns is printed in the notice as the last
        time the thing WORKED: the supervisor heartbeat is not the watch succeeding and
        flips to ``succeeded`` on every restart, so a permanently broken watch would
        report a fresh instant per restart; and a ``--on-failure agent`` escalation is
        not the command succeeding — it succeeds by REPORTING that the command failed —
        so the notice would date the outage from the report of the outage.
        """
        bg = _background()

        statement = (
            select(bg._SETTLED_AT)
            .where(agent_runs.c.definition_id == str(definition_id))
            .where(_is_a_definition_verdict())
            .where(agent_runs.c.status.in_(bg._status_query_values("succeeded")))
            .order_by(bg._SETTLED_AT.desc(), agent_runs.c.id.desc())
            .limit(1)
        )
        if conn is not None:
            value = conn.execute(statement).scalar_one_or_none()
        else:
            with self.engine.connect() as active:
                value = active.execute(statement).scalar_one_or_none()
        text_value = str(value or "").strip()
        return text_value or None

    def _health_rows(
        self,
        definition_ids: Sequence[str],
        *,
        now: Optional[str] = None,
        conn: Any = None,
    ) -> dict[str, list[Optional[str]]]:
        """Each definition's last N verdicts within T hours, newest first.

        ``None`` in place of a verdict means the row is UNREADABLE — its
        ``metadata_json`` will not parse — so nothing about it can be classified and
        ``_classify_health`` degrades the whole definition to ``HEALTH_UNKNOWN``. It is
        carried as a value rather than raised, because the window is per definition and
        one bad row must not take the page down (HFR-072).
        """
        bg = _background()

        ids = [str(value or "").strip() for value in definition_ids]
        ids = [value for value in dict.fromkeys(ids) if value]
        if not ids:
            return {}
        instant = bg._parse_iso_instant(now) or bg.datetime.now(timezone.utc)
        cutoff = (instant - timedelta(hours=HEALTH_WINDOW_HOURS)).isoformat()

        settled_at = bg._SETTLED_AT
        # Not a literal ``('succeeded', 'failed')``: the column holds legacy
        # spellings alongside canonical ones, so a literal list would miss every row
        # written as ``completed`` and report a healthy definition as failing.
        verdicts = bg._status_query_values("succeeded") + bg._status_query_values("failed")

        # The id list travels as ONE json parameter and is iterated as a virtual
        # table, so the bound-parameter count is constant in the number of definitions
        # — which is what lets the unpaged harness list stay a single statement where
        # an ``IN`` list had to be chunked by ``_id_batches``.
        id_list = func.json_each(bg._json_dumps(ids)).table_valued("value").alias("d")
        # READABILITY, selected alongside the verdict rather than read separately — see
        # the note on ``json_array`` below for why it belongs in this statement.
        #
        # A NULL or empty column is VALID: an absent blob is not an unreadable one, and
        # ``json_valid(NULL)`` is NULL while ``json_valid('')`` is 0, both of which would
        # otherwise mark every metadata-free run unreadable.
        #
        # Valid is NOT enough: ``json_valid('[]')`` and ``json_valid('"value"')`` are 1,
        # but the metadata SCHEMA — an object with keys — cannot be read out of a
        # top-level array, string, number, boolean, or JSON null, so those rows are
        # exactly as unclassifiable as a malformed blob and get the same treatment.
        # The type check sits in a CASE branch BEHIND the validity check, deliberately:
        # ``json_type`` on malformed input raises and would fail the whole statement —
        # the very failure mode the ``json_valid`` guards exist to prevent (HFR-072) —
        # and SQLite evaluates CASE branches lazily, so the invalid arm never reaches it.
        _metadata_blob = func.coalesce(func.nullif(agent_runs.c.metadata_json, ""), "{}")
        readable = case(
            (func.json_valid(_metadata_blob) == 1, func.json_type(_metadata_blob) == "object"),
            else_=literal(False),
        )
        recent = (
            select(
                settled_at.label("settled"),
                agent_runs.c.id.label("id"),
                agent_runs.c.status.label("status"),
                readable.label("readable"),
            )
            # Correlated to the id currently being iterated, which is what makes the
            # LIMIT below per-definition rather than per-batch.
            .where(agent_runs.c.definition_id == id_list.c.value)
            .where(_is_a_definition_verdict())
            .where(agent_runs.c.status.in_(verdicts))
            .where(settled_at >= cutoff)
            # The same expression the streak read excludes interruptions with, shared
            # by NAME rather than retyped: two copies of a JSON extract drift
            # silently, and the copy that drifts is the one the planner stops
            # matching. Its ``CASE json_valid`` guard is also what keeps one
            # unparseable blob from failing the whole statement (HFR-072).
            .where(_not_an_out_of_band_interruption())
            # ``id DESC`` is a required tie-break, not tidiness: these timestamps are
            # application-written ISO strings and several writers stamp a whole batch
            # with ONE value, so without a secondary key "the newest run" is whichever
            # row SQLite happens to return first and the badge can flip between reads
            # with no write in between. ``list_pending_callbacks`` already orders this
            # way one screen away — and both keys are the index's own, so the order is
            # free and the LIMIT early-exits on it.
            .order_by(settled_at.desc(), agent_runs.c.id.desc())
            .limit(HEALTH_WINDOW_RUNS)
            # Explicit: the inner seek must NOT put the id list in its own FROM, or
            # every definition would answer with every definition's runs.
            .correlate(id_list)
            .subquery("recent")
        )
        # ``settled`` and ``id`` are carried out of SQL, not dropped, because the sort
        # has to be redone in Python — see the block comment: ``json_group_array``
        # promises no order.
        #
        # READABILITY IS THE FOURTH ELEMENT, and it travels inside the SAME statement
        # rather than as a second read, because the page budget invariant holds this
        # lookup to one statement and the window predicates are pinned byte-identical by
        # the round-10/11 plan tests. ``INTERRUPT_REASON_SQL``'s ``CASE json_valid``
        # guard keeps ONE bad blob from failing the whole statement (HFR-072) — it was
        # never a claim that the row is classifiable, and a NULL extract passes
        # ``reason IS NULL``, so without this element a malformed row was counted as an
        # ordinary verdict and a definition whose history could not be read got a
        # confident ``healthy`` or ``failing``. ``HEALTH_UNKNOWN``'s own docstring
        # promises unknown for exactly this row.
        blob = select(
            func.json_group_array(
                func.json_array(recent.c.settled, recent.c.id, recent.c.status, recent.c.readable)
            )
        ).scalar_subquery()
        statement = select(id_list.c.value.label("definition_id"), blob.label("verdicts"))

        verdicts_by_definition: dict[str, list[Optional[str]]] = {}

        def _collect(active: Any) -> None:
            for row in active.execute(statement):
                entries = bg._json_loads(row[1], [])
                if not isinstance(entries, list) or not entries:
                    # A definition with no verdicts is ABSENT from the mapping rather
                    # than mapped to an empty list, exactly as the batched form was:
                    # ``_classify_health`` already defaults a missing id to no
                    # verdicts, and inventing a key here would change what
                    # ``definition_health_batch`` reports for a never-run definition.
                    continue
                rows = [entry for entry in entries if isinstance(entry, list) and len(entry) == 4]
                rows.sort(key=lambda entry: (str(entry[0] or ""), str(entry[1] or "")), reverse=True)
                verdicts_by_definition[str(row[0])] = [
                    # Raw column values, so the legacy spellings ``_status_query_values``
                    # deliberately matched have to be normalized here — the batched form
                    # did the same one line down. An unreadable row carries ``None``
                    # instead of a verdict it has no standing to report.
                    bg.normalize_run_status(entry[2]) if entry[3] else None
                    for entry in rows
                ]

        if conn is not None:
            _collect(conn)
        else:
            with self.engine.connect() as owned:
                _collect(owned)
        return verdicts_by_definition

    @staticmethod
    def _classify_health(verdicts: list[Optional[str]]) -> dict[str, Any]:
        """Health from one definition's verdicts, newest first.

        ``failing`` when the latest verdict failed, ``degraded`` when the latest
        succeeded but a failure is still inside the window, ``healthy`` otherwise.
        Deliberately weaker than acknowledgment: it answers "has this been unhealthy
        recently", not "has a human seen it". A single success downgrades ``failing``
        to ``degraded`` rather than erasing it, which is the P6 bug, and the window
        ages out on its own so nothing has to be dismissed.

        A ``None`` verdict is an UNREADABLE row (``_health_rows``), and ONE of them
        anywhere in the window degrades the whole definition to ``HEALTH_UNKNOWN``
        rather than being skipped. Skipping is not the conservative choice it looks
        like: both answers this function can give are claims over the WHOLE window —
        ``failing`` reads the newest verdict and ``healthy`` asserts the absence of a
        failure across all of them — so a window with a hole in it cannot support
        either. The counters go out as ``(0, 0)``, the same shape
        ``definition_health_batch`` reports when the read itself fails, so a caller
        rendering "N consecutive failures" beside an unknown badge cannot print a
        number that was never computed.
        """

        if any(status is None for status in verdicts):
            return {
                "health": HEALTH_UNKNOWN,
                "consecutive_failures": 0,
                "recent_failures": 0,
            }

        consecutive = 0
        for status in verdicts:
            if status != "failed":
                break
            consecutive += 1
        recent = sum(1 for status in verdicts if status == "failed")
        if consecutive:
            health = HEALTH_FAILING
        elif recent:
            health = HEALTH_DEGRADED
        else:
            health = HEALTH_HEALTHY
        return {
            "health": health,
            "consecutive_failures": consecutive,
            "recent_failures": recent,
        }

    def definition_health_batch(
        self,
        definition_ids: Sequence[str],
        *,
        now: Optional[str] = None,
        conn: Any = None,
    ) -> dict[str, dict[str, Any]]:
        """Derived health for many definitions in one indexed query.

        A read failure degrades to ``unknown`` for every definition rather than
        propagating: the health badge must not be the only thing standing between a
        bad row and an empty Harness list, and ``last_error`` renders independently
        of it.
        """

        ids = [str(value or "").strip() for value in definition_ids]
        ids = [value for value in dict.fromkeys(ids) if value]
        if not ids:
            return {}
        try:
            verdicts_by_definition = self._health_rows(ids, now=now, conn=conn)
        except Exception:
            logger.warning("definition health lookup failed; reporting unknown", exc_info=True)
            return {
                definition_id: {
                    "health": HEALTH_UNKNOWN,
                    "consecutive_failures": 0,
                    "recent_failures": 0,
                }
                for definition_id in ids
            }
        return {
            definition_id: self._classify_health(verdicts_by_definition.get(definition_id, []))
            for definition_id in ids
        }

    def definition_health(
        self,
        definition_id: str,
        *,
        now: Optional[str] = None,
    ) -> dict[str, Any]:
        """Derived health for one definition."""

        batch = self.definition_health_batch([definition_id], now=now)
        return batch.get(
            str(definition_id or "").strip(),
            {"health": HEALTH_HEALTHY, "consecutive_failures": 0, "recent_failures": 0},
        )
