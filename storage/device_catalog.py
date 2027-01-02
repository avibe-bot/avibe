"""One authorized snapshot backs both device rows and mutations; callers own the SQLite transaction."""

from contextlib import closing, contextmanager
import sqlite3

from sqlalchemy import select

from storage import device_functions as gates, device_health_registry as mobile_registry, device_registry
from storage.device_functions import DeviceError
from storage.mobile_store import MobileStore, mobile_store_path
from storage.models import device_function_settings as settings, device_health_links as health


def _owns_health(row, viewer, owner_email, identity):
    subject = (identity or {}).get("owner_subject")
    if subject is None:
        return gates.owns(row, viewer, owner_email)
    return bool(viewer[2] and row["account"] and row["account"]["subject"] == subject
                and (viewer[1] is None or viewer[1] == subject))


_RELEASED_STORE = object()


@contextmanager
def _paired_reader(store):
    with closing(store.open_reader(5)) as reader:
        reader.row_factory = sqlite3.Row
        yield reader


def snapshot(conn, viewer, instance, owner_email, now, *, paths=None, health_identity=None,
             paired_store=_RELEASED_STORE, list_fields=None):
    binding, subject, owner, caller = viewer
    gates.live_caller(conn, viewer, now)
    listed = device_registry.list_devices(binding, subject, owner=owner, caller=caller, now=now, paths=paths, conn=conn)
    rows = {row["id"]: row for row in listed}
    query = select(settings).where(settings.c.binding == binding)
    if not owner:
        query = query.where(settings.c.subject == subject)
    preferences = {r["device_id"]: r for r in conn.execute(query).mappings()}
    for key, row in rows.items():
        account = row["account"]
        row["group"] = (
            "unattributed"
            if not account
            else (
                "mine" if (account["subject"] == subject if subject else account["login_role"] == "owner") else "others"
            )
        )
        own = gates.owns(row, viewer, owner_email)
        pref = preferences.get(key, {})
        enrolled = row["capabilities"]["push_enabled"]
        functions = [
            {
                "kind": "notifications",
                "on": bool(enrolled and pref.get("notifications_on", 1)),
                "can_change": bool(own and enrolled),
            }
        ]
        if not row["push_only"] and (row["kind"] == "iphone_app" or pref.get("schedule_capable")):
            functions.append({"kind": "schedule", "on": bool(pref.get("schedule_on", 1)), "can_change": own})
        row["functions"] = functions
    if list_fields is not None:
        # Only the list receives other people's metadata. Mutation snapshots
        # and the activity/audit surface retain their existing authorization.
        from core.mobile_health_contract import ChannelRegistryUnavailable, MobileError
        history, own = _health_for_list(conn, rows, viewer, instance, health_identity, paired_store, now)
        list_fields.update(health_history=history, _own_health=own or history is True)
        try:
            return _owner_health(conn, rows, viewer, instance, owner_email, now, health_identity, paired_store)
        except ChannelRegistryUnavailable:
            raise
        except (MobileError, sqlite3.Error, OSError, ValueError, TypeError, KeyError, RecursionError):
            return rows, {}, []  # a damaged owner record does not hide a member's phone
    return _owner_health(conn, rows, viewer, instance, owner_email, now, health_identity, paired_store)


def _owner_health(conn, rows, viewer, instance, owner_email, now, health_identity, paired_store):
    binding, _, owner, _ = viewer
    active_ids = {}
    unlinked = []
    health_scope = health_identity if health_identity is not None else (
        {"id": instance, "owner": owner_email} if instance and owner_email else {}
    )
    store = paired_store
    if owner and health_scope:
        if store is _RELEASED_STORE:
            store = MobileStore() if mobile_store_path().exists() else None
    if owner and health_scope and store is not None:
        with (store.transaction() if paired_store is _RELEASED_STORE else _paired_reader(store)) as mobile:
            for mid, func, legacy in mobile_registry.scoped_rows(mobile, health_scope["id"], health_scope["owner"], health_scope.get("owner_subject"),
                                                                 registry=conn, binding=binding):
                link = (
                    conn.execute(select(health).where(health.c.mobile_id == mid, health.c.binding == binding))
                    .mappings()
                    .first()
                )
                row = rows.get(link["device_id"]) if link else None
                if (not row or row['push_only'] or not row['account'] or row['account']['subject'] != link['subject']
                        or not _owns_health(row, viewer, owner_email, health_scope)):
                    if legacy is not None:
                        unlinked.append(legacy)
                    continue
                ids = active_ids.setdefault(row["id"], [])
                ids.append(mid)
                existing = next((f for f in row["functions"] if f["kind"] == "health"), None)
                if not existing:
                    row["functions"].append({**func, "can_change": True})
                else:
                    existing["data"] = sorted(set(existing["data"]) | set(func["data"]))
                    if func.get("syncedAt", "") > existing.get("syncedAt", ""):
                        existing["syncedAt"] = func["syncedAt"]
    if owner and health_scope.get('owner_subject') and health_scope.get('id') == instance:
        _published_health(conn, rows, active_ids, viewer, instance, owner_email, health_scope, now,
                          paired_store=None if paired_store is _RELEASED_STORE else paired_store)
    return rows, active_ids, unlinked


