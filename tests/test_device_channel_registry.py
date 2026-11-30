"""Signed SID admission plus native possession, including rotation while work is in flight."""
import base64
from contextlib import contextmanager
import hashlib
import secrets

import pytest
from sqlalchemy import select

from core.mobile_health_contract import MobileError
from storage import device_channel_registry as r
from storage.db import get_cached_sqlite_engine
from storage.importer import ensure_sqlite_state
from storage.models import device_channel_links as links, remote_device_sessions as sessions


OWNER = r.Owner('binding', 'instance', 'subject', 'test-pairing')


@contextmanager
def write(engine):
    with engine.begin() as db:
        db.exec_driver_sql('BEGIN IMMEDIATE')
        yield db


@pytest.fixture
def engine(monkeypatch):
    from core import device_channel_release
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    ensure_sqlite_state()
    engine = get_cached_sqlite_engine()
    with write(engine) as db:
        for sid, device, subject in [('signed', 'first', 'subject'), ('other', 'second', 'subject'), ('member','first','guest')]:
            db.execute(sessions.insert().values(session_id=sid,binding='binding',subject=subject,email='same',login_role='owner',
                        device_id=device,identity_source='installation',kind='iphone_app', signed_in_at=1,last_active_at=2,
                        cookie_exp=10000,expires_at=20000))
    return engine


def issue(engine, *, sid='signed', subject=OWNER.subject, now=100, rotate=False):
    credential = secrets.token_urlsafe(32)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(credential.encode()).digest()).decode().rstrip('=')
    with write(engine) as db:
        return credential, r.issue(db, OWNER, subject, sid, now, challenge=challenge, rotate=rotate)['code']


def redeem(engine, code, credential, *, old=None, now=101):
    with write(engine) as db:
        return r.redeem(db, OWNER, code, credential, old, now)


def test_admission_is_one_use_and_rotating_a_bearer_preserves_management_epoch(engine):
    candidate, code = issue(engine)
    with pytest.raises(MobileError, match='device_unauthorized'):
        redeem(engine, code, secrets.token_urlsafe(32))
    link = redeem(engine, code, candidate)
    with pytest.raises(MobileError, match='device_unauthorized'):
        redeem(engine, code, candidate)
    with pytest.raises(MobileError, match='link_exists'):
        issue(engine)
    rotated, code = issue(engine, rotate=True)
    with pytest.raises(MobileError, match='link_exists'):
        redeem(engine, code, rotated)
    assert redeem(engine, code, rotated, old=candidate) == link
    with write(engine) as db:
        with pytest.raises(MobileError, match='link_revoked') as err:
            r.known_device(db, candidate, 103)
        assert err.value.status == 403
        with pytest.raises(MobileError, match='unknown_credential') as err:
            r.known_device(db, secrets.token_urlsafe(32), 103)
        assert err.value.status == 401
        assert r.known_device(db, rotated, 103)['epoch'] == link['link_epoch']
        scope = dict(instance_id='instance', binding='binding', owner_subject='subject', pairing_epoch=OWNER.pairing_epoch)
        assert r.active_link_locked(db, **scope, now=103)
        assert not r.active_link_locked(db, **(scope | {'owner_subject': 'guest'}), now=103)
        assert not r.active_link_locked(db, **scope, now=101+r.IDLE)
        # No intervening owner GET or registry retirement after the pairing secret changed.
        assert not r.active_link_locked(db, **(scope | {'pairing_epoch': 'new-pairing'}),
                                        device_id='first', epoch=link['link_epoch'], now=103)


def test_revocation_invalidates_pending_codes_and_reenrollment_never_resumes_epoch(engine):
    a, ca = issue(engine)
    b, cb = issue(engine, sid='other')
    original = redeem(engine, ca, a)
    redeem(engine, cb, b)
    pending, code = issue(engine, rotate=True)
    with write(engine) as db:
        r.revoke(db, r.scoped(links, OWNER,'first'),105)
    with pytest.raises(MobileError):
        redeem(engine, code, pending, old=a, now=106)
    new, code = issue(engine, now=107)
    assert redeem(engine, code, new, now=108)['link_epoch'] != original['link_epoch']
    with write(engine) as db:
        assert r.known_device(db,b,109)['device_id'] == 'second'
        assert not db.scalar(select(links.c.epoch).where(links.c.epoch == original['link_epoch']))
    # The signed subject cannot use the other account's SID, even on the same installation.
    with pytest.raises(MobileError, match='instance_not_eligible'):
        issue(engine, sid='member')


