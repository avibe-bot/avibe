"""Attribution of retained Health days, not authority to enroll, revoke or upload."""
from dataclasses import dataclass
import json

from core.mobile_health_contract import MobileError
from storage import device_channel_registry as links, device_health_data as data, device_health_source as sources
from storage.device_private_namespace import TABLES


@dataclass(frozen=True)
class HistoryOwner:
    instance: str
    subject: str
    email: str
    contrary: bool
    foreign_associations: tuple

    @classmethod
    def capture(cls, reg, instance, subject, email):
        sources.require_transfer_settled(reg)
        run = getattr(reg, 'exec_driver_sql', None) or reg.execute
        contrary = bool(run(f'SELECT 1 FROM {links.observations.name} WHERE applied>0 AND subject<>? LIMIT 1',
                            (subject,)).fetchone())
        for key, raw in run('SELECT key,value_json FROM state_meta WHERE key GLOB ?', (sources.SLOT_PREFIX + '*',)):
            try:
                slot = json.loads(raw)
                if slot['kind'] in ('legacy', 'ended_legacy'):
                    continue  # not an owner assertion
                grant = sources.published_grant(slot)
                owner = links.Owner(grant.binding, grant.instance, grant.owner, grant.pairing)
                if slot['kind'] != 'grant' or key != sources._slot_key(owner):
                    raise ValueError
                contrary |= grant.owner != subject
            except (ValueError, KeyError, TypeError, RecursionError):
                contrary = True  # uncertainty is not a clean negative
        # A new binding starts a new observation history, even at the same
        # instance ID. Neither a recycled email nor silence about the old
        # owner proves continuity. Keep the legacy fallbacks only across
        # positively matching retirements. Explicit subjects and checked
        # channel grants still select their own rows independently below.
        prefix = links.device_registry._RETIRED_REGISTRY
        if run(f'''SELECT 1 FROM state_meta r WHERE r.key GLOB ? AND NOT EXISTS (
                    SELECT 1 FROM {links.observations.name} o
                    WHERE o.binding=substr(r.key,?) AND o.instance_id=? AND o.applied>0 AND o.subject=?
                ) LIMIT 1''', (prefix + '*', len(prefix) + 1, instance, subject)).fetchone():
            email, contrary = '', True
        foreign = tuple(r[0] for r in run('SELECT mobile_id FROM device_health_links WHERE linked_at IS NOT NULL '
                                          'AND subject IS NOT ? ORDER BY mobile_id', (subject,)))
        return cls(instance, subject, email or '', contrary, foreign)

    def predicate(self, db):
        """Return the same enrollment predicate before either EXISTS or per-day ranking."""
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
        contrary = self.contrary or bool(db.execute('SELECT 1 FROM devices WHERE id IN (SELECT value FROM json_each(?)) LIMIT 1',
                                                    (json.dumps(self.foreign_associations),)).fetchone())
        for table in ('devices', 'requests', 'pairings', 'history_owner'):
            if table != 'history_owner' or TABLES[table] in tables:
                contrary |= bool(db.execute(f'SELECT 1 FROM {table} WHERE owner_subject IS NOT NULL AND owner_subject<>? LIMIT 1',
                                            (self.subject,)).fetchone())
        own, other = set(), set()
        if 'channel_health_proposals' in tables:
            for raw, in db.execute('SELECT identity FROM channel_health_proposals WHERE applied=1'):
                try:
                    g = sources.published_grant(dict(grant=json.loads(raw), replay=None))
                    p, _ = data.checked_proposal(db, g)
                    if p['applied'] != 1:
                        raise ValueError
                    contrary |= g.owner != self.subject
                    if g.instance == self.instance:
                        (own if g.owner == self.subject else other).add(g.mobile)
                except (ValueError, KeyError, TypeError, MobileError, RecursionError):
                    raise data.unavailable() from None
        return ('''d.instance_id=? AND CASE WHEN d.owner_subject IS NOT NULL THEN d.owner_subject=?
                WHEN d.id IN (SELECT value FROM json_each(?)) THEN 0
                WHEN d.id IN (SELECT value FROM json_each(?)) THEN 1
                WHEN coalesce(d.owner,'')<>'' THEN d.owner=? ELSE ? END''',
                (self.instance, self.subject, json.dumps(sorted(other)), json.dumps(sorted(own)), self.email, not contrary))
