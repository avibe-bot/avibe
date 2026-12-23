"""Recovery of a mail registration, inside the exchange's cross-process lane.

A decision is *not* permission to replace whatever is current. Compare the
admission, both snapshots and the reason before beginning, and use only the
observed directory state on PUT. A directory-confirmed candidate is an outcome,
not a request to rotate again. Resolve that case before every policy check.
"""
from __future__ import annotations

import hashlib
from dataclasses import asdict, replace
from pathlib import Path

from sqlalchemy import select

from config.v2_config import config_file_lock
from core import mail, mail_checks, mail_holds, mail_state
from core.inbox_events import bus
from core.mail import MailStore
from core.mail_exchange import State, _now, _Pause, _Round
from core.mail_pins import Binding
from core.mail_relay import Failure, RelayError
from core.mail_state import Decision, digest
from storage.db import get_cached_sqlite_engine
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
        self.raw = None
        with config_file_lock():
            lane.check()
            try:
                self.raw = identity._read_file(damaged_ok=True)
            except (identity.MailIdentityUnavailableError, OSError):
                # No exact, private snapshot: never offer to overwrite it.
                self._unreadable(replaceable=False)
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
        store = self.lane.store.store
        if decision.phase in ("dispatch", "install"):
            # Force prior releases through the WAL before the remote cutover
            # or an atomic slot promotion (including a recovered registration).
            database = self.lane.engine.url.database
            if not database or database == ":memory:":
                raise _Pause(State.RETRY)
            full = get_cached_sqlite_engine(Path(database), synchronous_full=True)
            if full.url.database != database:
                raise _Pause(State.RETRY)
            store = MailStore(full, self.lane.config)
        with config_file_lock():
            self.lane.check()
            with store._connection(write=True) as conn:
                if mail_state.read(conn) != self.decision or conn.execute(mail_state.SWITCH_ROW).first() != self.lane.switch:
                    raise _Pause(State.RETRY)
                decision.save(conn)
        self.decision = self.lane.decision = decision

    def _move(self, phase, **values):
        self._save(replace(self.decision, phase=phase, **values))

    def _finish(self, *, unchanged=False):
        self._move("unchanged" if unchanged and self.decision.seen and not self.decision.discarded else "done", after="")
        bus.publish(mail_state.UPDATED, {})

    def _publish(self, phase, current, candidate):
        """Journal the only acceptable postimage before file publication."""
        after = identity.revision(self.scope, identity._encode(self.scope, current, candidate))
        # A predecessor can register and install a staged first pair before
        # this build reaches dispatch. Remember only the exact postimage.
        installed = self.decision.installed
        if phase == "stage":
            installed = self._installed_digest(candidate) if candidate else ""
        self._move(phase, revision=self.revision, after=after, installed=installed)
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
            query = query.where(held.c.recipient_key_id.not_in(keep))
        return query.limit(64)

    def _waiting(self, binding):
        with self.lane.engine.connect() as conn:
            return conn.scalar(self._held(binding).where((held.c.state != "aging") |
                               (held.c.expires_at > mail._now().isoformat()))) is not None

    def _cleanup(self, binding, keep=None):
        # Separate short reservations: per-sender limits do not bound the
        # number of senders. No new holds can arrive in this exchange lane.
        deleted = 0
        while True:
            with config_file_lock():
                self.lane.check()
                with self.lane.store.store._connection(write=True) as conn:
                    if mail_state.read(conn) != self.decision or conn.execute(mail_state.SWITCH_ROW).first() != self.lane.switch:
                        raise _Pause(State.RETRY)
                    ids = conn.scalars(self._held(binding, keep=keep)).all()
                    if not ids:
                        break
                    deleted += conn.execute(held.delete().where(held.c.sequence.in_(ids))).rowcount
        if deleted:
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
        self._used()
        return True

    def _retry_all(self):
        self._save(replace(self.decision, checked=0))
        raise _Pause(State.RETRY)

    def _settle(self, *, committed=False):
        # One proof for both cutover and recovery after a previous build.
        # Error 70 is ambiguous: the old key must fail between *successful*
        # candidate operations, and still fail after the last attempted open.
        self._attest("candidate")
        if not self.current:
            return
        opens = self._old_opens()
        if opens and not committed and self.decision.cause == "unreadable":
            self._reject()
            raise _Pause(State.RETRY)
        self._drain(lost=not opens and (committed or bool(self.decision.seen)))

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
                if lost:
                    # A successful open contradicts the loss hypothesis for
                    # *every* earlier skip, even a skip on the preceding page.
                    self._retry_all()
        if lost:
            self._attest("candidate")
            if self._old_opens():
                self._retry_all()
        if after != self.decision.checked:
            self._save(replace(self.decision, checked=after))
        with self.lane.engine.connect() as conn:
            remain = select(held.c.sequence).filter_by(**asdict(self.lane.binding), state="ready", recipient_key_id=key)
            if conn.scalar(remain.where(held.c.sequence > after).limit(1)) is not None:
                raise _Pause(State.RETRY)

    def _install(self):
        # Dispatch was fenced and drained before PUT. Older versions can also
        # leave two slots without a decision; protect any approvals there too.
        job = self.decision
        # A named first pair is ordinary registration. Only an exact owner
        # receipt can carry cleanup authority across a crash or re-pairing.
        chosen = job and job.seen and job.installed == self._installed_digest(self.candidate)
        if not self.current and not chosen:
            self._save(Decision("drain", self.lane.pairing, self.revision, self.remote, "empty"))
        elif (not job or not job.working or job.pairing != self.lane.pairing
              or self.revision not in (job.revision, job.after) or job.phase == "asked"):
            self._save(Decision("drain", self.lane.pairing, self.revision, self.remote, "named",
                                seen=job.seen if chosen else None, installed=job.installed if chosen else ""))
        if self.current:
            with self.lane.engine.connect() as conn:
                approved = conn.scalar(select(held.c.sequence).filter_by(**asdict(self.lane.binding), state="ready",
                                       recipient_key_id=self.current.key_id).limit(1))
            if approved is not None:
                # An older build may have released another approval after PUT.
                # The relay already names the candidate; recover even if there
                # is no journal. Uncertain custody or a quota still blocks us.
                self._settle(committed=True)
        self._publish("install", self.candidate, None)
        self._installed()

    def _installed_digest(self, slot):
        return hashlib.sha256(identity._encode(self.scope, slot, None)).hexdigest()

    def _installed(self):
        if self.decision.cause != "empty":
            self._reconcile_holds()
        self._finish()

    def _reconcile_holds(self):
        # Only a confirmed cutover authorizes this. A working file restored
        # during ordinary registration proves nothing about older holds.
        keep = tuple(slot.key_id for slot in (self.current, self.candidate) if slot)
        with self.lane.engine.connect() as conn:
            obsolete = conn.scalar(self._held(self.lane.binding, keep=keep))
        # A missing file is not consent to discard another pairing's holds.
        if obsolete is not None:
            self._cleanup(self.lane.binding, keep)

    def _reject(self, *, retired=False, unchanged=True):
        # A prior timed-out PUT may arrive after a later, definitive failure.
        # Only a retired pair is guaranteed never to be accepted.
        if retired and self.candidate:
            self._publish("reject", self.current, None)
        self._finish(unchanged=unchanged)

    def _dispatch(self):
        if self.foreign:
            # Persist this before the first deletion, including a crash inside
            # a multi-page cleanup. Never say nothing changed after this point.
            self._move("foreign", discarded=True)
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
        self._settle()
        self._move("dispatch", revision=self.revision, after="",
                   installed=self._installed_digest(self.candidate))
        self.lane._remember(withdraw=True)
        proof = self._attest("candidate")
        try:
            self.lane.relay.put(self.record.state, self.candidate, proof)
        except RelayError as exc:
            if exc.record and exc.record.key_id == self.candidate.key_id:
                self._install()
                if exc.record.on:
                    self._active()
                    return
            elif exc.code == Failure.LIMIT or exc.code.uncertain_after_write:
                raise
            elif self.decision.discarded and exc.code == Failure.REPLACE:
                self._publish("stage", None, None)
            else:
                self._reject(retired=exc.code == Failure.REPLACE, unchanged=not exc.record)
            raise
        self.lane.check()
        self._install()
        self._active()

    def _active(self):
        self.service.active = self.revision
        self.service.candidate_recheck = _now() + 3600 if self.candidate else 0
        self.service.address_until = 0
        self._used()
        self.lane.attested = True

    def _used(self):
        if self.lane.marker.unavailable_since:
            self.lane.marker.unavailable_since = 0
            self.lane.marker.unavailable_slot = ""
            self.lane.commit(self.lane.marker.save, self.lane.engine)

    def _offer(self, cause):
        view = replace(self.lane.view, line="letters_left" if cause in ("foreign", "retired") else "key_gone",
                       revision=self.revision, remote=self.remote, cause=cause)
        previous = self.service.observation
        if self.decision and self.decision.seen == previous.seen:
            previous = mail_state.Observation()
        self.lane.view = view.offer(previous)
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
        if (job.phase in ("stage", "dispatch", "install") and job.installed and self.current
                and self.record.key_id == self.current.key_id and hashlib.sha256(self.raw).hexdigest() == job.installed):
            # A same-instance repair changed the pairing, or a predecessor
            # finished promotion. This is the exact committed postimage, not
            # authority for another registration or cleanup of any other file.
            self._installed()
            return False
        if job.pairing != self.lane.pairing or self.revision not in (job.revision, job.after):
            self._finish(unchanged=job.phase == "asked" or self.remote == job.remote)
            raise _Pause(State.RETRY)
        if job.phase == "install" and self.revision == job.after:
            self._installed()
            return False
        if job.phase == "reject":
            self._reject(retired=True)
            raise _Pause(State.RETRY)
        if self.remote != job.remote or job.cause == "named" or job.phase == "install":
            self._finish(unchanged=job.phase == "asked" or self.remote == job.remote)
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

    def _unreadable(self, *, replaceable=True):
        self.service.active = None  # Do not skip proving use once the file is readable again.
        marker = self.lane.marker
        # Staging another pair beside the same key is not a successful use.
        key = self.current or self.candidate
        if key:
            slot = digest(key.key_id)
        else:
            slot = hashlib.sha256(self.raw).hexdigest() if self.raw is not None else ""
        if not marker.unavailable_since or marker.unavailable_slot != slot:
            marker.unavailable_since, marker.unavailable_slot = _now(), slot
            self.lane.commit(marker.save, self.lane.engine)
        age = _now() - marker.unavailable_since
        if age > 86400 and replaceable:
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
        except custody.MailCustodyError as exc:
            if exc.authorization_required:
                raise
            if self.current:
                self._unreadable(replaceable=isinstance(exc, custody.SlotUnavailable))
            if isinstance(exc, custody.SlotUnavailable):
                self._replace_unpublished()
            raise
        self._used()
        self.lane._remember(withdraw=True)
        try:
            self.lane.relay.put(self.record.state, self.current or self.candidate, proof)
        except RelayError as exc:
            if exc.code == Failure.REPLACE and not self.current and self.record.key_id is None:
                self._replace_unpublished(retired=True)
                return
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

    def _replace_unpublished(self, *, retired=False):
        # Only first registration, after GET of an empty record and with no
        # holds. Prove new custody before replacing an unusable saved slot.
        if self.current or self.record.key_id is not None or self._waiting(self.lane.binding):
            raise _Pause(State.RETRY)
        self.lane.check()
        if retired:
            identity.drop_candidate(self.lane.snapshot, config=self.lane.config)
        else:
            helper = str(self.lane.config.agents.avault.cli_path or "avault")
            slot = custody.provision(helper, backend_origin=self.scope.backend_origin, instance_id=self.scope.instance_id)
            # The first PUT might still arrive. A single failed attest is
            # not loss: retry from disk between successful new-slot uses.
            self.lane.check()
            custody.attest(helper, slot)
            try:
                self._attest("candidate")
            except custody.SlotUnavailable:
                self.lane.check()
                custody.attest(helper, slot)
            else:
                self._used()
                raise _Pause(State.RETRY)
            with identity._registration_lock(), config_file_lock():
                self.lane.check()
                identity._publish(self.scope, self.raw, None, slot)
        raise _Pause(State.RETRY)

    def register(self):
        try:
            self._register()
        except custody.MailCustodyError as exc:
            if exc.authorization_required:
                raise
            # Provision and resumed registration can also lose the helper.
            # A missing helper explains a pause, never authorizes replacement.
            self._unreadable(replaceable=False)

    def _register(self):
        lane = self.lane
        pending = self.decision and self.decision.working
        # A retained candidate may still win a delayed PUT. Reconcile at most
        # hourly while the same current slot remains active. A directory state
        # conflict or a different file invalidates that fast path immediately.
        if (not pending and self.service.active == self.revision
                and (not self.candidate or 0 < self.service.candidate_recheck - _now() <= 3600)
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