@pytest.mark.parametrize('change', ['expired_cookie', 'expired_row', 'sign_out', 'tombstone', 'binding', 'subject', 'kind', 'installation', 'device'])
def test_member_admission_rechecks_the_exact_live_installation(engine, change):
    from storage import device_registry

    token, code = issue(engine, sid='member', subject='guest')
    with write(engine) as db:
        changes = {'expired_cookie': {'cookie_exp': 101}, 'expired_row': {'expires_at': 101},
                   'binding': {'binding': 'another'}, 'subject': {'subject': 'another'},
                   'kind': {'kind': 'desktop_app'}, 'installation': {'identity_source': 'session'},
                   'device': {'device_id': 'changed'}}
        if change == 'sign_out':
            device_registry.revoke_sid(db, 'member', 10000, 101)
        elif change == 'tombstone':
            device_registry._tombstone(db, 'member', 10000, 101)
        else:
            db.execute(sessions.update().where(sessions.c.session_id == 'member').values(**changes[change]))
    if change != 'device':  # A newly described device could make a *new* admission, never use the old one.
        with pytest.raises(MobileError, match='instance_not_eligible'):
            issue(engine, sid='member', subject='guest', now=102)
    with pytest.raises(MobileError, match='device_unauthorized' if change == 'device' else 'instance_not_eligible'):
        redeem(engine, code, token, now=103)


@pytest.mark.parametrize('redeem_first', [True, False])
def test_detach_closes_every_possible_bearer_without_revoking_later_enrollment(engine, redeem_first):
    old, admission = issue(engine)
    redeem(engine, admission, old)
    candidate, admission = issue(engine, rotate=True)
    if redeem_first:
        redeem(engine, admission, candidate, old=old)  # ACK is lost
    with write(engine) as db:
        if redeem_first:
            with pytest.raises(MobileError, match='link_revoked'):
                r.close_admission(db, old, 110)
        else:
            r.close_admission(db, old, 110)
        r.close_admission(db, candidate, 110, code=admission)
    with pytest.raises(MobileError):
        redeem(engine, admission, candidate, old=old, now=111)
    fresh, code = issue(engine, now=112)
    link = redeem(engine, code, fresh, now=113)
    with write(engine) as db:
        for token in (candidate, old):
            with pytest.raises(MobileError):
                r.known_device(db, token, 114)
        r.close_admission(db, candidate, 114, code=admission)  # delayed DELETE retry
        assert r.known_device(db, fresh, 114)['epoch'] == link['link_epoch']


def test_pair_delete_does_not_allocate_or_reveal_and_survives_code_collection(engine):
    from sqlalchemy import func
    from storage.models import device_channel_codes as codes, device_channel_digests as digests
    candidate, admission = issue(engine)
    with write(engine) as db:
        count = db.scalar(select(func.count()).select_from(digests))
        assert r.close_admission(db, secrets.token_urlsafe(32), 101, code=admission) == []
        assert r.close_admission(db, candidate, 101, code=secrets.token_urlsafe(32)) == []
        assert db.scalar(select(func.count()).select_from(digests)) == count
    link = redeem(engine, admission, candidate)
    with write(engine) as db:
        db.execute(codes.delete())
        assert r.close_admission(db, candidate, 222, code=secrets.token_urlsafe(32)) == []
        assert r.known_device(db, candidate, 222)['epoch'] == link['link_epoch']
        r.close_admission(db, candidate, 223, code=admission)
        with pytest.raises(MobileError, match='link_revoked'):
            r.known_device(db, candidate, 223)


def test_pending_pair_delete_alone_fences_redeem_without_closing_other_admissions(engine):
    candidate, code = issue(engine)
    other, other_code = issue(engine, sid='other')
    with write(engine) as db:
        r.close_admission(db, other, 103, code=code)
        r.close_admission(db, candidate, 104, code=code)
    with pytest.raises(MobileError):
        redeem(engine, code, candidate, now=105)
    assert redeem(engine, other_code, other, now=106)['device_id'] == 'second'