def _published_health(conn, rows, active, viewer, instance, owner_email, identity, now, *, paired_store=None):
    """Consent is published before the first private enrollment row exists."""
    from core import device_channel_release
    if not device_channel_release.SHIPS_V1:
        return
    from config.v2_config import V2Config
    from core.handlers.devices import _scope
    from core.mobile_health_contract import ChannelRegistryUnavailable, MobileError
    from storage import device_health_retirement as retire, device_health_source as sources
    try:
        scope = _scope(V2Config.load())
        if scope[:2] != (instance, viewer[0]):
            return
        owner = retire.observed_owner(conn, scope)
        if owner is None or owner.subject != identity['owner_subject']:
            return
        current = sources.current(conn, owner, now)
        grant = current.grant
        legacy = current.legacy
        if paired_store is not None and legacy and legacy['mobile'] in active.get(legacy['device'], ()):
            from storage.models import state_meta
            if conn.scalar(select(state_meta.c.key).where(state_meta.c.key == 'device.health.disconnect.'+legacy['mobile'])):
                return
            from storage.device_cutover import CutoverNotReady
            import time
            try:
                with _paired_reader(paired_store) as private:
                    proved = sources.legacy_device(conn, private, owner, legacy, time.time(), allow_ended=True)
            except (sqlite3.Error, OSError, CutoverNotReady):
                proved = None  # only this optional private read failed; keep ordinary data and history
            if proved is not None:
                for function in rows[legacy['device']]['functions']:
                    if function['kind'] == 'health':
                        function['legacy_health_awaiting_adoption'] = True
    except ChannelRegistryUnavailable:
        raise
    except MobileError:
        return  # no new Settings authority on unavailable evidence
    row = rows.get(grant.device) if grant else None
    if (not row or row['push_only'] or not row['account'] or row['account']['subject'] != grant.account
            or not _owns_health(row, viewer, owner_email, identity)):
        return
    if grant.mobile not in active.setdefault(grant.device, []):
        active[grant.device].append(grant.mobile)
    if not any(f['kind'] == 'health' for f in row['functions']):
        row['functions'].append({'kind':'health', 'on':True, 'data':[], 'can_change':True})


def _history_for_list(reg, private, instance, subject, account, email):
    """Existence and custody only. Never open a metric or authorize a read."""
    import json
    from storage.device_health_data import enrollment_key
    from storage.device_health_partition import receipts
    from storage.device_health_history_owner import HistoryOwner
    mobiles, own = set(), False
    for g, proposal in receipts(private, applied_only=False):
        if not g or (g.owner, g.account) != (subject, account):
            continue
        if proposal['applied'] and (account == subject or proposal['mode'] == 'new'):
            own = True  # Self-clear follows custody across a same-owner rebind.
            if g.instance == instance:
                mobiles.add(g.mobile)
    if mobiles:
        # Count only this instance's days, before or after the private split.
        params = (json.dumps(sorted(mobiles)), instance, enrollment_key(instance, subject, account))
        if private.execute('SELECT 1 FROM health_days h JOIN devices d ON d.id=h.device_id '
                           'WHERE d.id IN (SELECT value FROM json_each(?)) AND d.instance_id IN (?,?) LIMIT 1',
                           params).fetchone():
            return True, True
    if account != subject:
        return False, own
    # The owner's existing predicate also knows the pre-channel enrollments.
    proof = HistoryOwner.capture(reg, instance, subject, email)
    eligible, params = proof.predicate(private)
    return private.execute('SELECT 1 FROM health_days h JOIN devices d ON d.id=h.device_id '
                           f'WHERE {eligible} LIMIT 1', params).fetchone() is not None, own


