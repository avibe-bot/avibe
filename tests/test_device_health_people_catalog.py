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
        from storage import device_health_retirement as retire, device_health_source as sources
        with retire.writer() as reg:
            reg.exec_driver_sql("UPDATE state_meta SET value_json='{' WHERE key GLOB ?", (sources.MEMBER_PREFIX + '*',))
        assert read(me) == {owner.device: both[owner.device]}
        assert not asked and grants == grant_rows()