@pytest.mark.parametrize('bulk', [False, True])
def test_settings_signout_fences_a_link_without_cookie_or_push(engine, bulk):
    from storage import device_registry

    a, a_code = issue(engine)
    b, b_code = issue(engine, sid='other')
    redeem(engine, a_code, a)
    redeem(engine, b_code, b)
    with write(engine) as db:
        db.execute(sessions.delete().where(sessions.c.session_id == 'other'))
    visible = device_registry.list_devices('binding', 'subject', owner=True, caller='signed', now=110)
    offline = next(row for row in visible if row['id'] == 'second')
    assert offline['signed_in_at'] is None and not offline['capabilities']['push_enabled']
    assert offline['account']['subject'] == 'subject'
    other = device_registry.list_devices('binding', 'guest', owner=False, caller='member', now=110)
    assert 'second' not in {row['id'] for row in other}
    retired = set()
    device_registry.sign_out('binding', 'subject', owner=True, caller='signed',
                             device_id=None if bulk else 'second', now=111, lifetime=1000,
                             retired_channel_devices=retired)
    assert retired == {'second'}
    with write(engine) as db:
        assert r.known_device(db, a, 112)['device_id'] == 'first'
        with pytest.raises(MobileError, match='link_revoked'):
            r.known_device(db, b, 112)


def test_withdrawal_does_not_restart_the_issuance_window(engine):
    for offset in range(5):
        token, code = issue(engine, now=100+offset)
        redeem(engine, code, token, now=100+offset)
        with write(engine) as db:
            r.close_admission(db, token, 100+offset, code=code)
    with pytest.raises(MobileError, match='link_rate_limited'):
        issue(engine, now=159)
    assert issue(engine, now=160)[1]


@pytest.mark.parametrize('ships', [False, True])
@pytest.mark.parametrize('operation', ['list', 'settings', 'cookie', 'binding'])
def test_existing_registry_paths_use_only_legacy_sql(engine, monkeypatch, ships, operation):
    """Positive SQL grammar: fail closed on new syntax in these pre-existing transactions."""
    import re
    from sqlalchemy import event
    from core import device_channel_release
    from storage import device_registry

    token, code = issue(engine, sid='other')
    redeem(engine, code, token)
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', ships)
    statements = []

    def capture(_db, _cursor, sql, *_):
        if 'device_channel_' in sql.lower():
            statements.append(' '.join(sql.lower().split()))

    event.listen(engine, 'before_cursor_execute', capture)
    try:
        if operation == 'list':
            device_registry.list_devices('binding', 'subject', owner=True, caller='signed', now=111)
        elif operation == 'settings':
            device_registry.sign_out('binding', 'subject', owner=True, caller='signed', device_id='second', now=111, lifetime=1000)
        elif operation == 'cookie':
            with write(engine) as db:
                device_registry.revoke_sid(db, 'other', 10000, 111)
        else:
            device_registry.retire_binding('binding', now=111)
    finally:
        event.remove(engine, 'before_cursor_execute', capture)
    if not ships:
        assert statements == []
        return
    assert statements
    # These SQLAlchemy statements need only ordinary SELECT/UPDATE and conjunctions.
    # A new clause/function/operator (not just RETURNING) requires compatibility review.
    column = r'device_channel_(?:links|codes)\.[a-z_]+'
    predicate = rf'{column} (?:= \?|!= \?|> \?|is (?:not )?null)'
    where = rf' where {predicate}(?: and {predicate})*'
    allowed = [rf'select {column}(?:, {column})* from device_channel_links' + where,
               r'update device_channel_links set credential_hash=\?, revoked_at=\?, grant_revision=\(device_channel_links\.grant_revision \+ \?\), grant_id=\?, poll_id=\?, poll_until=\?' + where,
               r'update device_channel_codes set digest=\?' + where]
    assert all(any(re.fullmatch(pattern, sql) for pattern in allowed) for sql in statements), statements


def test_ordinary_signout_without_a_channel_link(engine):
    from storage import device_registry

    ids, *_ = device_registry.sign_out('binding', 'subject', owner=True, caller='signed',
                                       device_id='second', now=111, lifetime=1000)
    assert 'other' in ids
    with engine.connect() as db:
        assert db.scalar(select(sessions.c.session_id).where(sessions.c.session_id == 'other')) is None
        assert db.scalar(select(sessions.c.session_id).where(sessions.c.session_id == 'signed')) == 'signed'


def test_code_depends_on_live_issuer_and_expires_at_exact_boundary(engine):
    candidate, code = issue(engine)
    with pytest.raises(MobileError):
        redeem(engine, code, candidate, now=220)
    with write(engine) as db:
        db.execute(sessions.delete().where(sessions.c.session_id=='signed'))
    with pytest.raises(MobileError):
        redeem(engine, code, candidate)
