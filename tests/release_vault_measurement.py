"""Release-history-only page accounting. These writers are not a matched savings pair."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

from scripts import migration_release_guard as guard
from scripts.sqlite_predecessor_contract import _probe_env
from storage import migrations
from storage.compatibility import read_compatibility_epoch
from tests.test_device_health_release_compat import ROOT, source
from tests.test_migration_release_guard import requires_release_history

pytestmark = [pytest.mark.no_sqlite_template, requires_release_history]
TAG_SHA = 'c9bc6cdb239cc749e1056611124225b243289bbf'
PROBE = Path(__file__).with_name('fixtures') / 'vault_measurement_writer.py'


def _position(db, revision, epoch):
    with closing(sqlite3.connect(db.as_uri() + '?mode=ro', uri=True)) as conn:
        assert conn.execute('SELECT version_num FROM alembic_version').fetchall() == [(revision,)]
        assert read_compatibility_epoch(conn) == epoch


def _measure(tree, home, *, compact):
    env = _probe_env(home)
    proc = subprocess.run([sys.executable, '-IB', str(PROBE), str(tree), str(home)],
                          cwd=home, env=env, capture_output=True, text=True, timeout=90)
    assert proc.returncode == 0, proc.stderr
    observed = json.loads(proc.stdout.strip().splitlines()[-1])
    result = observed['result']
    assert result['operations'] == 3
    assert result['after']['logical_bytes'] >= result['before']['logical_bytes'] > 0
    assert observed['after']['rows']['vault_audit'] >= observed['before']['rows']['vault_audit'] + 3
    assert observed['before']['history_sha256'] != observed['after']['history_sha256']
    assert result['representation'] == {'inline_rows': 0 if compact else 3,
                                        'compact_rows': 3 if compact else 0, 'state_rows': int(compact)}
    # Check the captured policy, not merely the presence of an inline object or integer ref.
    db = home / 'state/vibe.sqlite'
    with closing(sqlite3.connect(db.as_uri() + '?mode=ro', uri=True)) as conn:
        # Both writers must account for the entire checkpointed registry, not
        # just vault_audit. Absolute page counts need not match across schemas.
        page_size = conn.execute('PRAGMA page_size').fetchone()[0]
        pages = conn.execute('PRAGMA page_count').fetchone()[0]
        free_pages = conn.execute('PRAGMA freelist_count').fetchone()[0]
        assert result['after']['logical_bytes'] == pages * page_size
        assert result['after']['used_page_bytes'] == (pages - free_pages) * page_size
        assert result['growth_bytes'] == pages * page_size - result['before']['logical_bytes']
        assert result['used_page_growth_bytes'] == (pages - free_pages) * page_size - result['before']['used_page_bytes']
        secret_id, = conn.execute("SELECT id FROM vault_secrets WHERE name='MEASUREMENT'").fetchone()
        rows = conn.execute("SELECT delivery FROM vault_audit WHERE event='proxied'").fetchall()
        assert len(rows) == 3
        for (delivery,) in rows:
            captured = json.loads(delivery)['_resource_access_snapshot']
            if compact:
                raw, = conn.execute('SELECT snapshot FROM vault_audit_access_snapshots WHERE id=?',
                                    (captured['ref'],)).fetchone()
                captured = json.loads(raw)
            resource, = captured['resources']
            assert (resource['name'], resource['resource_id']) == ('MEASUREMENT', secret_id)
            policy = resource['policy']
            assert (policy['organization_id'], policy['owner_user_id'], policy['access_level']) == (
                'fixture-org', 'fixture-owner', 'public')


def test_released_v3211_compact_vault_pages(tmp_path):
    tree = source('v3.2.11', tmp_path / 'released', 'scripts/sqlite_epoch3_workload.py',
                  required_sha=TAG_SHA, product_only=True)
    home = tmp_path / 'historical'
    _measure(tree, home, compact=True)
    _position(home / 'state/vibe.sqlite', '20261201_0106', 3)


def test_service_prepared_current_compact_vault_pages(tmp_path):
    home = tmp_path / 'current'
    db = home / 'state/vibe.sqlite'
    home.mkdir()
    guard.prepare_fixture_head(db)
    script = migrations._script_directory(migrations.alembic_config(db))
    head = script.get_current_head()
    epoch = migrations.declared_compatibility_epoch(script, {head})
    assert epoch == 4
    _position(db, head, epoch)
    _measure(ROOT, home, compact=True)
    _position(db, head, epoch)
