"""Recovery of a mail registration, inside the exchange's cross-process lane.

A decision is *not* permission to replace whatever is current. Compare the
admission, both snapshots and the reason before beginning, and use only the
observed directory state on PUT. A directory-confirmed candidate is an outcome,
not a request to rotate again. Resolve that case before every policy check.
"""
from __future__ import annotations

import hashlib
from dataclasses import asdict, replace

from sqlalchemy import select

from config.v2_config import config_file_lock
from core import mail_checks, mail_holds, mail_state
from core.inbox_events import bus
from core.mail_exchange import State, _now, _Pause, _Round
from core.mail_pins import Binding
from core.mail_relay import Failure, RelayError
from core.mail_state import Decision, digest
from storage.models import mail_held as held
from vibe import mail_custody as custody, mail_identity as identity


class Registration:
    def __init__(self, lane: _Round):
        self.lane = lane
        self.service = lane.exchange
        self.scope = lane.scope
        self.decision = lane.decision
        self.foreign = None
        self.damaged = False
        with config_file_lock():
            lane.check()
            self.raw = identity._read_file(damaged_ok=True)
            self.revision = identity.revision(self.scope, self.raw)
            lane.file_revision = self.revision
            try:
                lane.snapshot = identity._snapshot(self.scope, self.raw)
            except identity.MailForeignSlotError as exc:
                self.foreign = Binding(exc.backend_origin, exc.instance_id)
            except (identity.MailIdentityUnavailableError, custody.MailCustodyError):
                self.damaged = True

    @property
    def current(self):
        return self.lane.snapshot and self.lane.snapshot.current

    @property
    def candidate(self):
        return self.lane.snapshot and self.lane.snapshot.candidate

    def _save(self, decision: Decision) -> None:
        with config_file_lock():
            self.lane.check()
            with self.lane.store.store._connection(write=True) as conn:
                if mail_state.read(conn) != self.decision or conn.execute(mail_state.SWITCH_ROW).first() != self.lane.switch:
                    raise _Pause(State.RETRY)
                decision.save(conn)
        self.decision = self.lane.decision = decision

    def _move(self, phase, **values):
        self._save(replace(self.decision, phase=phase, **values))

    def _finish(self, *, unchanged=False):
        self._move("unchanged" if unchanged and self.decision.seen else "done", after="")
        bus.publish(mail_state.UPDATED, {})

    def _publish(self, phase, current, candidate):
        """Journal the only acceptable postimage before file publication."""
        after = identity.revision(self.scope, identity._encode(self.scope, current, candidate))
        self._move(phase, revision=self.revision, after=after)
        with identity._registration_lock(), config_file_lock():
            self.lane.check()
            saved = identity._publish(self.scope, self.raw, current, candidate)
            self.lane.snapshot = saved
            self.lane.file_revision = self.revision = saved.revision
            self.raw = identity._encode(self.scope, current, candidate)
            self.damaged = False
            self.foreign = None

    def _held(self, binding, *, keep=None):
        query = select(held.c.sequence).filter_by(**asdict(binding))
        if keep:
            query = query.where(held.c.recipient_key_id != keep)
        return query.limit(64)

    def _waiting(self, binding):
        with self.lane.engine.connect() as conn:
            return conn.scalar(self._held(binding)) is not None

    def _cleanup(self, binding, keep=None):
        # Separate short reservations: per-sender limits do not bound the
        # number of senders. No new holds can arrive in this exchange lane.
        while True:
            with config_file_lock():
                self.lane.check()
                with self.lane.store.store._connection(write=True) as conn:
                    if mail_state.read(conn) != self.decision or conn.execute(mail_state.SWITCH_ROW).first() != self.lane.switch:
                        raise _Pause(State.RETRY)
                    ids = conn.scalars(self._held(binding, keep=keep)).all()
                    if not ids:
                        break
                    conn.execute(held.delete().where(held.c.sequence.in_(ids)))
        bus.publish(mail_checks.UPDATED, {})

    def _attest(self, target):
        self.lane.check()
        return identity.attest_snapshot(self.lane.snapshot, target=target, config=self.lane.config)

    def _old_opens(self):
        if not self.current:
            return False
        try:
            self._attest("current")
        except custody.SlotUnavailable:
            return False
        return True

    def _drain(self, *, lost=False):
        """Do not use the best-effort background release path for cutover."""
        key = self.current.key_id
        # A lost key can have more approvals than one helper budget or one
        # page. Do not spend every new budget on the same failed prefix. The
        # cursor is valid only while fenced, for this slot, with renewed proof
        # of loss. If it opens again, start at the oldest remaining approval.
        after = self.decision.checked if lost else 0
        with self.lane.engine.connect() as conn:
            holds = mail_holds.ready(conn, self.lane.binding, recipient=key, after=after)
        for hold in holds:
            if self.lane.store.open_budget():
                break
            try:
                self.lane.release(hold)
            except custody.SlotUnavailable:
                if not lost:
                    raise
                after = hold.sequence
            else:
                # An unavailable reservation or non-terminal result leaves the
                # row present. Never advance past it to a later failure.
                with self.lane.engine.connect() as conn:
                    if conn.scalar(select(held.c.sequence).filter_by(sequence=hold.sequence)) is not None:
                        break
        if after != self.decision.checked:
            self._save(replace(self.decision, checked=after))
        with self.lane.engine.connect() as conn:
            remain = select(held.c.sequence).filter_by(**asdict(self.lane.binding), state="ready", recipient_key_id=key)
            if conn.scalar(remain.where(held.c.sequence > after).limit(1)) is not None:
                raise _Pause(State.RETRY)

    def _install(self):
        # Dispatch was fenced and drained before PUT. Older versions can also
        # leave two slots without a decision; protect any approvals there too.
        if (not self.decision or not self.decision.working or self.decision.pairing != self.lane.pairing
                or self.revision not in (self.decision.revision, self.decision.after)):
            self._save(Decision("drain", self.lane.pairing, self.revision, self.remote, "named"))
        if self.current and self.decision.phase not in ("dispatch", "install"):
            self._drain()
        self._publish("install", self.candidate, None)
        self._installed()

    def _installed(self):
        self._cleanup(self.lane.binding, self.current.key_id)
        self._finish()

    def _reject(self):
        if self.candidate:
            self._publish("reject", self.current, None)
        self._finish(unchanged=True)

    def _dispatch(self):
        if self.foreign:
            self._cleanup(self.foreign)
            self._publish("foreign", None, None)
        if self.current and self._old_opens():
            self._drain()
        if not self.candidate:
            self.lane.check()
            slot = custody.provision(str(self.lane.config.agents.avault.cli_path or "avault"),
                                     backend_origin=self.scope.backend_origin, instance_id=self.scope.instance_id)
            self._publish("stage", self.current, slot)
        # An unavailable transport, authorization or open quota always stops
        # us. Require successful custody of the new slot around the final old
        # slot check, even on recovery of an already staged candidate.
        self._attest("candidate")
        if self.current:
            opens = self._old_opens()
            if opens and self.decision.cause == "unreadable":
                self._reject()
                raise _Pause(State.RETRY)
            self._drain(lost=not opens and bool(self.decision.seen))
        self._move("dispatch", revision=self.revision, after="")
        self.lane._remember(withdraw=True)
        proof = self._attest("candidate")
        try:
            self.lane.relay.put(self.record.state, self.candidate, proof)
        except RelayError as exc:
            if exc.record and exc.record.key_id == self.candidate.key_id:
                self._install()
            elif not exc.code.uncertain_after_write:
                self._reject()
            raise
        self.lane.check()
        self._install()
        self._active()

    def _active(self):
        self.service.active = self.revision
        self.service.address_until = 0
        self.service.unreadable = None
        self.lane.attested = True

    def _offer(self, cause):
        view = replace(self.lane.view, line="letters_left" if cause in ("foreign", "retired", "orphan") else "key_gone",
                       revision=self.revision, remote=self.remote, cause=cause)
        self.lane.view = view.offer(self.service.observation)
        raise _Pause(State.OWNER)

    def _needs_key(self, *, retired=False):
        if self.record.key_id and (not self.current or self.record.key_id != self.current.key_id):
            return "missing"
        if self.foreign and self._waiting(self.foreign):
            return "foreign"
        if retired and self._waiting(self.lane.binding):
            return "retired"
        if not self.current and self._waiting(self.lane.binding):
            return "orphan"
        return None

    def _resume(self, retired):
        job = self.decision
        if job.pairing != self.lane.pairing or self.revision not in (job.revision, job.after):
            self._finish(unchanged=True)
            raise _Pause(State.RETRY)
        if job.phase == "install" and self.revision == job.after:
            self._installed()
            return False
        if job.phase == "reject":
            self._reject()
            raise _Pause(State.RETRY)
        if self.remote != job.remote or job.cause == "named" or job.phase == "install":
            self._finish(unchanged=True)
            raise _Pause(State.RETRY)
        if job.phase == "asked":
            cause = self._needs_key(retired=retired)
            opens = self._old_opens()
            if job.cause == "unreadable" and not cause and not opens and (self.damaged or self.current):
                cause = "unreadable"
            if cause != job.cause or job.version != self.lane.view.version or not 0 <= _now() - job.started_at < 600:
                self._finish(unchanged=True)
                raise _Pause(State.RETRY)
            self._move("drain")
        self._dispatch()
        return True

    def _unreadable(self):
        since = self.service.unreadable
        if not since or since[0] != self.revision:
            self.service.unreadable = self.revision, _now()
        age = _now() - self.service.unreadable[1]
        if age > 86400:
            self._offer("unreadable")
        if age > 600:
            self.lane.view = replace(self.lane.view, line="unreadable")
        raise _Pause(State.CUSTODY)

    def _ordinary(self, retired):
        cause = self._needs_key(retired=retired)
        if cause:
            self._offer(cause)
        if self.damaged:
            self._unreadable()
        if self.foreign or retired:
            self._save(Decision("drain", self.lane.pairing, self.revision, self.remote, "empty"))
            self._dispatch()
            return
        if not self.current and not self.candidate:
            self.lane.check()
            self.lane.snapshot = identity.create_candidate(config=self.lane.config)
            self.lane.file_revision = self.revision = self.lane.snapshot.revision
            self.raw = identity._encode(self.scope, None, self.candidate)
        target = "current" if self.current else "candidate"
        try:
            proof = self._attest(target)
        except custody.SlotUnavailable:
            if self.current:
                self._unreadable()
            raise
        self.service.unreadable = None
        self.lane._remember(withdraw=True)
        try:
            self.lane.relay.put(self.record.state, self.current or self.candidate, proof)
        except RelayError as exc:
            if exc.code == Failure.REPLACE and self.current and self.record.key_id is None:
                self.lane.marker.rejected = self.fingerprint
                self.lane.marker.withdraw = False
                self.lane.commit(self.lane.marker.save, self.lane.engine)
                self._ordinary(True)
                return
            raise
        self.lane.check()
        if not self.current:
            self._install()
        self._active()

    def register(self):
        lane = self.lane
        pending = self.decision and self.decision.working
        if (not pending and not self.candidate and self.service.active == self.revision
                and lane.marker.withdraw and not lane.marker.deleting):
            return
        self.record = lane.relay.get()
        lane.check()
        self.remote = digest(self.record.key_id, self.record.state, self.record.on)
        if self.record.on:
            lane._remember(withdraw=True)
        if self.candidate and self.candidate.key_id == self.record.key_id:
            self._install()
            pending = False
        self.fingerprint = hashlib.sha256((self.revision + self.record.state).encode()).hexdigest()
        retired = lane.marker.rejected == self.fingerprint
        if lane.marker.rejected and not retired:
            lane.marker.rejected = ""
            lane.commit(lane.marker.save, lane.engine)
        if pending and self._resume(retired):
            return
        self._ordinary(retired)
