"""Agent discovery uses registry facts only; it never opens the private request store."""
from __future__ import annotations

import json
import socket
import time

from sqlalchemy import select, literal

from vibe.system_secrets import remote_config_lock as config_file_lock
from core.device_channel_release import configured_browser_account_channel
from core.handlers import devices, device_schedule as service
from core.mobile_health_contract import MobileError
from storage import device_channel_registry as links, device_guard
from storage.db import get_cached_sqlite_engine
from storage.device_push_registry import exact_native_target
from storage.models import device_schedule_links as legacy, state_meta
from storage.remote_access_authorization_service import REVOKED_BROWSER_SESSION_KEY_PREFIX
from vibe.i18n import t


def _host():
    from core.computer_use import desktop_computer_use_shell_is_live, effective_computer_use_status
    from vibe.internal_client import health_identity_sync

    caps = {}
    if desktop_computer_use_shell_is_live() and effective_computer_use_status().status == 'ready' and health_identity_sync() is not None:
        caps['computer-use'] = 'ready'
    return {'id': 'host', 'kind': 'host', 'host': True, 'name': socket.gethostname(), 'reach': 'live', 'capabilities': caps}


def _signed(db, binding, now, subject):
    # Historical login role alone cannot identify today's owner.
    if not subject:
        return {}
    s = links.sessions
    stmt = select(s.c.subject, s.c.device_id, s.c.display_name).where(s.c.binding == binding,
        s.c.kind == 'iphone_app', s.c.identity_source == 'installation', s.c.login_role == 'owner',
        s.c.cookie_exp > now, s.c.expires_at > now, ~select(state_meta.c.key).where(
            state_meta.c.key == literal(REVOKED_BROWSER_SESSION_KEY_PREFIX) + s.c.session_id).exists())
    rows = db.execute(stmt.where(s.c.subject == subject).order_by(s.c.last_active_at.desc())).all()
    phones = {}
    for r in rows:
        if r.device_id in phones:
            continue
        item = {'id': r.device_id, 'kind': 'iphone', 'name': r.display_name or 'iPhone', 'linked': False,
                'reach': 'none', 'capabilities': {}}
        if db.scalar(select(legacy.c.operation_id).where(legacy.c.registry_binding == binding,
                legacy.c.registry_subject == r.subject, legacy.c.registry_device == r.device_id).limit(1)) is not None:
            item['update_required'] = True
        phones[r.device_id] = item
    return phones


# A connected browser has its account checked at least every 60 s, and each check that succeeds touches its link (browser_channel._apply_account_refresh).
_BROWSER_LIVE = 120


def _browsers(db, scope, now, auth, *, personal):
    """The browsers this caller may ask for a tab, as `_require_offer_account` decides it: his own, or the owner's for a
    caller on this computer. An organization's Avibe takes a request only from a signed-in person."""
    from storage.device_health_retirement import observed_owner

    if not configured_browser_account_channel():
        return []
    owner = observed_owner(db, scope) if personal and not auth.is_remote else None
    subject = auth.subject if auth.is_remote else owner.subject if owner else None
    if not subject:
        return []
    return [{'id': row['device_id'], 'kind': 'browser', 'name': row['display_name'] or t('remote_access.browser_extension_device_name', 'en'),
             'linked': True, 'reach': 'live' if now - row['last_seen'] < _BROWSER_LIVE else 'none', 'capabilities': {'tab': 'ready'}}
            for row in service._local_links(db, *scope, now, subject=subject, browsers=True)
            if row['link_state'] == 'usable' and device_guard.link_admits(
                db, binding=row['binding'], subject=row['subject'], link_epoch=row['epoch'], now=now)]


def onboarding_subject(caller, owner):
    # The shared pool consists of links, not other accounts' sign-in records.
    if not caller.is_remote:
        return owner.subject
    return caller.subject if caller.is_instance_owner and caller.subject == owner.subject else None


def refuse_unlinked(db, binding, subject, device):
    phone = _signed(db, binding, int(time.time()), subject).get(device)
    if phone:
        raise MobileError('app_update_required' if phone.get('update_required') else 'device_not_linked', 409)


