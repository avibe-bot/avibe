"""Only list metadata for independently witnessed, visible phone accounts."""
import json

from storage import device_health_access as access
from tests.fixtures.device_serving_origin import serving_paired_origin
from tests.test_device_health_cleanup import install  # noqa: F401
from tests.test_device_health_consent import phones  # noqa: F401
from tests.test_device_health_clear import grant_rows, issuer_calls, remember_owner
from tests.test_device_health_people import send_count, retained
from tests.test_instance_device_registry import client, listing, login, mock_device_access


def test_list_is_local_self_scoped_and_keeps_a_siblings_unreadable_phone_out(phones, install, monkeypatch):
    # Neither a legacy owner fixture nor an HTTP POST tests the list's
    # ability to attach a member grant or expose a clear without read access.
    store, add = phones
    owner, member = add('owner', 'one').enroll(), add('member', 'two').enroll()
    send_count(owner, owner.setup(['steps'])[2], 123456789)
    send_count(member, member.setup(['steps'])[2], 987654321)
    remember_owner(install)
    mock_device_access(monkeypatch, {'owner': ('owner', 'owner'), 'member': ('viewer', 'email')})
    me = client(login(install, 'owner', 'owner'))
    them = client(login(install, 'member', 'viewer'))
    before = {sub: retained(store, sub) for sub in ('owner', 'member')}
    with serving_paired_origin(monkeypatch, install):
        asked, grants = issuer_calls(monkeypatch), grant_rows()

        def read(browser):
            page = listing(browser)
            assert not page['unlinked_health']
            assert page['health_history'] is True
            assert page['device_clear_action'] == {'method': 'POST', 'path': '/api/devices/health/clear'}
            assert '123456789' not in json.dumps(page) and '987654321' not in json.dumps(page)
            return {r['id']: f for group in ('mine', 'others', 'unattributed') for r in page[group]
                    for f in r['functions'] if f['kind'] == 'health'}

        both = read(me)
        assert set(both) == {owner.device, member.device}
        assert both[owner.device]['can_change'] and not both[member.device]['can_change']
        assert both[member.device]['data'] == ['steps'] and both[member.device]['syncedAt']
        assert read(them) == {member.device: {**both[member.device], 'can_change': True}}
        assert {sub: retained(store, sub) for sub in before} == before
        batch = access.reserve(1)
        assert access.apply(batch, {'authorization_revision': 1, 'members': [
            {'sub': 'member', 'access': 'viewer'}]}) == {'member': 'closed'}
        assert not read(them) and read(me) == {owner.device: both[owner.device]}
        batch = access.reserve(2)
        assert access.apply(batch, {'authorization_revision': 2, 'members': [
            {'sub': 'member', 'access': 'member'}]}) == {'member': 'open'}
        assert read(me) == both
        from storage import device_health_retirement as retire, device_health_source as sources
        with retire.writer() as reg:
            key, value = reg.exec_driver_sql('SELECT key,value_json FROM state_meta WHERE key GLOB ?',
                                              (sources.SLOT_PREFIX + '*',)).one()
            reg.exec_driver_sql("UPDATE state_meta SET value_json='{' WHERE key=?", (key,))
        assert read(me) == {member.device: both[member.device]}
        assert set(read(them)) == {member.device}
        with retire.writer() as reg:
            reg.exec_driver_sql('UPDATE state_meta SET value_json=? WHERE key=?', (value, key))
            reg.exec_driver_sql("UPDATE state_meta SET value_json='{' WHERE key GLOB ?", (sources.MEMBER_PREFIX + '*',))
        assert read(me) == {owner.device: both[owner.device]}
        assert not asked and grants == grant_rows()


