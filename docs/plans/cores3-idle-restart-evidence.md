# CoreS3 restart evidence

Local storage proof on `9ce8543af1` with #6887. The released sources are
`v3.2.14` at `6bb74a01acfd92d5cbd303535e2584f28c73fefd`. Tests ran on macOS
with Python 3.12, a disposable pytest home and the repository database
factories. No listener or live application ran. The receipt fixture doubles
peer identity and commits output through actual Delivery writers.

## Storage results

- `test_lost_tick_after_terminal_commit_survives_offline_and_morning` exits a
  child with status 73 immediately after terminal commit. No notification ran.
  Fresh Store instances, pooled engine disposal and changed launch IDs retained
  one result through 23:00, 08:00 and noon.
  The child commits at 22:30 UTC and the clock advances into the next day.
  Recovery grants only wake eligibility. This does not test the future
  scheduler or any audio link.
- `test_expiry_uses_terminal_time_across_reopen_and_reconnect` uses the
  committed 21:59 UTC Turn. A result remains eligible at 08:00 the next day
  and one microsecond before expiry. At exactly 24 hours both recovery and
  settlement refuse it. The Web row and original terminal timestamp survive.
  `test_unproven_age_is_web_only_after_reopen` checks malformed, timezone-free
  and future timestamps. The schema disallows terminal NULL, so the missing
  value is exercised directly at the age check.
- `test_actual_exit_on_either_side_of_atomic_replace` exits before and after
  replacement on a signed counter write and on retarget. The old slot survives
  before replacement, the new one after. The next admission prunes the other
  slot. `test_retired_target_never_reappears_after_new_write` verifies unchanged
  target, three distinct revisions for A→B→A, unpair, off, missing link and
  link failure. Unsupported links leave signed admission working.
- `test_only_matching_full_drain_settles_exact_committed_revision` rejects
  wrong connection, notify, playback, capture, source and segments. Only the
  matching drain survives reopen. Duplicate and superseded receipts cannot
  settle a correction. The current owner must supply the active envelope.
- `test_only_prose_drains_and_an_edited_link_can_be_spoken` reopens a Turn
  containing prose and a bare link. Only the prose revision settles. Editing
  the link into prose makes just that revision playable. Two further tests
  reject inconsistent coverage, over-budget output and incomplete pages.
  `test_request_lost_before_drain_refuses_without_writing` removes the real
  request link between selection and receipt and checks the unchanged window.
- `test_mixed_failed_and_unplayable_outputs_do_not_count` uses the current
  projection with real committed output. The bounded window protects an active
  envelope and never restores evicted requests on exact retry. Malformed data,
  a failed optional statement and outer rollback are covered separately.
- `test_restore_boundary_only_post_cut_windows_are_eligible` checks a real
  epoch-4 image with pending data against the official staged-image gate.
  `test_pre_cut_parent_cannot_authorize_recovery` opens the real epoch-3 parent
  through the repository's read-only binding reader and confirms it contains
  no window and cannot grant recovery. No restore or extra database copy ran.

## Reproduction

Run the storage suite in a disposable worktree with installed test dependencies.
The second command group extracts the released source, runs the exact fixture
below and deletes it. All experimental DDL and the test revision are confined
to pytest-owned state and a temporary Alembic graph. No migration is shipped.

```sh
PYTHONPATH=packaging/avibe-device python -B -m pytest -q tests/test_device_pending.py tests/test_device_session_receipts.py
```

```sh
set -eu
export CORES3_RELEASE_TREE=$(mktemp -d)
probe=tests/_pending_release_probe.py
test ! -e "$probe"
trap 'rm -f "$probe"; rm -rf "$CORES3_RELEASE_TREE"' EXIT
git archive 6bb74a01acfd92d5cbd303535e2584f28c73fefd storage core config vibe modules packaging/avibe-device pyproject.toml | tar -xf - -C "$CORES3_RELEASE_TREE"
awk '/^```python$/{copy=1;next} /^```$/{copy=0} copy' docs/plans/cores3-idle-restart-evidence.md > "$probe"
python -B -m pytest -q -s "$probe" --tb=short
```

Seven release cases passed. The fixed-clock switch case intentionally asserts
that an old result returns. This is the accepted draft 3.2 counterexample,
not an invalidation pass. The two trigger cases proved compatibility at 0159
and at a real temporary successor, separately from the failed release policy
classification. Both versions
refused the pending-bearing post-cut candidate. See the [decision note](cores3-switch-invalidation.md).

## Disposable fixture

