"""Installed-binary operations for the populated device-cut release proof.

Run by file path in the selected interpreter. Do not add checkout paths to the
installed process, and do not replace any product store, opener or service.
"""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import socket
import sqlite3
import struct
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
    from vibe.remote_access import _transition_instance_binding, binding_is_ready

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
        result = _transition_instance_binding(instance_id=cloud.instance_id, instance_kind=cloud.instance_kind)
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


def seed_phone(home: Path) -> dict:
    """Use the installed old pairing path, without an actual phone or Cloud."""
    from storage import device_health_registry
    from storage.mobile_store import MobileStore, mobile_store_path

    run = (home / 'proof-id').read_text()
    identity = {'id': pairing(home)['instance'], 'name': 'Release proof',
                'owner': 'fixture@example.invalid', 'owner_subject': f'owner-{run}'}
    private = mobile_store_path()
    if private != home / 'state/mobile/mobile.sqlite3' or private.exists():
        raise RuntimeError('Refusing to seed a phone outside the fresh proof home')
    store = MobileStore()
    request, _ = store.create_request('health.connect', identity)
    pairing_code = device_health_registry.issue_pairing(store, request['id'], identity, None)['pairing_code']
    phone = device_health_registry.pair(store, {'pairing_code': pairing_code, 'device_name': 'Proof iPhone',
                                                'platform': 'ios', 'app_version': '1', 'metrics': ['steps']}, identity)
    authenticated = store.authenticate(phone['credential'], identity)
    if authenticated['id'] != phone['device_id']:
        raise RuntimeError('Released phone did not pair')
    return {'paired_device': phone['device_id']}


# Fixed format-v1 limits for this small, paired fixture, not computed from an
# output image: 5 main sections / 3 private sections, one index each, 4 KiB
# pages, with headroom for small payload variation. CI also reports actuals.
PROJECTION_MAX = {'main': 64 * 1024, 'private': 48 * 1024}
MIN_BULK_GROWTH = 16 * 1024 * 1024


def source_facts(home: Path) -> dict:
    """Snapshot the extractor's declared input rows before the product starts."""
    from storage import device_evidence_slice as fmt
    from storage import device_private_namespace as ns
    from storage.device_cutover import MAIN_TABLES, PREFIX

    main = home / 'state/vibe.sqlite'
    private = home / 'state/mobile/mobile.sqlite3'
    with closing(sqlite3.connect(main.as_uri() + '?mode=ro', uri=True)) as reg, \
            closing(sqlite3.connect(private.as_uri() + '?mode=ro', uri=True)) as phone:
        # Read the released names through TEMP views; nothing is restamped or
        # written to either source. The output is independently verified later.
        for db, aliases in ((reg, {t: PREFIX + t for t in MAIN_TABLES}), (phone, ns.TABLES)):
            for old, new in aliases.items():
                if db.execute('SELECT 1 FROM main.sqlite_schema WHERE name=?', (old,)).fetchone():
                    db.execute(f'CREATE TEMP VIEW {new} AS SELECT * FROM main.{old}')
            db.execute('BEGIN')
        reg.create_function('device_utf8', 1, fmt.valid_utf8, deterministic=True)
        reg.text_factory = phone.text_factory = fmt.Text
        receipts = {}
        for role, specs in fmt.SCHEMAS.items():
            receipts[role] = {}
            for spec in specs:
                rows = fmt.Stream()
                for row in fmt._source_rows(spec, role, reg, phone):
                    rows.add(row)
                receipts[role][spec.name] = rows.receipt()
    if receipts['private']['devices'][0] < 1 or receipts['private']['requests'][0] < 1:
        raise RuntimeError('Projection comparison requires real phone and request rows')
    return {'sections': receipts, 'bytes': {'main': main.stat().st_size, 'private': private.stat().st_size},
            'inodes': {role: [p.stat().st_dev, p.stat().st_ino] for role, p in [('main', main), ('private', private)]}}


def verify_projection_image(image: Path, role: str, sections: dict) -> None:
    from storage import device_evidence_slice as fmt

    with closing(sqlite3.connect(image.as_uri() + '?mode=ro&immutable=1', uri=True)) as db:
        fmt.verify(db, role, sections)


