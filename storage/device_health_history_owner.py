"""Attribution of retained Health days, not authority to enroll, revoke or upload."""
from dataclasses import dataclass
import json

from storage.device_health_partition import proposals
from storage import device_channel_registry as links, device_health_data as data, device_health_source as sources
from storage.device_private_namespace import TABLES


@dataclass(frozen=True)
class HistoryOwner:
    instance: str
    subject: str
    email: str
    contrary: bool
    foreign_associations: tuple
    account: str | None = None

    @classmethod
    def capture(cls, reg, instance, subject, email):
        sources.require_transfer_settled(reg)
        run = getattr(reg, 'exec_driver_sql', None) or reg.execute
        contrary = bool(run(f'SELECT 1 FROM {links.observations.name} WHERE applied>0 AND subject<>? LIMIT 1',
                            (subject,)).fetchone())
        for key, raw in sources.publications(reg):
            try:
                slot = json.loads(raw)
                if slot['kind'] in ('legacy', 'ended_legacy'):
                    continue  # not an owner assertion
                grant = sources.published_grant(slot)
                owner = links.Owner(grant.binding, grant.instance, grant.owner, grant.pairing)
                if slot['kind'] != 'grant' or key not in (sources._slot_key(owner), sources.grant_key(grant)):
                    raise ValueError
                contrary |= grant.owner != subject
            except (ValueError, KeyError, TypeError, RecursionError):
                contrary = True  # uncertainty is not a clean negative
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
        account = self.account or self.subject
        for g, _ in proposals(db):
            contrary |= g.owner != self.subject
            if g.instance == self.instance:
                (own if (g.owner, g.account) == (self.subject, account) else other).add(g.mobile)
        if account != self.subject:
            key = data.enrollment_key(self.instance, self.subject, account)
            return ('d.instance_id=? AND d.id IN (SELECT value FROM json_each(?))', (key, json.dumps(sorted(own))))
        return ('''d.instance_id=? AND CASE WHEN d.id IN (SELECT value FROM json_each(?)) THEN 0
                WHEN d.owner_subject IS NOT NULL THEN d.owner_subject=?
                WHEN d.id IN (SELECT value FROM json_each(?)) THEN 1
                WHEN coalesce(d.owner,'')<>'' THEN d.owner=? ELSE ? END''',
                (self.instance, json.dumps(sorted(other)), self.subject, json.dumps(sorted(own)), self.email, not contrary))
