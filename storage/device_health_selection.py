"""Instance-scoped Health selection. Construct only from an admitted paired source.

A readable incumbent is not an adoptable credential. None of these selectors
publishes a link, extends activity, settles an owner, or synthesizes a grant.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import hashlib
import time

from core.mobile_health_authority import require_health_command_authority
from core.mobile_health_contract import MobileError
from storage import device_channel_registry as registry, device_health_source as sources


def unavailable():
    return MobileError('instance_eligibility_unavailable', 503)


# Only fields used for the producer/read, never historical person labels.
_COLUMNS = ('id,instance_id,credential_hash,last_seen,metrics,manifest,name,app_version,'
            'device_seq,polling_until,created_at,revoked_at')


def incumbent(db, instance, now):
    row = db.execute(f'SELECT {_COLUMNS} FROM devices WHERE instance_id=? AND revoked_at IS NULL '
                     'ORDER BY created_at DESC,id LIMIT 1', (instance,)).fetchone()
    if row is None:
        return None
    try:
        seen = datetime.fromisoformat(row['last_seen'])
        if seen.tzinfo is None or not 0 <= seen.timestamp() <= now:
            raise ValueError
    except (TypeError, ValueError, OverflowError, OSError):
        raise unavailable() from None
    return row if now - seen.timestamp() < registry.IDLE else None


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
    row = incumbent(db, owner.instance, now)
    if row is None:
        return src
    mid, digest = row['id'], row['credential_hash']
    if not sources.valid_digest(digest):
        # A channel-created row cannot become a legacy source if its grant
        # disappeared or belongs to a different registry generation.
        raise unavailable()
    from storage import mobile_read_proof as proof
    if proof._pending(reg, mid) or proof._retired(reg, owner.binding):
        raise unavailable()
    if proof._intent_generation(reg, mid) != 'initial':
        return sources.Source('ended-local:' + sources.fingerprint(owner.instance, mid, digest))
    return sources.Source('local:' + sources.fingerprint(owner.instance, mid, digest), prior_mobile=mid)


_INSTANCE_WINNERS = """
    WITH ranked AS (
        SELECT h.rowid AS rid, ROW_NUMBER() OVER (
            PARTITION BY h.day ORDER BY (json_extract(h.item,'$.availability')!='empty') DESC,
                                        (h.device_id=?) DESC,h.received_at DESC,h.device_id
        ) AS rank FROM devices d JOIN health_days h ON h.device_id=d.id
        WHERE d.instance_id=? AND h.metric=? AND h.day BETWEEN ? AND ?
    ) SELECT h.day,CAST(h.item AS BLOB),h.received_at FROM ranked JOIN health_days h ON h.rowid=ranked.rid
      WHERE rank=1
"""


@dataclass(frozen=True)
class Selection:
    source: object
    instance: str
    mobile: str

    def status(self, *, proof):
        require_health_command_authority()
        return self.source.mobile_store()._status_selected(proof, self.device)

    def read(self, names, start, end, *, proof, caller, session_id=None, max_age=None, by=None, window=None):
        require_health_command_authority()
        return self.source.mobile_store()._read_selected(names, start, end, caller=caller, session_id=session_id,
                            max_age=max_age, by=by, proof=proof, window=window, selection=self)

    def device(self, db):
        row = incumbent(db, self.instance, time.time())
        if row is None or row['id'] != self.mobile:
            raise unavailable()
        return row

    def snapshot(self, db, device, name, start, end, history):
        require_health_command_authority()
        params = (self.mobile, self.instance, name, start, end)
        rows = {day: (raw, received) for day, raw, received in db.execute(_INSTANCE_WINNERS, params)}
        gaps = {r[0] for r in db.execute('SELECT day FROM health_history_gaps WHERE device_id=? AND metric=? '
                                         'AND day BETWEEN ? AND ?', (self.mobile, name, start, end))} if history else set()
        return rows, gaps
