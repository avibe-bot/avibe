"""Compatibility: released schedule writes, signed first link, private publication and dedup."""
import atexit
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tempfile

import pytest

from core.mobile_health_contract import MobileError
from storage import device_channel_registry as links, device_legacy_attach as attach, device_request_store as queue
from storage.db import dispose_cached_sqlite_engines, get_cached_sqlite_engine
from storage.migrations import alembic_dir, run_migrations
from tests.fixtures.registry_positions import PARENT
from tests.fixtures.device_legacy_upgrade import seal_home  # noqa: F401
from tests.test_device_channel_registry import OWNER, issue, redeem, write
from tests.test_device_health_release_compat import (
    RELEASES,
    ROOT,
    _shard_seed_lock,
    _shared_seed_cache_root,
    source,
)

_RELEASED_HOME_CACHE_ROOT: tempfile.TemporaryDirectory[str] | None = None
_RELEASED_HOME_CACHE: dict[tuple, Path] = {}
_REPO_ALEMBIC_DIR = (ROOT / 'storage' / 'alembic').resolve()


def _released_home_cache_dir() -> Path:
    global _RELEASED_HOME_CACHE_ROOT
    if _RELEASED_HOME_CACHE_ROOT is None or not Path(_RELEASED_HOME_CACHE_ROOT.name).is_dir():
        _RELEASED_HOME_CACHE_ROOT = tempfile.TemporaryDirectory(prefix='avibe-released-home-cache-')
        atexit.register(_RELEASED_HOME_CACHE_ROOT.cleanup)
    return Path(_RELEASED_HOME_CACHE_ROOT.name)


def _checkpoint_released_seed(home: Path) -> None:
    dispose_cached_sqlite_engines()
    for rel in ('instance/state/vibe.sqlite', 'instance/state/mobile/mobile.sqlite3'):
        db_path = home / rel
        if not db_path.is_file():
            continue
        if any(db_path.with_name(db_path.name + sfx).exists() for sfx in ('-wal', '-shm', '-journal')):
            with closing(sqlite3.connect(db_path)) as conn:
                conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')


def _build_released_home_seed(root: Path, release: str, probe: str, args: tuple[str, ...], prepare_candidate: bool) -> Path:
    root = root.resolve()
    tree = root / 'tree'
    tree.mkdir()
    source(release, tree)
    home = (root / 'phone').resolve()
    home.mkdir(mode=0o700)
    env = dict(
        PATH=os.environ['PATH'],
        TMPDIR=os.environ.get('TMPDIR', str(home)),
        HOME=str(home),
        USERPROFILE=str(home),
        AVIBE_HOME=str(home / 'instance'),
        **{f'XDG_{k}_HOME': str(home / k.lower()) for k in ('CACHE', 'CONFIG', 'STATE', 'DATA')},
    )
    subprocess.run(
        [sys.executable, '-IB', str(ROOT / 'tests/fixtures' / probe), str(tree), str(home), *args],
        env=env,
        cwd=home,
        check=True,
        timeout=90,
    )
    if prepare_candidate:
        # These storage-unit callers stage the two seals explicitly. Bring the
        # real tagged registry only to the cut's parent; do not open it as the app.
        run_migrations(home / 'instance' / 'state' / 'vibe.sqlite', revision=PARENT)
    _checkpoint_released_seed(home)
    shutil.rmtree(tree, ignore_errors=True)
    return home


def released_home(tmp_path, release, monkeypatch, probe='released_schedule_items.py', *args, prepare_candidate=True):
    """Copy a fresh, isolated pre-move released home into ``tmp_path / 'phone'``.

    Caches only immutable released, pre-move seeds (never a paired database).
    Each caller gets its own distinct files and inodes inside ``tmp_path``.
    """
    resolved_alembic = alembic_dir().resolve() if prepare_candidate else None
    is_default_alembic = resolved_alembic is None or resolved_alembic == _REPO_ALEMBIC_DIR
    cache_key = (release, probe, tuple(args), bool(prepare_candidate), str(resolved_alembic or ''))
    cached = _RELEASED_HOME_CACHE.get(cache_key)
    if cached is None or not cached.is_dir():
        shared_root = _shared_seed_cache_root('released-home') if is_default_alembic else None
        if shared_root is not None:
            digest = hashlib.sha256(
                json.dumps([release, probe, list(args), bool(prepare_candidate)]).encode()
            ).hexdigest()[:24]
            entry = shared_root / digest
            ready = shared_root / f'{digest}.ready'
            if not (ready.is_file() and entry.is_dir()):
                with _shard_seed_lock(shared_root / f'{digest}.lock'):
                    if not (ready.is_file() and entry.is_dir()):
                        staging = Path(tempfile.mkdtemp(prefix=f'.tmp-{digest}-', dir=shared_root))
                        try:
                            built_home = _build_released_home_seed(staging, release, probe, tuple(args), prepare_candidate)
                            shutil.rmtree(entry, ignore_errors=True)
                            built_home.rename(entry)
                            ready.write_text('ok\n', encoding='utf-8')
                        finally:
                            shutil.rmtree(staging, ignore_errors=True)
            _RELEASED_HOME_CACHE[cache_key] = entry
            cached = entry
        else:
            staging = Path(tempfile.mkdtemp(dir=_released_home_cache_dir()))
            try:
                built_home = _build_released_home_seed(staging, release, probe, tuple(args), prepare_candidate)
            except BaseException:
                shutil.rmtree(staging, ignore_errors=True)
                raise
            _RELEASED_HOME_CACHE[cache_key] = built_home
            cached = built_home

    home = tmp_path / 'phone'
    shutil.copytree(cached, home)
    home.chmod(0o700)
    monkeypatch.setenv('AVIBE_HOME', str(home / 'instance'))
    return home