def test_pre_partition_phone_is_never_an_unlinked_owner_phone(phones, install, monkeypatch):
    # Shared TEXT scope and an owner_subject label from the older enrollment
    # must not override a checked receipt. Listing cannot run the partition.
    from storage import device_health_source as sources, device_health_retirement as retire
    store, add = phones
    phone = add('member', 'one').enroll()
    grant = phone.setup(['steps'])[2]
    send_count(phone, grant, 222)
    with retire.writer() as reg, store.transaction() as db:
        raw, = db.execute('SELECT identity FROM channel_health_proposals WHERE id=?', (grant,)).fetchone()
        g = sources.published_grant(dict(grant=json.loads(raw), replay=None))
        db.execute('UPDATE devices SET instance_id=?,owner_subject=? WHERE id=?', (g.instance, g.owner, g.mobile))
        old = sources._slot_key(sources.grant_owner(g))
        reg.exec_driver_sql('UPDATE state_meta SET key=? WHERE key=?', (old, sources.grant_key(g)))
    remember_owner(install)
    mock_device_access(monkeypatch, {'owner': ('owner', 'owner'), 'member': ('viewer', 'email')})
    me = client(login(install, 'owner', 'owner'))
    them = client(login(install, 'member', 'viewer'))
    with serving_paired_origin(monkeypatch, install):
        for browser, own in [(me, False), (them, True)]:
            page = listing(browser)
            assert not page['unlinked_health'] and page['health_history'] is own
            feature, = [f for r in page['mine'] + page['others'] if r['id'] == phone.device
                        for f in r['functions'] if f['kind'] == 'health']
            assert feature['can_change'] is own
    with store.transaction(read_only=True) as db:
        assert db.execute('SELECT instance_id FROM devices WHERE id=?', (g.mobile,)).fetchone()[0] == g.instance


def test_former_days_are_not_current_history_but_the_member_can_still_clear_them(phones, install, monkeypatch):
    # The owner always gets the clear action, so an owner repair cannot catch
    # incorrectly filtering a member's custody by the new instance as well.
    from core.handlers import devices
    from storage.remote_access_authorization_service import reconcile_instance_binding
    from tests.test_device_health_clear import clear
    from tests.test_device_health_service import values
    store, add = phones
    member = add('member', 'before').enroll()
    send_count(member, member.setup(['steps'])[2], 222)
    before = values(store)
    assert before
    cloud = install.remote_access.vibe_cloud
    previous = cloud.instance_id
    cloud.instance_id = 'inst_repaired'
    install.save()
    assert reconcile_instance_binding(instance_id=cloud.instance_id, instance_kind='personal',
                                      previous_instance_id=previous)['ready']
    devices._live_observation()
    mock_device_access(monkeypatch, {'member': ('viewer', 'email')})
    browser = client(login(install, 'member', 'viewer'))
    with serving_paired_origin(monkeypatch, install):
        page = listing(browser)
        assert page['health_history'] is False and values(store) == before
        assert page['device_clear_action'] == {'method': 'POST', 'path': '/api/devices/health/clear'}
        assert clear(browser).status_code == 200 and not values(store)
        assert not listing(browser)['device_clear_action']


def test_self_clear_is_not_another_persons_history_or_a_read_permission(phones, install, monkeypatch):
    # An empty, pending or closed phone can have a grant to clear before a
    # single day arrives. A member with neither consent nor days has nothing.
    from core.handlers import devices
    from tests.test_device_health_service import _asks
    _, add = phones
    owner, member = add('owner', 'one').enroll(), add('member', 'two').enroll()
    send_count(owner, owner.setup(['steps'])[2], 111)
    remember_owner(install)
    mock_device_access(monkeypatch, {'member': ('member', 'email')})
    browser = client(login(install, 'member', 'member'))
    with serving_paired_origin(monkeypatch, install):
        def check(history, action):
            page = listing(browser)
            assert page['health_history'] is history
            assert bool(page['device_clear_action']) is action
            assert not page['others'] and not page['unlinked_health']
            return [f for row in page['mine'] for f in row['functions'] if f['kind'] == 'health']
        assert not check(False, False)
        grant = member.setup(['steps'])[2]
        pending, = check(False, True)
        assert pending['can_change'] and pending['diagnostic']['code'] == 'health_approved_waiting_for_phone'
        batch = access.reserve(1)
        assert access.apply(batch, {'authorization_revision': 1, 'members': [
            {'sub': 'member', 'access': 'viewer'}]}) == {'member': 'closed'}
        assert not check(False, True)
        access.apply(access.reserve(2), {'authorization_revision': 2, 'members': [{'sub': 'member', 'access': 'member'}]})
        send_count(member, grant, 222)
        assert check(True, True)[0]['data'] == ['steps']
        assert devices.disconnect_health(_asks(member))['disconnected']
        assert not check(True, True)
        assert devices.erase_health(_asks(member))['purged']
        assert not check(False, False)
