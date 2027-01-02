"""Instance-scoped Health selection. Construct only from an admitted paired source.

A readable incumbent is not an adoptable credential. None of these selectors
publishes a link, extends activity, settles an owner, or synthesizes a grant.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, replace
from datetime import datetime
import hashlib
import time

from core.mobile_health_authority import require_health_command_authority
from core.mobile_health_contract import MobileError
from storage import device_channel_registry as registry, device_health_data as data, device_health_source as sources
from storage import device_request_store as queue


def unavailable():
    return MobileError('instance_eligibility_unavailable', 503)


# Only fields used for the producer/read, never historical person labels.
_COLUMNS = ('id,instance_id,credential_hash,last_seen,metrics,manifest,name,app_version,'
            'device_seq,polling_until,created_at,revoked_at')


def exact_device(db, instance, mobile):
    # The registry, not a legacy heartbeat or a newer unrelated private row,
    # establishes which published producer is usable.
    return db.execute(f'SELECT {_COLUMNS} FROM devices WHERE instance_id=? AND id=? AND revoked_at IS NULL',
                      (instance,mobile)).fetchone()


def incumbent(db, instance, now, *, subject):
    row = db.execute(f'SELECT {_COLUMNS} FROM devices WHERE instance_id=? AND revoked_at IS NULL '
                     'ORDER BY created_at DESC,id LIMIT 1', (instance,)).fetchone()
    if row is None:
        return None
    if not subject or db.execute('SELECT 1 FROM devices WHERE id=? AND owner_subject=?',
                                 (row['id'], subject)).fetchone() is None:
        return None
    try:
        seen = datetime.fromisoformat(row['last_seen'])
        if seen.tzinfo is None or not 0 <= seen.timestamp() <= now:
            raise ValueError
    except (TypeError, ValueError, OverflowError, OSError):
        raise unavailable() from None
    return row if now - seen.timestamp() < registry.IDLE else None


def catalog_device(reg, db, source, instance, binding, subject, now):
    """Project a published grant by its registry clock, or a live legacy incumbent."""
    from config.v2_config import V2Config
    from core.handlers.devices import _scope
    from core.mobile_health_contract import ChannelRegistryUnavailable
    if not subject:
        return None
    scope = _scope(V2Config.load())
    if scope[:2] != (instance,binding):
        return None
    owner = registry.Owner(binding,instance,subject,scope[2])
    slot = sources.slot(reg,owner)
    if not slot or slot['kind'] == 'legacy':
        row = incumbent(db,instance,now,subject=subject)
        # Before partition a member may still occupy the shared TEXT scope.
        # A channel phone is never an unlinked legacy enrollment of the owner.
        return row if row is not None and sources.valid_digest(row['credential_hash']) else None
    current = sources.current(reg,owner,now)
    if current.grant is None:
        return None
    # Consent can publish before its private proposal is applied. In that case
    # the catalog still shows the independent registry fact, without metrics.
    try:
        from storage import mobile_read_proof as proof
        if proof._pending(reg, current.grant.mobile) or proof._retired(reg, owner.binding):
            return None
        selected = Selection.published(source, reg, {'published_identity': current.grant.identity})
        if selected.awaiting_application(db):
            return WaitingForPhone(current.grant.mobile)
        return selected.device(db)
    except ChannelRegistryUnavailable:
        raise
    except MobileError:
        return None


APPROVED_WAITING_FOR_PHONE = 'health_approved_waiting_for_phone'


@dataclass(frozen=True)
class WaitingForPhone:
    mobile: str


def enrollment(row):
    if row is None:
        return None
    return dict(id=row['id'], instance_id=row['instance_id'], grant=hashlib.sha256(row['metrics'].encode()).hexdigest())


def local_source(reg, db, owner, src, now):
    """Bind a non-adoptable incumbent to the existing display/approval generation.

    Do not search past a known retirement, bridge an absent published grant,
    or use the local bearer to infer the installation. Only S1b indexes adoption.
    """
    if src.stamp != 'initial':
        return src
    row = incumbent(db, owner.instance, now, subject=owner.subject)
    if row is None:
        return src
    mid, digest = row['id'], row['credential_hash']
    if not sources.valid_digest(digest) or reg.exec_driver_sql(
            f'SELECT 1 FROM {registry.digests.name} WHERE digest=? OR adoption_id=? LIMIT 1', (digest,mid)).first():
        # A channel-created row cannot become a legacy source if its grant
        # disappeared or belongs to a different registry generation.
        raise unavailable()
    from storage import mobile_read_proof as proof
    if proof._pending(reg, mid) or proof._retired(reg, owner.binding):
        raise unavailable()
    # A completed check can leave the phone live. Its intent permanently fences
    # adoption, not reads; a later intent must invalidate an already displayed offer.
    try:
        generation = proof._intent_generation(reg, mid)
        if generation != 'initial' and not registry.usable_epoch(generation):
            raise ValueError
    except (ValueError, TypeError, RecursionError):
        raise unavailable() from None
    return sources.Source('local:' + sources.fingerprint(owner.instance, mid, digest, generation),
                          prior_mobile=mid, local_digest=digest)


_INSTANCE_WINNERS = """
    WITH ranked AS (
        SELECT h.rowid AS rid, ROW_NUMBER() OVER (
            PARTITION BY h.day ORDER BY (json_extract(h.item,'$.availability')!='empty') DESC,
                                        (h.device_id=?) DESC,h.received_at DESC,h.device_id
        ) AS rank FROM devices d JOIN health_days h ON h.device_id=d.id
        WHERE {eligible} AND h.metric=? AND h.day BETWEEN ? AND ?
    ) SELECT h.day,CAST(h.item AS BLOB),h.received_at FROM ranked JOIN health_days h ON h.rowid=ranked.rid
      WHERE rank=1