@pytest.mark.parametrize('changed', [False, True], ids=['unchanged', 'replaced-after-verification'])
def test_schedule_staging_borrows_the_verified_baseline(tmp_path, monkeypatch, seal_home, changed):
    from contextlib import closing
    import shutil
    import sqlite3

    from core import device_channel_release
    from storage import device_legacy_cut, device_verified_image
    from storage.device_cutover_admission import CutoverNotReady

    released_home(tmp_path, 'v3.2.9', monkeypatch)
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    source = seal_home()
    baseline = source.baseline / 'main.sqlite3'
    if changed:
        other = baseline.with_suffix('.changed')
        shutil.copy2(baseline, other)
        with closing(sqlite3.connect(other)) as db:
            db.execute('CREATE TABLE changed_witness(x)')
        other.replace(baseline)
        with pytest.raises(CutoverNotReady):
            device_legacy_cut.stage_items(source)
        store = source.existing_store()
        if store is not None:
            with store.transaction(read_only=True) as db:
                assert not db.execute("SELECT 1 FROM sqlite_schema WHERE name='channel_legacy_items'").fetchone()
    else:
        monkeypatch.setattr(device_verified_image, '_sha256', lambda *_: pytest.fail('rehashed unchanged baseline'))
        assert device_legacy_cut.stage_items(source)


@pytest.mark.parametrize('seal_home',['full','slice'],indirect=True)
@pytest.mark.parametrize('scenario',['mixed','wrong-alias','empty'])
def test_staged_decisions_survive_replay_on_witnessed_empty_input(tmp_path,monkeypatch,seal_home,scenario,original_cut_graph):
    from storage import device_legacy_cut as cut, device_legacy_notice as notice
    args = ['--'+scenario] if scenario!='wrong-alias' else []
    released_home(tmp_path,'v3.2.9',monkeypatch,'released_schedule_items.py',*args)
    engine = get_cached_sqlite_engine()
    if scenario=='mixed':
        with engine.begin() as db:
            db.exec_driver_sql('ALTER TABLE device_schedule_links ADD COLUMN "extra?link" TEXT')
            db.exec_driver_sql("UPDATE device_schedule_links SET \"extra?link\"=CAST(x'ff' AS TEXT) WHERE operation_id='a'")
    if scenario=='wrong-alias':
        with engine.begin() as db:
            db.exec_driver_sql("UPDATE remote_device_sessions SET schedule_alias='different'")
    source = seal_home()
    assert source.private is None
    for _ in range(2):
        assert cut.stage_items(source) == (scenario!='empty')
        if scenario=='empty':
            assert not notice.stage(source) and source.existing_store() is None
        else:
            with source.mobile_store().transaction(read_only=True) as db:
                rows = dict(db.execute('SELECT id,outcome FROM channel_legacy_items'))
                assert rows['a']=='quarantine'
                assert rows['b']==('staged' if scenario=='mixed' else 'quarantine')
                if scenario=='mixed':
                    assert all(rows[key]=='quarantine' for key in ('a-bad-title','a-bad-receipt','a-bad-id','bad-seal'))


@pytest.mark.parametrize('seal_home', ['full','slice'], indirect=True)
@pytest.mark.parametrize('release', RELEASES)
def test_released_items_first_committed_link(tmp_path, monkeypatch, release, seal_home):
    from core import device_channel_release
    monkeypatch.setattr(device_channel_release,'SHIPS_V1',True)
    home = released_home(tmp_path, release, monkeypatch, 'released_schedule_items.py')
    ids = json.loads((home/'ids.json').read_text())
    # The released schedule writer populated only SQLite, not the instance's UI config.
    from config import paths
    from config.v2_config import V2Config
    assert paths.get_config_path().resolve().is_relative_to(home.resolve())
    config = V2Config.default()
    config.language = 'en'
    config.save()
    sealed = seal_home()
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
                _, shown = device_schedule._stored_schedule(private,reg,OWNER,now,item,subject=OWNER.subject,show=True)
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