def projection_files(home: Path, source: dict) -> dict:
    """Bind the final files to the committed cut receipt and original rows."""
    from storage import device_evidence_slice as fmt
    from storage.device_cutover import _baseline, _bound_stage, _phase, _retained, _sealing_epochs

    main = home / 'state/vibe.sqlite'
    mobile = main.parent / 'mobile'
    with closing(sqlite3.connect(main.as_uri() + '?mode=ro', uri=True)) as reg:
        receipt = _phase(reg)
    if receipt.get('phase') != 'paired' or receipt.get('file') is not True:
        raise RuntimeError('Service did not commit both paired device projection roles')
    directory = _baseline(mobile, receipt)
    stage = _bound_stage(mobile, receipt)
    files = {'main.sqlite3', 'private.sqlite3', 'manifest'}
    if {p.name for p in directory.iterdir()} != files or directory.is_symlink():
        raise RuntimeError('Unexpected files in the committed device evidence publication')
    if stage != directory and os.path.lexists(stage):
        raise RuntimeError('Published projection left a second staging directory')
    for name in files:
        path = directory / name
        if not path.is_file() or path.is_symlink() or path.stat().st_nlink != 1:
            raise RuntimeError('Device evidence is not a single physical regular file')
    if (directory / 'manifest').stat().st_size > fmt.LIMIT:
        raise RuntimeError('Device evidence manifest exceeds the format limit')
    raw = (directory / 'manifest').read_bytes()
    manifest, digest = fmt.manifest(raw, receipt['cut'], True, sealed_epoch=_sealing_epochs(main)[1])
    if digest != receipt.get('manifest'):
        raise RuntimeError('Device evidence manifest is not bound to the cut receipt')
    sizes = {}
    for role in PROJECTION_MAX:
        image = directory / (role + '.sqlite3')
        info = manifest['images'][role]
        size = image.stat().st_size
        if not 0 < size <= PROJECTION_MAX[role] or size * 2 >= source['bytes'][role]:
            raise RuntimeError(f'{role} projection exceeds the fixed v1 or relative source bound')
        if hashlib.sha256(image.read_bytes()).hexdigest() != info['sha256'] or info['sections'] != source['sections'][role]:
            raise RuntimeError(f'{role} projection does not match the retained file and released source rows')
        verify_projection_image(image, role, info['sections'])
        sizes[role] = {'bytes': size, 'tables': sorted(info['sections']), 'sections': info['sections']}
    for role, path in [('main', main), ('private', mobile / 'mobile.sqlite3')]:
        if [path.stat().st_dev, path.stat().st_ino] != source['inodes'][role]:
            raise RuntimeError(f'Candidate replaced the original {role} database')
    return {'stage': str(stage), 'published': str(directory), 'retained': _retained(receipt), 'images': sizes,
            'source_bytes': source['bytes'], 'max_image_bytes': max(i['bytes'] for i in sizes.values()),
            'total_image_bytes': sum(i['bytes'] for i in sizes.values()), 'manifest_bytes': len(raw)}


def service_ready(home: Path) -> dict:
    from vibe import __version__, internal_client, runtime

    deadline = time.monotonic() + 55
    while time.monotonic() < deadline:
        pid = runtime.resolve_service_owner_pid(include_starting=False)
        record = runtime.read_service_instance_lock_record() or {}
        if pid is None or record.get('pid') != pid or not record.get('start_token'):
            time.sleep(.25)
            continue
        if record['start_token'] != runtime.process_start_token(pid) or record.get('avibe_version') != __version__:
            raise RuntimeError('Candidate service owner has the wrong start token or build version')
        # This guard is Linux-only. Bind the health endpoint to the process we
        # launched, not merely to the presence of some socket in the home.
        path = internal_client.default_socket_path()
        try:
            with socket.socket(socket.AF_UNIX) as peer:
                peer.settimeout(1)
                peer.connect(str(path))
                endpoint_pid, _, _ = struct.unpack('3i', peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        except (FileNotFoundError, ConnectionRefusedError):
            time.sleep(.25)
            continue
        if endpoint_pid != pid:
            raise RuntimeError('Candidate control socket belongs to a different process')
        health = internal_client.health_identity_sync(path)
        if health is not None and record == runtime.read_service_instance_lock_record():
            if health.get('device_storage') != 'ready' or not health.get('device_staged_generation'):
                raise RuntimeError('Candidate answered health but device storage did not become ready')
            return {'pid': pid, 'position': position(home / 'state/vibe.sqlite'), 'pairing': pairing(home)}
        time.sleep(.25)
    raise RuntimeError('Candidate Controller did not own the home and answer its normal health endpoint')