"""


@dataclass(frozen=True)
class Selection:
    source: object
    instance: str
    mobile: str
    grant: data.Grant | None = None
    digest: str | None = None
    queue_id: str | None = None
    subject: str | None = None
    history_owner: object | None = None

    def for_history(self, reg, subject, email):
        from storage.device_health_history_owner import HistoryOwner
        history = HistoryOwner.capture(reg, self.instance, subject, email)
        return replace(self, history_owner=replace(history, account=self.grant.account if self.grant else subject))

    @classmethod
    def published(cls, source, reg, producer):
        """Resolve only the grant from the checked registry row, never one named by a phone."""
        execute = getattr(reg, 'exec_driver_sql', None) or reg.execute
        marker = execute("SELECT value_json FROM state_meta WHERE key='device_channel_queue_incarnation_v1'").fetchone()
        if marker is None:
            raise unavailable()
        grant = data.Grant(**json.loads(producer['published_identity']))
        return cls(source, grant.instance, grant.mobile, grant=grant, queue_id=queue.marker_identity(marker[0]))

    def awaiting_application(self, db):
        queue.require_incarnation(db, self.queue_id)
        proposal, _ = data.checked_proposal(db, self.grant)
        return proposal['applied'] == 0

    def status(self, *, proof):
        require_health_command_authority()
        return self.source.mobile_store()._status_selected(proof, self.device)

    def read(self, names, start, end, *, proof, caller, session_id=None, max_age=None, by=None, window=None):
        require_health_command_authority()
        return self.source.mobile_store()._read_selected(names, start, end, caller=caller, session_id=session_id,
                            max_age=max_age, by=by, proof=proof, window=window, selection=self)

    def device(self, db):
        self.source.mobile_store()._check_transaction(db)
        row = (exact_device(db, data.private_key(self.grant), self.mobile) if self.grant is not None
               else incumbent(db, self.instance, time.time(), subject=self.subject))
        if self.queue_id is not None:
            queue.require_incarnation(db, self.queue_id)
        if row is None and self.grant and self.grant.account != self.grant.owner:
            # Read-only status can precede partitioning. The exact publication
            # and its applied receipt below still have to name this enrollment.
            row = exact_device(db, self.instance, self.mobile)
        if row is None or row['id'] != self.mobile or (self.digest is not None and row['credential_hash'] != self.digest):
            raise unavailable()
        if self.grant is not None:
            g = self.grant
            proposal, names = data.checked_proposal(db, g)
            if not proposal['applied'] or (g.instance,g.mobile) != (self.instance,self.mobile):
                raise unavailable()
            if (set(data.stored_metrics(row['metrics'])) != set(names)
                    or type(row['device_seq']) is not int or row['device_seq'] < 0):
                raise unavailable()
        return row

    def snapshot(self, db, device, name, start, end, history):
        require_health_command_authority()
        if self.history_owner is None:
            raise unavailable()
        eligible, args = self.history_owner.predicate(db)
        params = (self.mobile, *args, name, start, end)
        rows = {day: (raw, received) for day, raw, received in db.execute(_INSTANCE_WINNERS.format(eligible=eligible), params)}
        gaps = {r[0] for r in db.execute('SELECT day FROM health_history_gaps WHERE device_id=? AND metric=? '
                                         'AND day BETWEEN ? AND ?', (self.mobile, name, start, end))} if history else set()
        return rows, gaps