```python
import importlib.util
from pathlib import Path
import sys
from types import SimpleNamespace
from datetime import datetime
from sqlalchemy import select
from storage.models import state_meta
from storage import voice_hardware_setting as setting
from tests.test_device_pending import reserve, recover, reopen, transaction, admit
from tests.test_device_session_receipts import receipt_owner  # noqa: F401
from tests.test_device_pending import plugin  # noqa: F401
import pytest

import os
root = Path(os.environ["CORES3_RELEASE_TREE"])

def load(name, path):
    spec = importlib.util.spec_from_file_location(name, root/path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module

@pytest.mark.parametrize('operation', ['switch', 'retarget', 'admit'])
def test_release(receipt_owner, operation, monkeypatch):
    h = receipt_owner
    old = load('old_v2', 'packaging/avibe-device/avibe_device/v2.py')
    old_setting = load('old_settings','storage/voice_hardware_setting.py')
    rid, _ = reserve(h)
    h.complete(rid, 'Done.')
    assert recover(h)
    legacy = old.Store(h.store.root)
    if operation == 'switch':
        with transaction(h) as conn:
            enabled = conn.execute(select(state_meta).where(state_meta.c.key == setting._ENABLED_KEY)).one()
            stamp = datetime.fromisoformat(enabled.updated_at)
        old_setting.datetime = SimpleNamespace(now=lambda tz: stamp)
        before = h.store.path.read_bytes()
        for flag in (False,True):
            with transaction(h) as conn:
                old_setting.set_enabled(conn,flag)
            if not flag:
                assert not recover(h)
        with transaction(h) as conn:
            assert conn.execute(select(state_meta).where(state_meta.c.key == setting._ENABLED_KEY)).one() == enabled
        assert h.store.path.read_bytes() == before
        reopen(h)
        assert recover(h), 'Counterexample: the old switch writer leaves no observable change'
        print('COUNTEREXAMPLE: identical switch row and pairing bytes, old result returns')
    else:
        before = legacy.path.read_bytes()
        if operation == 'retarget':
            legacy.set_bot('other',running=False)
            legacy.set_bot('main',running=False)
            assert before == legacy.path.read_bytes()
        else:
            n,sig = h.board.sign('ws',h.board.public)
            legacy.admit(fingerprint=h.board.fingerprint,public_key=h.board.public,counter=n,signature=sig)
        reopen(h)
        assert not recover(h)
        admit(h)
        assert not recover(h)
        print('RELEASED WRITER: old',operation,'invalidated, new admission cannot reendorse')


def test_release_open(receipt_owner):
    h = receipt_owner
    with transaction(h) as conn:
        print('CURRENT', conn.exec_driver_sql('select version_num from alembic_version').scalar(),conn.exec_driver_sql("select value_json from state_meta where key='compatibility_epoch'").scalar())
    path = h.engine.url.database
    from storage.db import dispose_cached_sqlite_engines
    dispose_cached_sqlite_engines()
    import subprocess
    result = subprocess.run([sys.executable,'-B','-c','''
from pathlib import Path
from storage.migrations import run_migrations
from storage.db import get_cached_sqlite_engine
from storage.voice_hardware_setting import set_enabled,enabled
import sys
p=Path(sys.argv[1])
r=run_migrations(p)
print('OLD OPEN',r.compatible_open,r.compatibility_epoch, r.stored_revisions)
assert r.compatible_open
with get_cached_sqlite_engine(p).begin() as conn:
    assert enabled(conn)
    set_enabled(conn,False)
    assert not enabled(conn)
    set_enabled(conn,True)
''',path], cwd=root, env={**os.environ,'PYTHONPATH':str(root)},check=False)
    assert result.returncode == 0

key = setting._ENABLED_KEY
window = setting.PENDING_KEY
statements = [f'''CREATE TRIGGER test_pending_{event} AFTER {event.upper()} ON state_meta
WHEN {when}
BEGIN DELETE FROM state_meta WHERE key='{window}'; END''' for event, when in (
    ('update', f"(OLD.key='{key}' AND (NEW.key<>'{key}' OR NEW.value_json<>'true')) OR (NEW.key='{key}' AND OLD.key<>'{key}')"),
    ('delete',f"OLD.key='{key}'"), ('insert', f"NEW.key='{key}'"))]

@pytest.mark.parametrize('mode', ['same_epoch','actual_revision'])
def test_trigger(receipt_owner, tmp_path, monkeypatch, mode):
    from storage import migrations, migration_policy
    from storage.db import dispose_cached_sqlite_engines
    import shutil, subprocess
    h=receipt_owner
    rid,_=reserve(h)
    h.complete(rid, 'Pending.')
    path=h.engine.url.database
    assert Path(path).is_relative_to(tmp_path)
    assert recover(h)
    if mode=='same_epoch':
        with transaction(h) as conn:
            for statement in statements:
                conn.exec_driver_sql(statement)
    else:
        graph=tmp_path / 'graph'
        shutil.copytree(migrations.alembic_dir(), graph, ignore=shutil.ignore_patterns('__pycache__'))
        body = '''from alembic import op
revision = '20990101_9999'
down_revision = '20261229_0159'
branch_labels = None
depends_on = None
MIGRATION_SAFETY = 'additive'
MIGRATION_COMPATIBILITY = 'additive'
def upgrade():
''' + ''.join(f'    op.execute({sql!r})\n' for sql in statements) + 'def downgrade():\n    pass\n'
        print('POLICY', migration_policy.classify_migration_source(body), migration_policy.startup_migration_problem(body))
        (graph/'versions'/'20990101_9999_trigger_probe.py').write_text(body)
        monkeypatch.setattr(migrations,'alembic_dir',lambda: graph)
        dispose_cached_sqlite_engines()
        migrations.run_migrations(Path(path))
    dispose_cached_sqlite_engines()
    prog='''
from pathlib import Path
from storage.migrations import run_migrations
from storage.db import get_cached_sqlite_engine
from storage import voice_hardware_setting as s
from storage.models import state_meta
from sqlalchemy import select
from datetime import datetime
from types import SimpleNamespace
import sys
p=Path(sys.argv[1]); win=sys.argv[2]
r=run_migrations(p)
print('OLD OPEN',r.compatible_open,r.compatibility_epoch,r.stored_revisions)
assert r.compatible_open
engine=get_cached_sqlite_engine(p)
with engine.begin() as c:
    original=c.execute(select(state_meta).where(state_meta.c.key==s._ENABLED_KEY)).one()
    stamp=datetime.fromisoformat(original.updated_at)
    s.datetime=SimpleNamespace(now=lambda tz:stamp)
    s.set_desired_running(c,'other',True)
    s.set_enabled(c,True)
    def window(): return c.scalar(select(state_meta.c.value_json).where(state_meta.c.key==win))
    saved=window()
    assert saved
    others = c.execute(select(state_meta).where(state_meta.c.key.not_in([win, s._ENABLED_KEY]))).all()
    c.exec_driver_sql('BEGIN IMMEDIATE') if not c.connection.driver_connection.in_transaction else None
    with c.begin_nested() as nested:
        s.set_enabled(c,False)
        assert window() is None
        nested.rollback()
    assert window()==saved and s.enabled(c)
    s.set_enabled(c,False)
    s.set_enabled(c,True)
    assert c.execute(select(state_meta).where(state_meta.c.key==s._ENABLED_KEY)).one()==original
    assert window() is None and s.desired_running(c,'other')
    assert c.execute(select(state_meta).where(state_meta.c.key.not_in([win, s._ENABLED_KEY]))).all()==others
    print('OLD HELPER: same timestamp off/on cleared only window, rollback and unrelated writes preserved')
'''
    result=subprocess.run([sys.executable,'-B','-c',prog,path,window],cwd=root,env={**os.environ,'PYTHONPATH':str(root)},check=False)
    assert result.returncode==0
    reopen(h)
    assert not recover(h)
    for action in ('delete','replace'):
        rid,_=reserve(h)
        h.complete(rid,'Check.')
        assert recover(h)
        with transaction(h) as conn:
            if action=='delete':
                conn.execute(state_meta.delete().where(state_meta.c.key==key))
                setting.set_enabled(conn,True)
            else:
                conn.execute(state_meta.insert().prefix_with('OR REPLACE').values(key=key,value_json='true',updated_at=setting.enabled_stamp(conn)))
        assert not recover(h)

def test_restore_readonly(receipt_owner):
    from storage.backups import _check_restore_boundaries
    from storage.migrations import IncompatibleDatabaseRevisionError
    from storage.db import dispose_cached_sqlite_engines
    import subprocess
    h=receipt_owner
    rid,_=reserve(h)
    h.complete(rid,'Pending.')
    path=Path(h.engine.url.database)
    dispose_cached_sqlite_engines()
    with pytest.raises(IncompatibleDatabaseRevisionError, match='before its device update'):
        _check_restore_boundaries(path, path)
    print('current refuses epoch 4 staged image')
    result=subprocess.run([sys.executable,'-B','-c','''
from storage.backups import _check_restore_boundaries
from storage.migrations import IncompatibleDatabaseRevisionError
from pathlib import Path
import sys
p=Path(sys.argv[1])
try: _check_restore_boundaries(p,p)
except IncompatibleDatabaseRevisionError as e:
    assert 'before its device update' in str(e)
    print('release refuses epoch 4 staged image')
else: raise AssertionError('unexpected restore admission')
''',str(path)],cwd=root,env={**os.environ,'PYTHONPATH':str(root)},check=False)
    assert result.returncode==0
```
