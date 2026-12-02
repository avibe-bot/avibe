"""Focused catalogue controls: lookup ordering off, optional Health projection on."""
import sqlite3
import time
from contextlib import contextmanager

import pytest

from core import device_channel_release
from core.handlers import mobile_health
from storage import device_activity, device_activity_feed as feed, device_cutover as cut
from storage.db import get_cached_sqlite_engine
from storage.mobile_store import MobileStore
from tests.fixtures.sealed_health_guards import guard_released_calls
from tests.test_device_cutover import main_seal, service, verified  # noqa: F401
from tests.test_device_health_cleanup import pair_health_install, phone, code_for
from tests.test_instance_device_registry import install, client, ORIGIN  # noqa: F401
from tests.ui_server_test_helpers import csrf_headers
from vibe import ui_server


def test_off_unmatched_activity_never_constructs_private_store(install,monkeypatch):
    assert not device_channel_release.SHIPS_V1
    pair_health_install(install,monkeypatch)
    cookie,_,_ = phone(install,'signed')
    assert MobileStore().path.is_file()
    monkeypatch.setattr(feed,'MobileStore',lambda *a,**kw:pytest.fail('private constructor for unmatched feed'))
    response = client(cookie).get('/api/devices/activity?device_id=no-such-device',base_url=ORIGIN)
    assert response.status_code == 200 and response.get_json()['items'] == []


@pytest.mark.parametrize('valid',[False,True])
def test_off_put_observes_scope_then_identity_even_on_invalid_input(install,monkeypatch,valid):
    assert not device_channel_release.SHIPS_V1
    pair_health_install(install,monkeypatch)
    cookie,_,did = phone(install,'signed')
    browser = client(cookie)
    seen = []
    def observe(name, fn):
        def wrapped(*a,**kw):
            seen.append(name)
            return fn(*a,**kw)
        return wrapped
    for name in ('_device_owner_scope','_device_health_identity'):
        monkeypatch.setattr(ui_server,name,observe(name,getattr(ui_server,name)))
    response = browser.put(f'/api/devices/{did}/schedule',base_url=ORIGIN,headers=csrf_headers(browser,ORIGIN),
                           json={'on': False} if valid else {'on':1})
    assert response.status_code == (200 if valid else 400)
    assert seen == ['_device_owner_scope','_device_health_identity']


@pytest.mark.parametrize('failure',['offline','email-only','private'])
def test_optional_health_never_hides_an_admitted_activity_event(install, request, monkeypatch, failure):
    from storage import device_health_registry as registry
    pair_health_install(install,monkeypatch)
    _,viewer,did = phone(install,'signed')
    store = MobileStore()
    identity,payload = code_for(store,viewer)
    assert registry.pair(store,payload,identity)['device_id']
    with get_cached_sqlite_engine().begin() as reg:
        device_activity.record(reg,kind='remoteAccessOn',binding=viewer[0],subject=viewer[1],device=did,now=int(time.time()))
    with request.getfixturevalue('service'):
        main_seal(); verified()
        monkeypatch.setattr(device_channel_release,'SHIPS_V1',True)
        guard_released_calls(monkeypatch)
        if failure == 'offline':
            def missing(*_):
                raise mobile_health.LiveOwnerUnavailable()
            monkeypatch.setattr(mobile_health,'live_owner',missing)
        elif failure == 'email-only':
            monkeypatch.setattr(mobile_health,'live_owner',lambda *_:{'id':identity['id'],'owner':identity['owner'],'owner_subject':None})
        else:
            def missing(*_):
                raise sqlite3.OperationalError('private snapshot unavailable')
            monkeypatch.setattr(cut.SealedSource,'existing_store',missing)
        local, origin = ui_server.app.test_client(),'http://127.0.0.1:5123'
        response = local.get('/api/devices/activity',base_url=origin)
        assert response.status_code == 200
        events = response.get_json()['items']
        assert any(r['kind']=='remoteAccessOn' and r['device_id']==did for r in events)
        assert not any(r['kind']=='healthRead' for r in events)
        assert local.get(f'/api/devices/{did}/health/reads',base_url=origin).status_code in (403,503)
        @contextmanager
        def denied(*_,**__):
            from storage.device_functions import DeviceError
            raise DeviceError('device_access_forbidden',403)
            yield
        monkeypatch.setattr(ui_server,'_device_health_access',denied)
        assert local.get('/api/devices/activity',base_url=origin).status_code == 403
