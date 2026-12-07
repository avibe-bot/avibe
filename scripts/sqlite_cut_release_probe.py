"""Installed-binary operations for the populated device-cut release proof.

Run by file path in the selected interpreter. Do not add checkout paths to the
installed process, and do not replace any product store, opener or service.
"""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import time


def position(db: Path) -> tuple[str, int]:
    with closing(sqlite3.connect(db.as_uri() + '?mode=ro', uri=True)) as conn:
        [(revision,)] = conn.execute('SELECT version_num FROM alembic_version')
        [(epoch,)] = conn.execute("SELECT value_json FROM state_meta WHERE key='compatibility_epoch'")
    return revision, int(epoch)


def integrity(db: Path) -> None:
    with closing(sqlite3.connect(db.as_uri() + '?mode=ro', uri=True)) as conn:
        if conn.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
            raise RuntimeError('State database integrity_check failed')
        if conn.execute('PRAGMA foreign_key_check').fetchone() is not None:
            raise RuntimeError('State database foreign_key_check failed')


def pairing(home: Path, *, seed: bool = False) -> dict:
    from config.v2_config import V2Config
    from storage import remote_access_authorization_service as authorizations
    from vibe.remote_access import binding_is_ready

    if seed:
        run = home.joinpath('proof-id').read_text()
        config = V2Config.default()
        config.platforms.enabled = []
        config.runtime.default_cwd = str(home / 'workspace')
        (home / 'workspace').mkdir(exist_ok=True)
        config.update.auto_update = False
        config.update.check_interval_minutes = 0
        config.update.model_hub_engine_auto_update = False
        cloud = config.remote_access.vibe_cloud
        cloud.enabled = True
        cloud.backend_url = 'http://127.0.0.1:1'
        cloud.direct = False
        cloud.instance_id = f'inst_{run}'
        cloud.instance_kind = 'personal'
        cloud.instance_secret = f'non-production-{run}'
        config.save()
        result = authorizations.reconcile_instance_binding(instance_id=cloud.instance_id, instance_kind=cloud.instance_kind)
        if result.get('ready') is not True:
            raise RuntimeError('Released pairing writer did not commit a ready binding')
    config = V2Config.load()
    cloud = config.remote_access.vibe_cloud
    binding = authorizations.load_instance_binding_state(ensure=False)
    if not binding or not cloud.is_runtime_paired() or not binding_is_ready(config):
        raise RuntimeError('The released pairing is not usable')
    # Do not print any credentials, including synthetic ones.
    return {
        'instance': cloud.instance_id,
        'kind': cloud.instance_kind,
        'generation': binding['generation'],
        'credentials_sha256': hashlib.sha256(json.dumps(cloud.runtime_credentials()).encode()).hexdigest(),
    }


def service_ready(home: Path) -> dict:
    from vibe import internal_client, runtime

    deadline = time.monotonic() + 55
    while time.monotonic() < deadline:
        pid = runtime.resolve_service_owner_pid(include_starting=False)
        if pid is not None and internal_client.health_identity_sync() is not None:
            if runtime.resolve_service_owner_pid(include_starting=False) == pid:
                return {'pid': pid, 'position': position(home / 'state/vibe.sqlite'), 'pairing': pairing(home)}
        time.sleep(.25)
    raise RuntimeError('Candidate Controller did not own the home and answer its normal health endpoint')