def _health_for_list(reg, rows, viewer, instance, identity, store, now):
    """Read only. Extend the owner's existing catalog, never mutation or audit authority."""
    from config.v2_config import V2Config
    from core.handlers.devices import _scope
    from core.mobile_health_contract import MobileError
    from storage import device_health_retirement as retire, device_health_source as sources, mobile_read_proof as proof
    from storage.device_health_access import closed
    from storage.device_health_selection import APPROVED_WAITING_FOR_PHONE, Selection

    if store is None or not instance:
        return False, False
    scope = _scope(V2Config.load())
    if scope[:2] != (instance, viewer[0]) or proof._retired(reg, viewer[0]):
        return None, False
    owner = retire.observed_owner(reg, scope)
    # Only a remembered owner (or his own original grant) can see others.
    owner_sub = identity.get('owner_subject') if identity and identity.get('id') == instance else None
    if owner and owner_sub and owner.subject != owner_sub:
        return None, False
    account = viewer[1] or owner_sub
    subject = owner.subject if owner else owner_sub
    if not subject or not account or (account == subject and owner_sub != subject):
        return False, False
    history = False
    has_own_source = False
    with _paired_reader(store) as private:
        try:
            history, has_own_source = _history_for_list(reg, private, instance, subject, account,
                                                        (identity or {}).get('owner'))
        except (MobileError, sqlite3.Error, OSError):
            history = None  # Unknown history does not make the phone list unavailable.
        if owner is None:
            return history, False
        for row in rows.values():
            person = (row.get('account') or {}).get('subject')
            if (not person or person == subject or row['push_only'] or row['kind'] != 'iphone_app'
                    or person != account and not (viewer[2] and account == owner_sub == subject)):
                continue
            try:
                src = sources.current(reg, owner, now, person, allow_closed=True)
                if not src.grant or src.grant.device != row['id'] or proof._pending(reg, src.grant.mobile):
                    continue
                selection = Selection.published(private.paired_source, reg, {'published_identity': src.grant.identity})
                awaiting = selection.awaiting_application(private)
                has_own_source |= person == account
                if closed(reg, owner, person):
                    continue  # self-clear survives closure, but no phone function does
                if awaiting:
                    feature = {'kind':'health', 'on':True, 'data':[], 'diagnostic':{'code':APPROVED_WAITING_FOR_PHONE}}
                else:
                    device = selection.device(private)
                    _, feature, _ = next(mobile_registry.paired_rows(private, device['id'], device['instance_id']))
                row['functions'].append({**feature, 'can_change': person == account})
            except (MobileError, sqlite3.Error, OSError, ValueError, TypeError, KeyError, StopIteration, RecursionError):
                continue  # A broken member record never takes away a sibling's row.
    return history, has_own_source


def _channel_withdraw(conn, instance, binding, *, device=None, mobile=None, source=None):
    from core import device_channel_release
    if not device_channel_release.SHIPS_V1:
        return False
    from config.v2_config import V2Config
    from core.handlers.devices import _scope
    from core.mobile_health_contract import MobileError
    from storage import device_health_retirement as retire
    try:
        scope = _scope(V2Config.load())
        if scope[:2] != (instance,binding):
            raise DeviceError('device_access_forbidden',403)
        owner = retire.observed_owner(conn,scope)
        retire.withdraw(conn,owner,scope=scope,device=device,mobile=mobile,caller='devices',source=source)
        # A named non-source was adjudicated too. Never fall through to a
        # private revoke just because it was (correctly) a no-op.
        return True
    except MobileError as exc:
        raise DeviceError(exc.code,exc.status) from None


def change(conn, viewer, instance, owner_email, device, kind, on, now, *, health_identity=None, source=None):
    store = source.existing_store() if source is not None else _RELEASED_STORE
    rows, active, unlinked = snapshot(conn, viewer, instance, owner_email, now, health_identity=health_identity, paired_store=store)
    if kind == "unlinkedHealth":
        if not viewer[2] or not any(h["pairing_id"] == device for h in unlinked):
            raise DeviceError("device_not_found", 404)
        if not _channel_withdraw(conn,instance,viewer[0],mobile=device,source=source):
            MobileStore().revoke(device_id=device, caller="devices")
        return {"ok": True}
    row = rows.get(device)
    if not row:
        raise DeviceError("device_not_found", 404)
    own = (_owns_health(row, viewer, owner_email, health_identity) if kind == "health"
           else gates.owns(row, viewer, owner_email))
    if not own:
        raise DeviceError("device_access_forbidden", 403)
    feature = next((f for f in row["functions"] if f["kind"] == kind), None)
    if feature is None or not feature["can_change"]:
        raise DeviceError("device_enrollment_required", 409)
    if kind == "health":
        if not _channel_withdraw(conn,instance,viewer[0],device=device,source=source):
            for mid in active[device]:
                MobileStore(existing_only=True).revoke(device_id=mid, caller="devices")
        return {"function": {"kind": "health", "on": False, "data": [], "can_change": False}}
    gates.preference(conn, viewer[0], row["account"]["subject"], device, **{kind + "_on": int(on)})
    return {"function": {**feature, "on": on}}