def list_devices(ctx):
    auth = service._caller(ctx)
    with config_file_lock(), get_cached_sqlite_engine().begin() as db:
        db.exec_driver_sql('BEGIN')
        service._session(db, ctx.session_id, auth, edit=True)
        config = devices.V2Config.load()
        cloud = config.remote_access.vibe_cloud
        bound = bool(cloud.instance_id and cloud.runtime_credentials())
        if not bound:
            if auth.is_remote:
                raise MobileError('instance_access_forbidden', 403)
            phones, browsers = {}, []
            active = False
        else:
            instance, binding, pairing = devices._scope(config)
            if links.device_registry.binding_retired(db, binding) or (auth.is_remote and auth.instance_id != instance):
                raise MobileError('instance_access_forbidden', 403)
            now = int(time.time())
            active = bool(service._local_links(db, instance, binding, pairing, now,
                                                subject=auth.subject if auth.is_remote else None))
            phones = _signed(db, binding, now, auth.subject) if not active and auth.is_remote and auth.is_instance_owner else {}
            browsers = _browsers(db, (instance, binding, pairing), now, auth, personal=cloud.instance_kind == 'personal')
    if not bound and auth.is_remote:
        raise MobileError('instance_access_forbidden', 403)
    from vibe.device_storage_state import current_state
    storage = current_state()
    if storage.state != 'ready':
        return {'devices': [_host(), *browsers], 'device_storage': storage.localized('en')}
    if active:
        try:
            phones = _linked_phones(ctx, auth)
        except MobileError as exc:
            # The preflight link can disappear before the releasing snapshot.
            if exc.code == 'device_unavailable':
                return {'devices': [_host(), *browsers], 'device_storage': storage.localized('en')}
            if exc.code != 'instance_eligibility_unavailable':
                raise
            return {'devices': [_host(), *browsers], 'phones': {'state': 'unavailable', 'reason': exc.code}}
    return {'devices': [_host(), *(phones[key] for key in sorted(phones)), *browsers], 'device_storage': storage.localized('en')}


def _linked_phones(ctx, auth):
    with service._release(ctx=ctx, registry_only=True) as (db, _, owner, now, _):
        health = devices.V2Config.load().remote_access.vibe_cloud.instance_kind == 'personal'
        src = None
        if health:
            from storage import device_health_source as sources
            # A scheduling proof need not establish a Health source.
            try:
                src = sources.current(db, owner, now, service.acting_subject(auth, owner))
            except MobileError:
                pass
        phones = _signed(db, owner.binding, now, onboarding_subject(auth, owner))
        for row in service._rows(db, owner, now, subject=service.acting_subject(auth, owner)):
            if not service._usable(row, now):
                phones.pop(row['device_id'], None)  # Unknown is not an unlinked installation.
                continue
            service._used(row)  # Every emitted linked card contributes facts to this snapshot.
            manifest = json.loads(row['manifest']) if row['manifest'] else {}
            enabled = service._on(db, row)
            caps = {cap: ('off' if not enabled else 'needs_permission' if perm in ('denied', 'restricted') else 'ready')
                    for cap, perm in manifest.get('capabilities', {}).items() if cap in ('alarm', 'reminder')}
            source = bool(src and src.grant and (src.grant.account, src.grant.device, src.grant.epoch) ==
                          (row['subject'], row['device_id'], row['epoch']))
            if health and manifest.get('capabilities', {}).get('health') == 'available':
                caps['health'] = 'ready' if source else 'not_connected'
            live = service.present(row, 'alarm.create', time.time())
            reach = 'live' if live else 'push' if exact_native_target(db, owner.binding, row['subject'], row['device_id']) else 'none'
            phones[row['device_id']] = {'id': row['device_id'], 'kind': 'iphone', 'name': row['display_name'] or 'iPhone',
                                        'linked': True, 'reach': reach, 'capabilities': caps, 'health_source': source}
    return phones
