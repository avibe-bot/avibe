"""Compatibility: released schedule writes, signed first link, private publication and dedup."""
from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import secrets
import sqlite3
import subprocess
import sys
from types import SimpleNamespace

import pytest

from config import paths
from core.mobile_health_contract import MobileError
from storage import device_channel_registry as links, device_legacy_attach as attach, device_request_store as queue
from storage.db import get_cached_sqlite_engine
from storage.importer import ensure_sqlite_state
from storage.mobile_store import MobileStore
from tests.test_device_channel_registry import OWNER, issue, redeem, write
from tests.test_device_health_release_compat import RELEASES, ROOT, source


def sealed_fixture(home):
    # Fake only S1a's interface until the paired-source fixture is on master.
    main = paths.get_sqlite_state_path()
    store = MobileStore()
    with closing(sqlite3.connect(main)) as db:
        for name in ('system_schedule_operations','system_schedule_attempts'):
            db.execute(f'ALTER TABLE {name} RENAME TO device_sealed_{name}')
        db.commit()
        with closing(sqlite3.connect(home/'main.sqlite3')) as backup:
            db.backup(backup)
    with closing(sqlite3.connect(store.path)) as db, closing(sqlite3.connect(home/'private.sqlite3')) as frozen:
        db.backup(frozen)
        for (name,) in frozen.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall():
            frozen.execute(f'ALTER TABLE {name} RENAME TO device_private_{name}')
    return SimpleNamespace(cut='fixture-cut',baseline=home,main=main,private=store.path,existing_store=lambda: store,mobile_store=lambda **kw: store)


def released_home(tmp_path, release, monkeypatch, probe):
    tree = tmp_path/'tree'
    tree.mkdir()
    source(release, tree)
    home = tmp_path/'phone'
    home.mkdir(mode=0o700)
    env = dict(PATH=os.environ['PATH'], HOME=str(home), USERPROFILE=str(home), AVIBE_HOME=str(home/'instance'),
               **{f'XDG_{k}_HOME':str(home/k.lower()) for k in ('CACHE','CONFIG','STATE','DATA')})
    subprocess.run([sys.executable, '-IB', str(ROOT/'tests/fixtures'/probe), str(tree),str(home)],
                   env=env, cwd=home, check=True,timeout=90)
    monkeypatch.setenv('AVIBE_HOME',env['AVIBE_HOME'])
    ensure_sqlite_state()
    return home


@pytest.mark.parametrize('release', (*RELEASES,'gh-v3.2.10rc4'))
def test_released_items_first_committed_link(tmp_path, monkeypatch, release):
    from core import device_channel_release
    monkeypatch.setattr(device_channel_release,'SHIPS_V1',True)
    home = released_home(tmp_path, release, monkeypatch, 'released_schedule_items.py')
    ids = json.loads((home/'ids.json').read_text())
    sealed = sealed_fixture(home)
    engine = get_cached_sqlite_engine()
    now = int(datetime.now(timezone.utc).timestamp())
    # Restart repeats staging but does not overwrite or attach an item on issuance/failed redeem.
    for _ in range(2):
        attach.prepare(sealed, engine, now)
    from storage import device_legacy_notice as notices
    from storage.models import messages
    assert notices.stage(sealed)
    notices.reconcile(sealed,engine)
    with engine.connect() as reg:
        texts = [r[0] for r in reg.execute(messages.select().with_only_columns(messages.c.content_text))]
        assert len(texts)==3  # only the open create, the unissued removal and the claimed removal
        assert all('Shared' not in msg for msg in texts)
        assert any('last confirmed set' in msg for msg in texts)
        assert any('before the phone confirmed this removal' in msg for msg in texts)
    raw, code = issue(engine,now=now)
    with pytest.raises(MobileError):
        redeem(engine,code,secrets.token_urlsafe(32),now=now)
    with pytest.raises(InterruptedError), write(engine) as reg:
        links.redeem(reg,OWNER,code,raw,None,now)
        raise InterruptedError
    committed = redeem(engine,code,raw,now=now)
    rotated, code = issue(engine,now=now,rotate=True)
    assert redeem(engine,code,rotated,old=raw,now=now) == committed
    with write(engine) as reg:
        row, = links.read_links(reg,links.links.c.epoch==committed['link_epoch'],now)
        dev = row['device_id']
        target = queue.Target(row['epoch'],dev,'Shared name',OWNER.instance,OWNER.subject,0,OWNER.binding)
        store = sealed.mobile_store()
        with pytest.raises(InterruptedError), store.transaction() as private:
            attach.publish(reg,private,OWNER,row,now)
            raise InterruptedError
        with store.transaction() as private:
            assert not list(private.execute('SELECT id FROM channel_items'))
            for _ in range(2):
                attach.publish(reg,private,OWNER,row,now)
            assert {r['id']:r['state'] for r in queue.items(private,target,'alarm',now)} == {'a':'set','b':'set'}
            assert {tuple(r) for r in private.execute('SELECT id,legacy_identifier,last_removal FROM channel_items')} == {
                ('a','os-a',1),('b','os-b',0)}
            args = json.loads(private.execute("SELECT args FROM channel_items WHERE id='b'").fetchone()[0])
            for item, generation in [('a',2),('b',1)]:
                result,new = queue.create(private,target,'alarm.create',args,'source',now)
                assert not new and result['id'] == item
                original = queue.find_item(private,item,**queue._scope(target))
                assert json.loads(original['origin_request'])['id'] == ids[item]
                from core.handlers import device_schedule
                _, shown = device_schedule._stored_schedule(private,reg,OWNER,now,item,show=True)
                assert queue.public(shown)['id'] == item and shown['state']=='done'
                canceled,new = queue.cancel_item(private,target,'alarm',result['id'],'source',now)
                assert new and canceled['item_id']==item and canceled['generation']==generation
                claim, = queue.claim(private,target,now,allow_create=False,exclude=[],allowed=lambda _:True)['requests']
                payload = {k:claim[k] for k in ('id','item_id','generation','operation','lease_token')}
                payload['receipt'] = dict(contract=1, requestId=canceled['id'],operationId=item,kind='alarm',
                    state='failed' if item=='a' else 'cancelled', systemIdentifier=None,fireAt=None,timeZone=None,
                    authorization='authorized',error={'code':'item_not_found','message':'missing'} if item=='a' else None)
                attempt,receipt,state,reason = device_schedule._result_evidence(private,row,payload)
                queue.settle(private,attempt,receipt=receipt,state=state,reason=reason,now=now)
            uncertain,new = queue.create(private,target,'alarm.create',args,'source',now)
            assert not new and uncertain['item_state']=='unknown' and uncertain['id']=='a'
            assert not queue.items(private,target,'alarm',now)
            req,new = queue.create(private,target,'alarm.create',{**args,'title':'Unrelated'},'source',now)
            assert new and req['state'] in queue.PENDING
