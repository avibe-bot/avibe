"""Private mobile contracts: fake device only; no ambient runtime or network."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import errno
import hashlib
import json
import os
from pathlib import Path
import shlex
import sqlite3
import sys
from types import SimpleNamespace

import pytest

from core.handlers import devices, mobile_health
from core.mobile_health_contract import LEGACY_METRICS, METRICS, MobileError, validate_result, validate_upload
from storage import mobile_store
from storage.mobile_store import MobileStore
from tests.ui_server_test_helpers import _save_config, csrf_headers
from vibe import cli, permissions, ui_server

IDENTITY = {"id": "inst_123", "name": "Synthetic instance", "owner": "owner@example.test"}


@pytest.fixture
def clock(monkeypatch):
    current = [datetime(2026, 11, 18, 1, tzinfo=timezone.utc)]
    monkeypatch.setattr(mobile_store, "_now", lambda: current[0].isoformat())
    return current


@pytest.fixture
def store(clock):
    return MobileStore()


@pytest.fixture
def paired_store(clock, prepare_moved_device, tmp_path):
    return prepare_moved_device('empty-file', configure=lambda: _save_config(tmp_path)).mobile_store()


def legacy_initial_request(store, identity=IDENTITY):
    """Seed a released initial card; current connect cannot add a second phone."""
    request_id = "mreq_" + mobile_store.secrets.token_hex(16)
    now = mobile_store._now()
    with store.transaction() as conn:
        conn.execute(
            "INSERT INTO requests(id,operation,instance_id,owner,metrics,state,created_at,expires_at,caller) "
            "VALUES(?,'health.connect',?,?,?,'queued',?,?,'legacy-fixture')",
            (request_id, identity["id"], identity["owner"], json.dumps(list(LEGACY_METRICS)),
             now, mobile_store._after(now, hours=24)),
        )
    return store.show_request(request_id)


def pair_device(store, *, installation="synthetic-install", names=None, legacy_initial=False):
    names = names or ["steps", "sleep"]
    if legacy_initial:
        request = legacy_initial_request(store)
    else:
        request, _ = store.create_request("health.connect", IDENTITY, names=names)
    code = store.issue_pairing(request["id"], IDENTITY)
    result = store.pair({
        "pairing_code": code["pairing_code"], "device_name": "假设备 iPhone",
        "platform": "ios", "app_version": "1.2.3", "metrics": names,
        "installation_id": installation,
    }, IDENTITY)
    return result, request


def upload_payload(*, seq=1, day="2026-11-18", names=("steps", "sleep"), empty=False):
    items = []
    for name in names:
        value = {"count": 987654321} if name == "steps" else {
            "asleep_minutes": 400.5, "in_bed_minutes": None,
            "start_at": "2026-11-17T23:00:00+08:00", "end_at": "2026-11-18T07:00:00+08:00",
            "stages": {"core": 300.5, "deep": 100},
        }
        items.append({
            "metric": name, "day": day, "timezone": "Asia/Shanghai",
            "availability": "empty" if empty else "ok", "value": None if empty else value,
            "latest_sample_end_at": None if empty else "2026-11-18T07:00:00+08:00",
            "queried_at": "2026-11-18T08:30:00+08:00", "closed": False,
        })
    return {
        "device_seq": seq, "computed_at": "2026-11-18T08:31:00+08:00",
        "window": {"metrics": list(names), "from": day, "to": day},
        "items": items, "failures": [],
    }


def device_for(store, paired):
    return store.authenticate(paired["credential"], IDENTITY)


def test_history_follows_the_owner_and_the_connected_phone_wins_a_shared_day(prepare_moved_device, monkeypatch, clock):
    from tests.fixtures.device_owner_history import owner_phones, upload, read
    _, ctx, add = owner_phones(prepare_moved_device, monkeypatch)
    first, a = add('phone-a')
    upload(ctx, first, a, '2026-11-16', 16, 2)
    ended = upload(ctx, first, a, '2026-11-17', 170, 3)
    second, b = add('phone-b')
    # The ended phone cannot upload under its retired grant. Move only the
    # private receipt clock back so receipt order deliberately opposes source priority.
    clock[0] -= timedelta(seconds=1)
    current = upload(ctx, second, b, '2026-11-17', 17, 2)
    assert current['received_at'] < ended['received_at']
    items = read(ctx, '2026-11-16', '2026-11-17')
    assert [i['value'] for i in items] == [{'count': 16}, {'count': 17}]
    assert items[1]['received_at'] == current['received_at']


def test_later_receipt_wins_a_day_only_ended_phones_hold(prepare_moved_device, monkeypatch, clock):
    from tests.fixtures.device_owner_history import owner_phones, upload, read
    _, ctx, add = owner_phones(prepare_moved_device, monkeypatch)
    day = '2026-11-16'
    first, a = add('phone-a')
    earlier = upload(ctx, first, a, day, 4, 2)
    second, b = add('phone-b')
    clock[0] += timedelta(seconds=1)
    later = upload(ctx, second, b, day, 9, 2)
    add('phone-c')
    assert later['received_at'] > earlier['received_at']
    item, = read(ctx, day, day)
    assert item['value'] == {'count': 9} and item['received_at'] == later['received_at']


def test_an_empty_day_never_blanks_a_day_with_data(prepare_moved_device, monkeypatch):
    from core.handlers import devices
    from tests.fixtures.device_owner_history import owner_phones, read, upload
    _, ctx, add = owner_phones(prepare_moved_device, monkeypatch)
    first, grant = add('phone-a', ('steps', 'sleep'))
    day = '2026-11-16'
    def send(seq, day, *, empty=False, partial=False):
        body = upload_payload(seq=seq, day=day, empty=empty)
        if partial:
            body['items'][0]['value'] = {'count': 1234}
            body['items'][1]['value'].update(asleep_minutes=380.0, stages={'core': 280.0})
        return devices.upload_health_days(first.token, dict(body, grant_id=grant, stream='recent'), open_source=ctx.open_source)
    def both():
        return devices.health_read(ctx, ['steps', 'sleep'], start=day, end=day)['metrics']
    send(2, day)
    send(3, day, empty=True)
    items = both()
    assert items['steps']['items'][0]['value'] == {'count': 987654321}
    assert items['sleep']['items'][0]['availability'] == 'ok'
    send(4, '2026-11-17', empty=True)
    send(5, '2026-11-17')
    assert read(ctx, '2026-11-17', '2026-11-17')[0]['value'] == {'count': 987654321}
    send(6, day, partial=True)
    items = both()
    assert items['steps']['items'][0]['value'] == {'count': 1234}
    sleep = items['sleep']['items'][0]['value']
    assert sleep['asleep_minutes'] == 380.0 and sleep['stages'] == {'core': 280.0}
    second, successor = add('phone-b')
    upload(ctx, second, successor, day, None, 2)
    assert read(ctx, day, day)[0]['value'] == {'count': 1234}


def test_health_read_audit_upgrades_v1_without_breaking_its_named_insert_and_cleanup(prepare_moved_device, clock):
    from contextlib import closing
    from config.v2_config import V2Config

    v1_insert = ('INSERT INTO accesses(at,caller,session_id,operation,metrics,from_day,to_day) '
                 'VALUES(?,?,?,?,?,?,?)')
    v1_row = (clock[0].isoformat(), 'v1', None, 'health.read', '["steps"]', '2026-11-18', '2026-11-18')

    def configure():
        # Exercise the same schema writer the cut invokes, on the old test's
        # synthetic missing-column shape, before the real move verifies the input.
        with closing(sqlite3.connect(mobile_store.mobile_store_path())) as db, db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('ALTER TABLE accesses DROP COLUMN device_id')
            db.execute(v1_insert, v1_row)
            mobile_store.install_mobile_schema(db)
            assert db.execute('PRAGMA user_version').fetchone()[0] == 2
        return V2Config.default()

    source = prepare_moved_device('empty-file', configure=configure)
    upgraded = source.mobile_store()
    paired, _ = pair_device(upgraded)
    upgraded.read(['steps'], '2026-11-18', '2026-11-18', caller='v2')
    with upgraded.transaction() as conn:
        conn.execute(v1_insert, v1_row)
        conn.execute('DELETE FROM accesses WHERE at<=?', ((clock[0] - timedelta(days=90)).isoformat(),))
        assert [r[0] for r in conn.execute("SELECT device_id FROM accesses WHERE operation='health.read' ORDER BY id")] == [None, paired['device_id'], None]
    assert source.mobile_store().active_device()['id'] == paired['device_id']  # Reopen is idempotent.


def test_day_window_is_atomic_monotonic_and_preserves_empty_and_failure(paired_store):
    """Incomplete uploads cannot partially replace data; failures keep prior days."""
    paired, _ = pair_device(paired_store)
    device = device_for(paired_store, paired)
    first = upload_payload(empty=True)
    incomplete = {**first, "items": first["items"][:1]}
    with pytest.raises(MobileError, match="incomplete_window"):
        paired_store.upload(device, incomplete)
    paired_store.upload(device, first)
    with pytest.raises(MobileError, match="stale_seq"):
        paired_store.upload(device, first)
    read = paired_store.read(["steps", "sleep"], "2026-11-17", "2026-11-18", caller="codex", max_age=21600)
    for name in ("steps", "sleep"):
        items = read["metrics"][name]["items"]
        assert items[0]["availability"] == "not_synced"
        assert items[1]["availability"] == "empty" and items[1]["value"] is None
        assert read["metrics"][name]["freshness"]["stale"] is True
        assert items[1]["received_at"]
    failed = upload_payload(seq=3)
    failed["items"] = [item for item in failed["items"] if item["metric"] == "steps"]
    failed["failures"] = [{
        "metric": "sleep", "at": "2026-11-18T08:35:00+08:00", "code": "protected_data_unavailable",
    }]
    paired_store.upload(device, failed)
    assert paired_store.status()["metrics"]["sleep"]["last_failure"]["code"] == "protected_data_unavailable"
    assert paired_store.read(["sleep"], "2026-11-18", "2026-11-18", caller="codex")[
        "metrics"]["sleep"]["items"][0]["value"] is None
    validate_upload(upload_payload(), allowed_metrics=["steps", "sleep"])


def test_health_days_never_age_out_and_outlive_credential_expiry_until_cleared(prepare_moved_device, monkeypatch):
    import time
    from core.handlers import devices, device_schedule_recovery as recovery
    from storage import device_health_retirement as retire, device_channel_registry as links
    from tests.fixtures.device_owner_history import owner_phones, upload, read
    store, ctx, add = owner_phones(prepare_moved_device, monkeypatch)
    first, g = add('old-phone')
    days = ('2020-10-19', '2020-10-20')
    for seq, day in enumerate(days, 2):
        upload(ctx, first, g, day, 987654321, seq)
    def old_days():
        return [i['value'] for i in read(ctx, *days)]
    assert old_days() == [{'count': 987654321}] * 2
    with retire.writer() as reg:
        reg.execute(links.links.update().where(links.links.c.epoch == first.epoch).values(last_seen=int(time.time())-links.IDLE-1))
    recovery._maintain(None, open_source=ctx.open_source)
    with pytest.raises(MobileError):
        upload(ctx, first, g, days[0], 99, 4)
    add('reconnected-phone')
    assert old_days() == [{'count': 987654321}] * 2
    assert devices.erase_health(ctx) == {'purged': True}
    with store.transaction(read_only=True) as conn:
        assert conn.execute('SELECT count(*) FROM health_days').fetchone()[0] == 0
    assert b'987654321' not in store.path.read_bytes()


@pytest.fixture
def channel_owner(prepare_moved_device, monkeypatch):
    """A signed owner on a fresh link, after the real move of the released empty file."""
    from dataclasses import replace
    from storage.remote_access_authorization_service import reconcile_instance_binding
    from tests.test_device_health_service import signed_phones
    from tests.test_instance_device_registry import mock_device_access
    from tests.test_remote_access_vibe_cloud import _config

    def start(kind="personal", organization=None, access_mode="allowlist", entries=()):
        config = _config()
        cloud = config.remote_access.vibe_cloud
        cloud.instance_kind, cloud.instance_secret = kind, "fixture-runtime-credential"
        projection = {"instance": {"id": cloud.instance_id, "organization": organization, "access_mode": access_mode},
                      "access": {"owner": {"user_id": "owner", "email": "owner@test.invalid"}, "entries": list(entries)}}
        monkeypatch.setattr(permissions, "_get_current_permissions", lambda _: SimpleNamespace(source="live", projection=projection))
        mock_device_access(monkeypatch, {"owner": ("owner", "owner")})

        def configure():
            config.save()
            return config

        source = prepare_moved_device("empty-file", configure=configure)
        assert reconcile_instance_binding(instance_id=cloud.instance_id, instance_kind=kind)["ready"]
        env = signed_phones(config)
        phone, _ = env.add("health-owner-phone")
        phone.ctx = replace(phone.ctx, instance_kind=kind)
        return phone, replace(env.ctx, authority=phone.ctx), config, source

    return start


def upload_days(phone, ctx, grant, payload=None):
    body = upload_payload(seq=2, names=["steps"]) if payload is None else payload
    ack = devices.upload_health_days(phone.token, dict(body, grant_id=grant, stream="recent"), open_source=ctx.open_source)
    assert (ack["accepted_seq"], ack["grant_id"]) == (body["device_seq"], grant)


@pytest.mark.parametrize('version,expected', [
    ('1', '1'), ('1.0.0', '1.0.0'), ('1.0 (92.1)', '1.0 (92.1)'), ('1.0 (12345678.1)', '1.0 (12345678.1)'),
    ('1.0 (123456789.1)', 'unknown'), ('', 'unknown'), ('1..0', 'unknown'), ('1.', 'unknown'),
    ('1 (2.)', 'unknown'), ('1 ()', 'unknown'), ('1 (2', 'unknown'), ('1 (2))', 'unknown'),
    ('１.０', 'unknown'), ('1  (2)', 'unknown'), ('1\t(2)', 'unknown'), ('1\n', 'unknown'),
    ('1.0 beta', 'unknown'), ('1 code=other', 'unknown'),
])
def test_refusal_log_accepts_only_bounded_numeric_versions(caplog, version, expected):
    from vibe.health_refusal_log import log_refusal
    log_refusal('device_upload', MobileError('invalid_payload'), app_version=version)
    assert caplog.messages == [f'health_refused route=device_upload status=422 code=invalid_payload '
                               f'device=unknown app_version={expected} field=unknown']


def test_health_refusal_warning_on_device_ingress(channel_owner, monkeypatch, caplog):
    from tests.fixtures.device_serving_origin import paired_http_client
    from tests.test_device_health_service import connect
    from vibe.ui_device_channel_routes import DAYS_PATH, MANIFEST_PATH, RESULT_PATH

    phone, ctx, config, _ = channel_owner()
    grant = connect(phone, ctx, ['steps'])
    headers = {'Authorization': 'Bearer ' + phone.token}
    body = dict(upload_payload(seq=2, names=['steps']), stream='recent', grant_id=grant)
    prefix = f'health_refused route=device_upload status=422 code=invalid_payload device={phone.device[:8]} '
    with paired_http_client(monkeypatch, config) as client:
        manifest = dict(contract=1, app_version='1.0 (92.1)', os_version='1', timezone='UTC', capabilities={})
        assert client.put(MANIFEST_PATH, headers=headers, json=manifest).status_code == 200
        caplog.clear()
        body['items'][0]['value']['count'] = -2.5  # Fractional and remains invalid if positive fractions normalize.
        response = client.put(DAYS_PATH, headers=headers, json=body)
        assert (response.status_code, response.json()) == (422, {'ok': False, 'code': 'invalid_payload', 'device_channel': 1})
        assert caplog.record_tuples == [('vibe.health_refusal_log', 30, prefix + 'app_version=1.0 (92.1) field=steps')]

        caplog.clear()
        body['items'][0]['value']['count'] = 3
        assert client.put(DAYS_PATH, headers=headers, json=body).status_code == 200
        assert not caplog.records

        caplog.clear()
        response = client.post(RESULT_PATH, headers=headers, json={
            'id': 'unused', 'lease_token': 'a' * 43, 'generation': 1, 'operation': 'health.refresh',
            'item_id': None, 'receipt': {'outcome': 'private@example.test'},
        })
        assert response.status_code == 422
        # The receipt grammar precedes credential lookup. Don't identify a phone from request data.
        assert caplog.record_tuples == [('vibe.health_refusal_log', 30, 'health_refused route=device_result status=422 '
                                        'code=invalid_payload device=unknown app_version=unknown field=outcome')]


def test_legacy_health_refusals_hide_untrusted_input(paired_store, monkeypatch, caplog):
    from vibe import ui_mobile_routes as routes
    from vibe.ui_compat import CompatApp

    # Exercise the legacy handler without changing the shipping retirement fence.
    app = CompatApp()
    routes.register_mobile_routes(app)
    monkeypatch.setattr(routes, 'MobileStore', lambda: paired_store)
    monkeypatch.setattr(routes, 'current_identity', lambda _: IDENTITY)
    paired, req = pair_device(paired_store)
    headers = {'Authorization': 'Bearer ' + paired['credential']}
    hostile = 'unknown_metric_private@example.test' + 'x' * 1000
    with paired_store.transaction() as db:
        db.execute('UPDATE devices SET app_version=? WHERE id=?', (hostile, paired['device_id']))
    client = app.test_client()
    payload = upload_payload()
    payload['window']['metrics'] = [hostile]
    payload['items'][0]['value'] = 'private@example.test'
    caplog.clear()
    assert client.put(routes.DEVICE_PREFIX + '/health/days', headers=headers, json=payload).status_code == 422
    assert caplog.record_tuples == [('vibe.health_refusal_log', 30, 'health_refused route=mobile_upload status=422 '
                                    f'code=unsupported_metric device={paired["device_id"][:8]} app_version=unknown field=unknown')]
    caplog.clear()
    result = client.post(f'{routes.DEVICE_PREFIX}/requests/{req["id"]}/result', headers=headers,
                         json={'outcome': hostile, 'claim_token': 'unused'})
    assert result.status_code == 422
    assert caplog.record_tuples == [('vibe.health_refusal_log', 30, 'health_refused route=mobile_result status=422 '
                                    f'code=invalid_payload device={paired["device_id"][:8]} app_version=unknown field=outcome')]


def test_refresh_timeout_retains_existing_data_and_never_reports_success(channel_owner):
    from tests.test_device_health_service import connect

    phone, ctx, _, _ = channel_owner()
    upload_days(phone, ctx, connect(phone, ctx, ["steps"]))
    # These are the two real service calls that the read --refresh adapter combines.
    pending = devices.create_request(ctx, "health.refresh", {"metrics": ["steps"]}, wait=0)["request"]
    data = devices.health_read(ctx, ["steps"], start="2026-11-18", end="2026-11-18")
    assert pending["state"] == "waiting_for_device"
    assert devices.show_request(ctx, pending["id"])["request"]["state"] == "waiting_for_device"
    assert data["metrics"]["steps"]["items"][0]["value"]["count"] == 987654321


@pytest.fixture
def mobile_http(monkeypatch, tmp_path, store):
    config = _save_config(tmp_path)
    projection = {
        "instance": {"id": "inst_123", "name": "Synthetic instance", "access_mode": "allowlist"},
        "access": {"owner": {"email": "owner@example.test"}, "entries": []},
    }
    config.remote_access.vibe_cloud.instance_kind = "personal"
    config.remote_access.vibe_cloud.instance_secret = "fake-test-secret"
    config.save()
    monkeypatch.setattr(permissions, "_get_current_permissions", lambda *_args: SimpleNamespace(
        source="live", projection=projection,
    ))
    ui_server._auth_ratelimit.clear()
    return ui_server.app.test_client(), projection


ORG = {"id": "org_synthetic", "name": "Synthetic organization"}
SHARED = [
    {"kind": "email", "value": "colleague@example.test", "role": "member"},
    {"kind": "organization_group", "value": "grp_synthetic", "role": "viewer"},
]


@pytest.mark.parametrize("kind, organization, access_mode, entries", [
    ("personal", None, "allowlist", SHARED),
    ("personal", None, "public", []),
    ("organization", ORG, "allowlist", []),
    ("organization", ORG, "allowlist", SHARED),
    ("organization", ORG, "public", SHARED),
], ids=["personal-shared", "personal-public", "org", "org-shared", "org-public"])
def test_health_sync_is_personal_only_regardless_of_sharing(channel_owner, kind, organization, access_mode, entries):
    from tests.test_device_health_service import connect

    phone, ctx, _, _ = channel_owner(kind, organization, access_mode, entries)
    if kind == "organization":
        with pytest.raises(MobileError, match="health_unavailable_on_organization") as refused:
            connect(phone, ctx, ["steps", "sleep"])
        assert refused.value.status == 409
        return
    grant = connect(phone, ctx, ["steps", "sleep"])
    upload_days(phone, ctx, grant, upload_payload(seq=2))
    data = devices.health_read(ctx, ["steps", "sleep"], start="2026-11-18", end="2026-11-18")
    assert data["metrics"]["steps"]["items"][0]["value"]["count"] == 987654321
    assert data["metrics"]["sleep"]["items"][0]["availability"] == "ok"


@pytest.mark.parametrize("failure", [
    "cached-projection", "permissions-unavailable", "missing-credentials", "no-owner", "other-instance",
])
def test_unconfirmed_eligibility_pauses_without_revoking_or_purging(channel_owner, monkeypatch, failure, request):
    from tests.test_device_health_service import connect, values
    from vibe import runtime

    phone, ctx, config, source = channel_owner()
    grant = connect(phone, ctx, ["steps"])
    store = source.mobile_store()
    upload_days(phone, ctx, grant)
    # Capture the registry grant/epoch as well as the private enrollment and daily values.
    def retained():
        from storage.device_channel_registry import links
        with devices._preflight_read() as reg:
            row = reg.execute(links.select().where(links.c.epoch == phone.epoch)).mappings().one()
        return (row["grant_id"], row["epoch"], store.active_device()["id"], values(store))

    before = retained()
    assert before[:2] == (grant, phone.epoch) and before[2] and before[3]
    if failure == "missing-credentials":
        import asyncio
        from core.scheduled_tasks import ScheduledTaskService, _LINK_OWNER_JOB
        from storage import device_legacy_notice
        from unittest.mock import Mock

        import os
        import main as service
        from vibe import device_cutover_handoff as handoff

        # Keep the actual start that staged this controller alive through both ticks.
        assert not runtime.current_process_owns_service_instance()
        request.addfinalizer(lambda: runtime.release_service_instance_lock() if runtime.current_process_owns_service_instance() else None)
        with monkeypatch.context() as census:
            census.setattr(handoff.processes.psutil, 'pids', lambda: [os.getpid()])
            with service._shipping_preparation() as prepare:
                prepare(config)
        assert prepare.device_storage.state == 'ready' and prepare.device_staged_generation
        runtime.mark_service_instance_started()
        scheduler = ScheduledTaskService(controller=SimpleNamespace(device_staged_generation=prepare.device_staged_generation))
        scheduler._mobile_dirty = True
        asyncio.run(scheduler._reconcile_mobile_jobs())
        sweep = scheduler.scheduler.get_job(_LINK_OWNER_JOB)
        assert sweep is not None
    original = permissions._get_current_permissions

    def unavailable(cfg):
        if failure == "permissions-unavailable":
            raise permissions.PermissionsError("issuer returned no owner answer")
        if failure == "cached-projection":
            return SimpleNamespace(source="cache")
        result = original(cfg)
        if failure == "no-owner":
            return SimpleNamespace(source="live", projection={**result.projection, "access": {"owner": None}})
        return SimpleNamespace(source="live", projection={**result.projection, "instance": {"id": "inst_other"}})

    with monkeypatch.context() as m:
        if failure == "missing-credentials":
            m.setattr(config.remote_access.vibe_cloud, "instance_secret", "")
            config.save()
        else:
            m.setattr(permissions, "_get_current_permissions", unavailable)
        with pytest.raises(MobileError, match="instance_eligibility_unavailable"):
            mobile_health.live_owner()
        # A completely unpaired configuration is refused even before the channel consults the issuer.
        code, status = ("instance_not_eligible", 403) if failure == "missing-credentials" else ("instance_eligibility_unavailable", 503)
        with pytest.raises(MobileError, match=code) as refused:
            upload_days(phone, ctx, grant, upload_payload(seq=3, names=["steps"]))
        assert refused.value.status == status
        if failure != 'missing-credentials':
            runtime.acquire_service_instance_lock()
        try:
            if failure == "missing-credentials":
                # The ON scheduler runs a link-only sweep, not the bare private Health maintenance pass.
                # Exercise a callback already scheduled when the secret vanished, then the next tick.
                asyncio.run(sweep.func())
                retry = Mock(wraps=device_legacy_notice.retry_pending)
                m.setattr(device_legacy_notice, "retry_pending", retry)
                scheduler._device_notice_retry_after = 0
                scheduler._mobile_dirty = True
                asyncio.run(scheduler._reconcile_mobile_jobs())
                retry.assert_called_once_with()
                assert scheduler.scheduler.get_job(_LINK_OWNER_JOB) is None
                with devices._preflight_read() as reg:
                    assert reg.exec_driver_sql("SELECT id FROM messages WHERE source='device_update'").first() is None
                with store.transaction(read_only=True) as private:
                    assert private.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='channel_legacy_notices'").fetchone() is None
            else:
                assert mobile_health.maintenance_pass(None, check_eligibility=True, open_source=ctx.open_source) is False
        finally:
            runtime.release_service_instance_lock()
        assert retained() == before
    if failure == "missing-credentials":
        config.save()  # Restore the exact original pairing, not a new grant.
    upload_days(phone, ctx, grant, upload_payload(seq=3, names=["steps"]))


def test_mobile_health_cannot_enter_general_data_query(paired_store, tmp_path):
    """Separate file ownership, not a table filter, protects generic exports."""
    from storage.pagination import PageRequest
    from storage.read_only_query import ReadOnlyQueryError, run_read_only_query
    paired, _ = pair_device(paired_store)
    paired_store.upload(device_for(paired_store, paired), upload_payload())
    general = tmp_path / "general.sqlite3"
    with sqlite3.connect(general) as conn:
        conn.execute("CREATE TABLE ordinary(id TEXT)")
        conn.execute("INSERT INTO ordinary VALUES('safe')")
    result = run_read_only_query("SELECT * FROM ordinary", db_path=general, page_request=PageRequest())
    assert "987654321" not in json.dumps(result.rows)
    with pytest.raises(ReadOnlyQueryError):
        run_read_only_query("SELECT * FROM health_days", db_path=general, page_request=PageRequest())
    with pytest.raises(ReadOnlyQueryError):
        run_read_only_query(f"ATTACH DATABASE '{paired_store.path}' AS mobile", db_path=general, page_request=PageRequest())
    with paired_store.transaction() as conn:
        assert "987654321" not in json.dumps([dict(row) for row in conn.execute("SELECT * FROM accesses")])


@pytest.mark.parametrize("invalid", [None, True, 12, [], {}, ["internal"]])
def test_untrusted_status_shapes_fail_with_fixed_codes(invalid):
    """All malformed JSON statuses fail at validation, without formatting values."""
    upload = upload_payload()
    upload["items"] = []
    upload["failures"] = [{"metric": "steps", "at": upload["computed_at"], "code": invalid}]
    with pytest.raises(MobileError, match="invalid_payload"):
        validate_upload(upload, allowed_metrics=["steps", "sleep"])
    for payload in (
        {"claim_token": "token", "outcome": invalid},
        {"claim_token": "token", "outcome": "failed", "error": {"code": invalid}},
    ):
        with pytest.raises(MobileError, match="invalid_payload"):
            validate_result(payload, ["steps"])


def test_metadata_exposes_only_allowlisted_failure_status(channel_owner, monkeypatch):
    from tests.fixtures.device_serving_origin import paired_http_client
    from tests.test_device_native_health_delivery import bearer, result
    from vibe.ui_device_channel_routes import RESULT_PATH

    phone, ctx, config, _ = channel_owner()
    rid = devices.create_request(ctx, "health.connect", {}, device=phone.device)["request"]["id"]
    claim = phone.claim(rid)
    receipt = {"outcome": "failed", "error": {"code": "user_declined"}}
    with paired_http_client(monkeypatch, config) as client:
        reply = client.post(RESULT_PATH, headers=bearer(phone), json=result(claim, receipt))
        assert reply.status_code == 200 and reply.json() == {"state": "declined", "device_channel": 1}
    shown = devices.show_request(ctx, rid)["request"]
    assert (shown["state"], shown["reason"]) == ("declined", "user_declined")
    encoded = json.dumps(shown)
    for secret in (phone.token, claim["lease_token"], config.remote_access.vibe_cloud.instance_secret):
        assert secret not in encoded
    assert not {"receipt", "result", "lease_token", "credential"} & shown.keys()


def test_remote_device_bearer_cannot_acquire_browser_owner_authority(channel_owner, monkeypatch):
    from tests.fixtures.device_serving_origin import paired_http_client
    from tests.test_device_health_service import connect
    from tests.test_device_native_health_delivery import bearer
    from vibe import ui_device_channel_routes as routes

    phone, ctx, config, _ = channel_owner()
    grant = connect(phone, ctx, ["steps"])
    auth = bearer(phone)
    body = dict(upload_payload(seq=2, names=["steps"]), stream="recent", grant_id=grant)
    with paired_http_client(monkeypatch, config) as native:
        uploaded = native.put(routes.DAYS_PATH, json=body, headers=auth)
        assert uploaded.status_code == 200 and uploaded.json()["accepted_seq"] == 2
        assert "set-cookie" not in uploaded.headers
    browser = ui_server.app.test_client()
    remote = {"base_url": "https://alex.avibe.bot", "environ_base": {"REMOTE_ADDR": "203.0.113.10"}}
    assert browser.get("/api/permissions", headers=auth, **remote).status_code == 401
    assert browser.post(routes.SIGNED_LINK_PATH, json={}, headers=auth, **remote).status_code == 401
    refused = browser.post(routes.CLAIM_PATH, json={"wait_seconds": 0, "exclude": [], "allow_create": True},
                           headers={**auth, "Host": "unrelated.example.test"}, **remote)
    assert refused.status_code == 503


def test_private_storage_rejects_linked_files_and_directories(tmp_path):
    target = tmp_path / "ordinary.sqlite3"
    target.write_bytes(b"ordinary")
    private = tmp_path / "private"
    private.mkdir()
    (private / "mobile.sqlite3").symlink_to(target)
    with pytest.raises(MobileError, match="private_storage_unavailable"):
        MobileStore(private / "mobile.sqlite3")
    assert target.read_bytes() == b"ordinary"
    alias = tmp_path / "private-alias"
    alias.symlink_to(private, target_is_directory=True)
    with pytest.raises(MobileError, match="private_storage_unavailable"):
        MobileStore(alias / "other.sqlite3")


def test_private_storage_without_descriptor_chmod_still_rejects_links(tmp_path, monkeypatch, paired_store):
    from storage.device_cutover import CutoverNotReady

    monkeypatch.delattr(os, "fchmod", raising=False)
    monkeypatch.delattr(os, "O_NOFOLLOW", raising=False)
    source = paired_store.source
    store = source.existing_store()
    assert store.path.stat().st_mode & 0o777 == 0o600
    assert store.path.parent.stat().st_mode & 0o777 == 0o700
    ordinary = tmp_path / "ordinary.db"
    ordinary.write_bytes(b"synthetic")
    store.path.rename(store.path.with_suffix('.saved'))
    store.path.symlink_to(ordinary)
    with pytest.raises(CutoverNotReady):
        source.existing_store()
    assert ordinary.read_bytes() == b"synthetic"


def test_relative_cli_windows_use_phone_calendar_and_freshness_uses_instants(channel_owner):
    from tests.test_device_health_service import connect

    phone, ctx, _, _ = channel_owner()
    grant = connect(phone, ctx, ["steps"])
    payload = upload_payload(seq=2, names=["steps"], day="2026-11-17")
    payload["window"]["to"] = "2026-11-18"
    earlier = {**payload["items"][0], "queried_at": "2026-11-18T01:00:00+08:00"}
    later = {**earlier, "day": "2026-11-18", "queried_at": "2026-11-17T23:00:00+00:00"}
    payload["items"] = [earlier, later]
    upload_days(phone, ctx, grant, payload)
    data = devices.health_read(ctx, ["steps"], start="2026-11-17", end="2026-11-18")
    assert data["metrics"]["steps"]["freshness"]["queried_at"] == earlier["queried_at"]


def test_browser_file_media_and_show_surfaces_cannot_export_mobile_storage(paired_store, tmp_path):
    """The private-tree invariant holds across file aliases and parent copies."""
    from urllib.parse import quote
    from core import file_browser_service as files
    from core.mobile_storage_boundary import is_mobile_private_path
    from storage import media_service
    from storage.db import get_cached_sqlite_engine

    store = paired_store
    paired, _ = pair_device(store)
    store.upload(device_for(store, paired), upload_payload())
    client = ui_server.app.test_client()
    alias = tmp_path / "alias.db"
    alias.symlink_to(store.path)
    folder_alias = tmp_path / "alias-dir"
    folder_alias.symlink_to(store.path.parent, target_is_directory=True)
    ordinary = tmp_path / "ordinary.txt"
    ordinary.write_text("ordinary file")
    variants = (
        str(store.path), str(alias), str(folder_alias / store.path.name),
        str(store.path.parent / ".." / "mobile" / store.path.name),
        str(store.path).upper(), str(store.path) + "/",
        str(store.path).replace("mobile", "%6dobile"),
    )
    for path in variants:
        assert is_mobile_private_path(path)
        response = client.get("/api/files/content?path=" + quote(path, safe=""))
        assert response.status_code == 403
        assert "987654321" not in response.text
        with pytest.raises(files.FileBrowserError, match="Permission denied"):
            files.copy_path(path, str(tmp_path / "exported.db"))
    assert client.get("/api/files/content?path=" + quote(str(ordinary), safe="")).text == "ordinary file"
    for operation in (
        lambda: files.copy_path(str(store.path.parent.parent), str(tmp_path / "exported-state")),
        lambda: files.move_path(str(store.path.parent.parent), str(tmp_path / "moved-state")),
        lambda: files.rename_path(str(store.path.parent.parent), "renamed-state"),
        lambda: files.delete_path(str(store.path.parent.parent), recursive=True),
    ):
        with pytest.raises(files.FileBrowserError, match="Permission denied"):
            operation()
    assert not (tmp_path / "exported-state").exists()
    assert files.search(str(store.path.parent.parent), "987654321")["results"] == []
    with get_cached_sqlite_engine().begin() as conn:
        with pytest.raises(ValueError, match="Private mobile storage"):
            media_service.register(conn, scope_id=None, session_id=None, kind="file",
                                   source="test", local_path=str(store.path))
    page = tmp_path / "page"
    page.mkdir()
    (page / "private.db").symlink_to(store.path)
    from config import paths
    show_page = paths.get_show_page_dir("ses_fake")
    show_page.mkdir(parents=True, exist_ok=True)
    (show_page / "private.db").symlink_to(store.path)
    for path in (f"@fs{store.path}", "private.db"):
        assert ui_server._is_show_page_runtime_denied_path(path, session_id="ses_fake")
    response = ui_server._show_page_file_response(page, "private.db")
    assert response.status_code == 404


def test_private_identity_covers_hard_links_and_literal_percent_roots(tmp_path, monkeypatch):
    from contextlib import contextmanager
    from config import paths
    from core import file_browser_service as files
    from core.mobile_storage_boundary import MobileStorageBoundary
    private = tmp_path / "home%41" / "state" / "mobile"
    private.mkdir(parents=True)
    secret = private / "synthetic.txt"
    secret.write_text("synthetic health value")
    alias = tmp_path / "ordinary-name.txt"
    os.link(secret, alias)
    monkeypatch.setattr(paths, "get_state_dir", lambda: private.parent)
    original_scandir = os.scandir
    @contextmanager
    def zero_identity_entries(path):
        with original_scandir(path) as entries:
            # Windows DirEntry identities are zero, unlike os.stat(path).
            yield (SimpleNamespace(path=entry.path, stat=lambda **_kwargs: os.stat_result((0,) * 10))
                   for entry in entries)
    def windows_directory_entries(path):
        if not isinstance(path, int) and os.path.realpath(path) == os.path.realpath(private):
            return zero_identity_entries(path)
        return original_scandir(path)
    monkeypatch.setattr(os, "scandir", windows_directory_entries)
    boundary = MobileStorageBoundary()
    assert boundary.is_private_path(secret)
    assert boundary.is_private_path(alias)
    assert boundary.is_private_path(private / "new-directory" / "new-file")
    assert boundary.is_private_path(private.parent, include_ancestors=True)
    with pytest.raises(files.FileBrowserError, match="Permission denied"):
        files.file_content(str(alias))
    listing = files.list_directory(str(tmp_path), show_hidden=True)
    assert "ordinary-name.txt" not in {entry["name"] for entry in listing["entries"]}
    ordinary = tmp_path / "ordinary.txt"
    ordinary.write_text("ordinary")
    assert not boundary.is_private_path(ordinary)
    assert files.file_content(str(ordinary)).data == b"ordinary"


_DEVFS_ALIAS_SKIP_REASON = "This filesystem has no case-insensitive devfs alias"


def _devfs_spelling_params():
    return [
        pytest.param(
            spelling,
            marks=pytest.mark.skipif(
                os.name == "posix" and not Path(f"/{spelling}/fd").exists(),
                reason=_DEVFS_ALIAS_SKIP_REASON,
            ),
        )
        for spelling in ("dev", "DEV", "Dev")
    ]


@pytest.mark.skipif(os.name != "posix", reason="POSIX descriptor aliases")
@pytest.mark.parametrize("spelling", _devfs_spelling_params())
@pytest.mark.parametrize("surface", ["file", "register", "media", "show", "runtime", "metadata"])
@pytest.mark.parametrize("alias_kind", ["fd", "symlink"])
def test_fd_aliases_cannot_publish_private_bytes(
    paired_store, tmp_path, surface, alias_kind, spelling,
):
    """All path consumers refuse descriptor aliases, including previously minted media."""
    from urllib.parse import quote
    from core import file_browser_service as files
    from storage import media_service
    from storage.db import get_cached_sqlite_engine
    from storage.models import media_objects

    secret = paired_store.path.parent / "synthetic.txt"
    secret.write_text("synthetic-private-marker")
    ordinary = tmp_path / "ordinary.txt"
    ordinary.write_text("ordinary")
    client = ui_server.app.test_client()
    if surface in {"register", "media"}:
        from storage.importer import ensure_sqlite_state

        ensure_sqlite_state()
    with secret.open("rb") as handle:
        alias = Path(f"/{spelling}/fd/{handle.fileno()}")
        if not alias.parent.exists():
            pytest.skip(_DEVFS_ALIAS_SKIP_REASON)
        if alias_kind == "symlink":
            link = tmp_path / "descriptor-alias.txt"
            link.symlink_to(alias)
            alias = link
        if surface == "file":
            response = client.get("/api/files/content?path=" + quote(str(alias), safe=""))
            assert response.status_code == 403
            assert "synthetic-private-marker" not in response.text
        elif surface == "register":
            with get_cached_sqlite_engine().begin() as conn:
                with pytest.raises(ValueError, match="Private mobile storage"):
                    media_service.register(conn, scope_id=None, session_id=None, kind="file",
                                           source="test", local_path=str(alias))
        elif surface == "media":
            with get_cached_sqlite_engine().begin() as conn:
                token = media_service.register(conn, scope_id=None, session_id=None, kind="file",
                                               source="test", local_path=str(ordinary))
                # A token minted before the new guard must not retain the old capability.
                conn.execute(media_objects.update().where(media_objects.c.token == token).values(
                    local_path=str(alias),
                ))
            response = client.get(f"/api/media/{token}")
            assert response.status_code == 404
            assert "synthetic-private-marker" not in response.text
        elif surface == "show":
            with ui_server.app.test_request_context("/"):
                response = ui_server._show_page_file_response(Path("/"), str(alias).lstrip("/"))
                assert response.status_code == 404
        elif surface == "metadata":
            with pytest.raises(files.FileBrowserError) as failure:
                files.metadata(str(alias))
            assert failure.value.status_code == 403
        else:
            assert ui_server._is_show_page_runtime_denied_path(f"@fs{alias}", session_id="ses_fake")
    assert files.file_content(str(ordinary)).data == b"ordinary"


@pytest.mark.skipif(os.name != "posix", reason="POSIX descriptor aliases")
@pytest.mark.parametrize("spelling", _devfs_spelling_params())
@pytest.mark.parametrize("operation", ["search", "replace"])
@pytest.mark.parametrize("via_symlink", [False, True])
def test_descriptor_text_operations_refuse_the_namespace(
    paired_store, tmp_path, spelling, operation, via_symlink,
):
    from core import file_browser_service as files

    root = Path(f"/{spelling}/fd")
    if not root.exists():
        pytest.skip(_DEVFS_ALIAS_SKIP_REASON)
    if via_symlink:
        alias = tmp_path / "descriptor-root"
        alias.symlink_to(root, target_is_directory=True)
        root = alias
    secret = paired_store.path.parent / "synthetic.txt"
    secret.write_text("synthetic-private-marker")
    with secret.open("rb"):
        with pytest.raises(files.FileBrowserError) as failure:
            if operation == "search":
                files.search(str(root), "synthetic-private-marker")
            else:
                # No match even on the old implementation: this probe must not
                # attempt a write into devfs before establishing the boundary.
                files.replace(str(root), "absent-test-query", "replacement")
        assert failure.value.status_code == 403
    assert secret.read_text() == "synthetic-private-marker"


@pytest.mark.parametrize("lossy", [False, True])
@pytest.mark.parametrize("replacement_time", ["before_open", "after_open"])
def test_search_reader_checks_and_consumes_the_same_open_object(
    paired_store, tmp_path, monkeypatch, lossy, replacement_time,
):
    from core import file_browser_service as files

    secret = paired_store.path.parent / "synthetic.txt"
    secret.write_text("synthetic-private-marker")
    ordinary = tmp_path / "ordinary.txt"
    ordinary.write_text("ordinary")
    original_open = open
    opened = []

    def substitute_at_open(path, *args, **kwargs):
        if Path(path) != ordinary:
            return original_open(path, *args, **kwargs)
        opened.append(path)
        if replacement_time == "before_open":
            return original_open(secret, *args, **kwargs)
        handle = original_open(path, *args, **kwargs)
        ordinary.unlink()
        ordinary.symlink_to(secret)
        return handle

    monkeypatch.setattr(files, "open", substitute_at_open, raising=False)
    text, mtime = files._read_file_text(ordinary, lossy=lossy)
    assert text == (None if replacement_time == "before_open" else "ordinary")
    assert (mtime is None) == (replacement_time == "before_open")
    assert len(opened) == 1


@pytest.mark.parametrize("operation", ["search", "replace"])
def test_text_consumers_skip_private_objects_substituted_at_open(
    paired_store, tmp_path, monkeypatch, operation,
):
    from core import file_browser_service as files

    secret = paired_store.path.parent / "synthetic.txt"
    secret.write_text("synthetic-private-marker")
    ordinary = tmp_path / "ordinary.txt"
    ordinary.write_text("ordinary")
    original_open = open

    def substitute_at_open(path, *args, **kwargs):
        return original_open(secret if Path(path) == ordinary else path, *args, **kwargs)

    monkeypatch.setattr(files, "open", substitute_at_open, raising=False)
    if operation == "search":
        result = files.search(str(tmp_path), "synthetic-private-marker")
        assert result["total_matches"] == 0
    else:
        result = files.replace(str(tmp_path), "synthetic-private-marker", "replacement")
        assert result["files_changed"] == 0 and result["undo_token"] is None
    assert ordinary.read_text() == "ordinary"
    assert secret.read_text() == "synthetic-private-marker"


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="POSIX named pipes")
def test_search_reader_keeps_the_early_nonregular_file_screen(tmp_path, monkeypatch):
    from core import file_browser_service as files

    fifo = tmp_path / "ordinary.fifo"
    os.mkfifo(fifo)
    monkeypatch.setattr(files, "open", lambda *_a, **_kw: pytest.fail("A FIFO must not be opened"), raising=False)
    assert files._read_file_text(fifo, lossy=True) == (None, None)


@pytest.mark.parametrize("kind", ["file", "directory", "symlink"])
def test_cross_device_move_preserves_source_timestamps(tmp_path, monkeypatch, kind):
    from core import file_browser_service as files

    source = tmp_path / "source"
    if kind == "directory":
        (source / "nested").mkdir(parents=True)
        (source / "nested" / "file.txt").write_bytes(b"ordinary")
    elif kind == "symlink":
        if os.utime not in os.supports_follow_symlinks:
            pytest.skip("Symlink timestamps are not supported")
        ordinary = tmp_path / "ordinary.txt"
        ordinary.write_bytes(b"ordinary")
        source.symlink_to(ordinary)
    else:
        source.write_bytes(b"ordinary")
    entries = [source, *source.rglob("*")] if kind == "directory" else [source]
    expected = {}
    for entry in entries:
        os.utime(entry, ns=(1_900_000_000_123456789, 1_600_000_000_987654321), follow_symlinks=False)
        info = entry.lstat()
        expected[entry.relative_to(source)] = (info.st_atime_ns, info.st_mtime_ns)
    destination = tmp_path / "destination"
    original_rename = files._os_rename_noreplace

    def cross_device(src, dst):
        if Path(src) == source:
            raise OSError(errno.EXDEV, "Synthetic cross-device move")
        return original_rename(src, dst)

    monkeypatch.setattr(files, "_os_rename_noreplace", cross_device)
    assert files.move_path(str(source), str(destination))["ok"]
    assert not source.exists() and not source.is_symlink()
    for relative, timestamps in expected.items():
        info = (destination / relative).lstat()
        assert (info.st_atime_ns, info.st_mtime_ns) == timestamps


@pytest.mark.skipif(not hasattr(os, "setxattr"), reason="Extended attributes are not supported")
def test_cross_device_move_preserves_extended_attributes(tmp_path, monkeypatch):
    from core import file_browser_service as files

    source = tmp_path / "source"
    source.write_bytes(b"ordinary")
    try:
        os.setxattr(source, "user.avibe-synthetic", b"synthetic metadata")
    except OSError as error:
        if error.errno not in {errno.ENOTSUP, errno.EOPNOTSUPP}:
            raise
        pytest.skip("This filesystem has no extended attributes")
    destination = tmp_path / "destination"
    original_rename = files._os_rename_noreplace

    def cross_device(src, dst):
        if Path(src) == source:
            raise OSError(errno.EXDEV, "Synthetic cross-device move")
        return original_rename(src, dst)

    monkeypatch.setattr(files, "_os_rename_noreplace", cross_device)
    assert files.move_path(str(source), str(destination))["ok"]
    assert os.getxattr(destination, "user.avibe-synthetic") == b"synthetic metadata"


def test_cross_device_metadata_failure_keeps_source_and_discards_stage(tmp_path, monkeypatch):
    from core import file_browser_service as files

    source = tmp_path / "source"
    source.write_bytes(b"ordinary")
    destination = tmp_path / "destination"
    original_rename = files._os_rename_noreplace

    def cross_device(src, dst):
        if Path(src) == source:
            raise OSError(errno.EXDEV, "Synthetic cross-device move")
        return original_rename(src, dst)

    def metadata_failure(*args, **kwargs):
        raise PermissionError(errno.EACCES, "Synthetic metadata failure")

    monkeypatch.setattr(files, "_os_rename_noreplace", cross_device)
    monkeypatch.setattr(files.shutil, "copystat", metadata_failure)
    with pytest.raises(files.FileBrowserError, match="Synthetic metadata failure") as failure:
        files.move_path(str(source), str(destination))
    assert failure.value.code == "fs_error"
    assert source.read_bytes() == b"ordinary"
    assert not destination.exists()
    assert not list(tmp_path.glob(f"{files._COPY_TEMP_PREFIX}*"))


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Requires real Linux procfs")
@pytest.mark.parametrize("namespace", ["fd", "map_files"])
def test_linux_proc_descriptor_namespaces_are_denied_before_output(tmp_path, namespace):
    """Use actual procfs links; an ordinary target must not erase namespace policy."""
    import mmap
    from core import file_browser_service as files
    from core.mobile_storage_boundary import MobileStorageBoundary

    ordinary = tmp_path / "mapped.txt"
    ordinary.write_bytes(b"ordinary mapped bytes")
    with ordinary.open("rb") as handle, mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ):
        if namespace == "fd":
            alias = Path(f"/proc/self/fd/{handle.fileno()}")
        else:
            alias = next(
                path for path in Path("/proc/self/map_files").iterdir()
                if os.readlink(path) == str(ordinary)
            )
        assert alias.is_symlink() and os.readlink(alias) == str(ordinary)
        assert MobileStorageBoundary().is_private_path(alias)
        with pytest.raises(files.FileBrowserError) as failure:
            files.file_content(str(alias))
        assert failure.value.status_code == 403
    assert files.file_content(str(ordinary)).data == b"ordinary mapped bytes"


@pytest.mark.parametrize("replacement_time", ["before_open", "after_open"])
def test_file_content_validates_and_consumes_the_same_open_object(
    paired_store, tmp_path, monkeypatch, replacement_time,
):
    """A private object substituted at open is denied; a later path swap is never reopened."""
    from core import file_browser_service as files

    secret = paired_store.path.parent / "synthetic.txt"
    secret.write_bytes(b"synthetic-private-marker")
    ordinary = tmp_path / "ordinary.txt"
    ordinary.write_bytes(b"ordinary")
    original_open = os.open
    opened = []

    def swap_at_open(path, flags, *args, **kwargs):
        if Path(path) != ordinary:
            return original_open(path, flags, *args, **kwargs)
        opened.append(path)
        if replacement_time == "before_open":
            return original_open(secret, flags, *args, **kwargs)
        fd = original_open(path, flags, *args, **kwargs)
        ordinary.unlink()
        ordinary.symlink_to(secret)
        return fd

    monkeypatch.setattr(os, "open", swap_at_open)
    if replacement_time == "before_open":
        with pytest.raises(files.FileBrowserError) as failure:
            files.file_content(str(ordinary))
        assert failure.value.status_code == 403
    else:
        assert files.file_content(str(ordinary)).data == b"ordinary"
    assert len(opened) == 1


def test_copy_rejects_private_object_substituted_at_open_before_creating_output(paired_store, tmp_path, monkeypatch):
    from core import file_browser_service as files

    secret = paired_store.path.parent / "synthetic.txt"
    secret.write_bytes(b"synthetic-private-marker")
    ordinary = tmp_path / "ordinary.txt"
    ordinary.write_bytes(b"ordinary")
    destination = tmp_path / "export.txt"
    original_open = os.open

    def substitute_private_object(path, flags, *args, **kwargs):
        return original_open(secret if Path(path) == ordinary else path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", substitute_private_object)
    with pytest.raises(files.FileBrowserError) as failure:
        files.copy_path(str(ordinary), str(destination))
    assert failure.value.status_code == 403
    assert not destination.exists()
    assert not list(tmp_path.glob(f"{files._COPY_TEMP_PREFIX}*"))
    assert ordinary.read_bytes() == b"ordinary"


@pytest.mark.parametrize("operation", ["copy", "exdev"])
def test_ordinary_large_directory_copy_and_cross_device_move_keep_working(tmp_path, monkeypatch, operation):
    from core import file_browser_service as files

    source = tmp_path / "ordinary-tree"
    for index in range(40):
        directory = source / str(index) / "nested"
        directory.mkdir(parents=True)
        for child in range(10):
            (directory / f"{child}.txt").write_bytes(b"ordinary")
    destination = tmp_path / "export"
    original_rename = files._os_rename_noreplace

    def cross_device(src, dst):
        if Path(src) == source:
            raise OSError(errno.EXDEV, "Synthetic cross-device move")
        return original_rename(src, dst)

    if operation == "exdev":
        monkeypatch.setattr(files, "_os_rename_noreplace", cross_device)
        # A move does not inherit the copy endpoint's optional size limit.
        monkeypatch.setenv(files._COPY_TOTAL_SIZE_CAP_ENV, "0")
    action = files.copy_path if operation == "copy" else files.move_path
    assert action(str(source), str(destination))["ok"]
    assert len(list(destination.rglob("*.txt"))) == 400
    assert all(path.read_bytes() == b"ordinary" for path in destination.rglob("*.txt"))
    assert source.exists() == (operation == "copy")
    assert not list(tmp_path.glob(f"{files._COPY_TEMP_PREFIX}*"))


@pytest.mark.parametrize("operation", ["copy", "exdev"])
@pytest.mark.parametrize("overwrite", [False, True])
@pytest.mark.parametrize("link_kind", ["hardlink", "symlink-file", "symlink-directory"])
def test_recursive_export_refuses_private_descendants_without_publishing_or_removing_source(
    paired_store, tmp_path, monkeypatch, operation, overwrite, link_kind,
):
    """Even small deeply nested aliases cannot be laundered into a new public inode."""
    from core import file_browser_service as files

    secret = paired_store.path.parent / "synthetic.txt"
    secret.write_bytes(b"synthetic-private-marker")
    source = tmp_path / "public"
    nested = source / "one" / "two"
    nested.mkdir(parents=True)
    (source / "ordinary.txt").write_bytes(b"ordinary")
    alias = nested / "private-alias"
    if link_kind == "hardlink":
        os.link(secret, alias)
    else:
        target = secret if link_kind == "symlink-file" else secret.parent
        alias.symlink_to(target, target_is_directory=link_kind == "symlink-directory")
    destination = tmp_path / "export"
    if overwrite:
        destination.mkdir()
        (destination / "original.txt").write_bytes(b"original")
    monkeypatch.setenv(files._COPY_TOTAL_SIZE_CAP_ENV, "1024")
    original_rename = files._os_rename_noreplace

    def cross_device(src, dst):
        if Path(src) == source:
            raise OSError(errno.EXDEV, "Synthetic cross-device move")
        return original_rename(src, dst)

    if operation == "exdev":
        monkeypatch.setattr(files, "_os_rename_noreplace", cross_device)
    action = files.copy_path if operation == "copy" else files.move_path
    with pytest.raises(files.FileBrowserError) as failure:
        action(str(source), str(destination), overwrite=overwrite)
    assert failure.value.status_code == 403
    assert secret.read_bytes() == b"synthetic-private-marker"
    assert source.is_dir() and alias.exists()
    assert (source / "ordinary.txt").read_bytes() == b"ordinary"
    if overwrite:
        assert [entry.name for entry in destination.iterdir()] == ["original.txt"]
        assert (destination / "original.txt").read_bytes() == b"original"
    else:
        assert not destination.exists()
    assert not list(tmp_path.glob(f"{files._COPY_TEMP_PREFIX}*"))
    assert not list(tmp_path.glob(".avibe-overwrite-*"))


@pytest.mark.parametrize("operation", ["copy", "exdev"])
def test_copy_checks_again_after_measurement_and_discards_partial_stage(
    paired_store, tmp_path, monkeypatch, operation,
):
    """A measured tree is not authority to consume subsequently replaced descendants."""
    from core import file_browser_service as files

    secret = paired_store.path.parent / "synthetic.txt"
    secret.write_bytes(b"synthetic-private-marker")
    source = tmp_path / "public"
    source.mkdir()
    (source / "ordinary.txt").write_bytes(b"ordinary")
    destination = tmp_path / "export"
    destination.mkdir()
    (destination / "original.txt").write_bytes(b"original")
    source_identity = source.stat()
    measure_name = "_measure_copy_directory_fd" if os.name == "posix" else "_measure_copy_directory_path"
    original_measure = getattr(files, measure_name)
    added = []

    def inject_after_measurement(path, *args, **kwargs):
        size = original_measure(path, *args, **kwargs)
        info = os.fstat(path) if isinstance(path, int) else Path(path).stat()
        if os.path.samestat(info, source_identity) and not added:
            os.link(secret, source / "late-private.txt")
            added.append(True)
        return size

    monkeypatch.setattr(files, measure_name, inject_after_measurement)
    original_rename = files._os_rename_noreplace

    def cross_device(src, dst):
        if Path(src) == source:
            raise OSError(errno.EXDEV, "Synthetic cross-device move")
        return original_rename(src, dst)

    if operation == "exdev":
        monkeypatch.setattr(files, "_os_rename_noreplace", cross_device)
    action = files.copy_path if operation == "copy" else files.move_path
    with pytest.raises(files.FileBrowserError) as failure:
        action(str(source), str(destination), overwrite=True)
    assert failure.value.status_code == 403 and added
    assert (source / "ordinary.txt").read_bytes() == b"ordinary"
    assert (source / "late-private.txt").read_bytes() == secret.read_bytes()
    assert [entry.name for entry in destination.iterdir()] == ["original.txt"]
    assert not list(tmp_path.glob(f"{files._COPY_TEMP_PREFIX}*"))
    assert not list(tmp_path.glob(".avibe-overwrite-*"))


@pytest.mark.parametrize("error_number", [errno.EACCES, errno.EPERM])
def test_inaccessible_public_link_does_not_hide_other_listing_or_search_results(
    tmp_path, monkeypatch, error_number,
):
    """A target-specific failure refuses that entry, not the traversal's snapshot."""
    from core import file_browser_service as files
    from core.mobile_storage_boundary import MobileStorageBoundary

    public = tmp_path / "public"
    public.mkdir()
    restricted = tmp_path / "restricted"
    restricted.mkdir()
    (restricted / "unreadable.txt").write_text("unreadable")
    bad = public / "000-denied.txt"
    bad.symlink_to(restricted / "unreadable.txt")
    good = public / "public-match.txt"
    good.write_text("public sentinel")
    original_stat = os.stat

    def permission_denied(path, *args, **kwargs):
        # chmod alone cannot reproduce TCC/ACL errors on Windows or as root.
        if not isinstance(path, int) and Path(path).is_relative_to(restricted):
            raise PermissionError(error_number, "Synthetic protected location")
        return original_stat(path, *args, **kwargs)

    restricted.chmod(0)
    try:
        monkeypatch.setattr(os, "stat", permission_denied)
        boundary = MobileStorageBoundary()
        assert boundary.is_private_path(bad)
        assert not boundary.is_private_path(good)
        assert {entry["name"] for entry in files.list_directory(str(public))["entries"]} == {good.name}
        assert {hit["rel"] for hit in files.search_names(str(public), "match")["results"]} == {good.name}
        assert {hit["rel"] for hit in files.search(str(public), "sentinel")["results"]} == {good.name}
    finally:
        restricted.chmod(0o700)


@pytest.mark.parametrize("failure", ["root", "scan"])
def test_unverifiable_private_snapshot_refuses_every_later_entry(paired_store, tmp_path, monkeypatch, failure):
    from core.mobile_storage_boundary import MobileStorageBoundary

    first, second = tmp_path / "first.txt", tmp_path / "second.txt"
    first.write_text("ordinary")
    second.write_text("ordinary")
    original_stat, original_scandir = Path.stat, os.scandir
    broken = [True]

    def root_stat(path, *args, **kwargs):
        if broken[0] and not isinstance(path, int) and Path(path) == paired_store.path.parent:
            raise PermissionError(errno.EACCES, "Synthetic private root failure")
        return original_stat(path, *args, **kwargs)

    def private_scan(path):
        if broken[0] and Path(path) == paired_store.path.parent:
            raise PermissionError(errno.EACCES, "Synthetic private snapshot failure")
        return original_scandir(path)

    # Python 3.10's pathlib retains its original stat accessor. Inject the
    # filesystem refusal at Path.stat, the same boundary on both interpreters.
    monkeypatch.setattr(Path, "stat", root_stat if failure == "root" else original_stat)
    monkeypatch.setattr(os, "scandir", private_scan if failure == "scan" else original_scandir)
    boundary = MobileStorageBoundary()
    assert boundary.is_private_path(first)
    broken[0] = False
    assert boundary.is_private_path(second)


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS firmlink with an absent private root")
def test_absent_private_root_cannot_be_preplanted_through_a_firmlink(tmp_path, monkeypatch):
    from config import paths
    from core import file_browser_service as files
    from core.mobile_storage_boundary import MobileStorageBoundary

    state = tmp_path / "future-home" / "state"
    monkeypatch.setattr(paths, "get_state_dir", lambda: state)
    state.parent.mkdir(parents=True, exist_ok=True)
    alias_home = Path("/System/Volumes/Data" + os.path.realpath(state.parent))
    assert os.path.samefile(alias_home, state.parent)
    initial = MobileStorageBoundary()
    alias_missing_state = alias_home / state.name
    assert initial.is_private_path(alias_missing_state / "mobile" / "mobile.sqlite3")
    assert initial.is_private_path(alias_missing_state, include_ancestors=True)
    assert not initial.is_private_path(alias_home / "ordinary-neighbor")
    assert not state.exists()
    state.mkdir(parents=True, exist_ok=True)
    private = state / "mobile"
    assert not private.exists()
    canonical_state = Path(os.path.realpath(state))
    alias_state = Path("/System/Volumes/Data" + str(canonical_state))
    assert os.path.samefile(alias_state, state)
    alias = alias_state / private.name
    source = tmp_path / "synthetic-source"
    source.mkdir()
    with sqlite3.connect(source / "mobile.sqlite3") as conn:
        conn.execute("PRAGMA user_version=1")
        conn.execute("CREATE TABLE synthetic_fixture (id TEXT)")

    boundary = MobileStorageBoundary()
    assert boundary.is_private_path(alias)
    assert boundary.is_private_path(alias / "new-directory" / "new-file")
    assert boundary.is_private_path(alias_state, include_ancestors=True)
    assert not private.exists()  # Inspection must not create the root.
    for operation in (
        lambda: files.make_directory(str(alias)),
        lambda: files.copy_path(str(source), str(alias)),
        lambda: files.move_path(str(source), str(alias)),
        lambda: files.write_file(str(alias / "mobile.sqlite3"), "synthetic"),
    ):
        with pytest.raises(files.FileBrowserError, match="Permission denied"):
            operation()
        assert not private.exists() and source.exists()
    ordinary = alias_state / "ordinary-neighbor"
    assert not boundary.is_private_path(ordinary)
    files.make_directory(str(ordinary))
    files.write_file(str(ordinary / "ordinary.txt"), "ordinary")
    assert files.file_content(str(ordinary / "ordinary.txt")).data == b"ordinary"
    assert not private.exists()


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS filesystem identity aliases")
@pytest.mark.parametrize("kind", ["firmlink", "inode"])
def test_macos_identity_aliases_cannot_read_export_or_mutate_private_health(
    paired_store, tmp_path, kind,
):
    from urllib.parse import quote
    from core import file_browser_service as files
    from core.mobile_storage_boundary import is_mobile_private_path
    from storage import media_service
    from storage.db import get_cached_sqlite_engine

    paired, _ = pair_device(paired_store)
    paired_store.upload(device_for(paired_store, paired), upload_payload())
    client = ui_server.app.test_client()

    def alias(path):
        canonical = Path(os.path.realpath(path))
        if kind == "firmlink":
            result = Path("/System/Volumes/Data" + str(canonical))
        else:
            info = canonical.stat()
            result = Path(f"/.vol/{info.st_dev}/{info.st_ino}")
        assert result.exists() and os.path.samefile(canonical, result)
        return result

    db, directory, ancestor = alias(paired_store.path), alias(paired_store.path.parent), alias(paired_store.path.parent.parent)
    assert is_mobile_private_path(db)
    assert is_mobile_private_path(directory)
    assert is_mobile_private_path(ancestor, include_ancestors=True)
    response = client.get("/api/files/content?path=" + quote(str(db), safe=""))
    assert response.status_code == 403 and "987654321" not in response.text
    for operation in (
        lambda: files.list_directory(str(directory), show_hidden=True),
        lambda: files.copy_path(str(db), str(tmp_path / "exported.db")),
        lambda: files.copy_path(str(ancestor), str(tmp_path / "exported-state")),
        lambda: files.move_path(str(directory), str(tmp_path / "moved-mobile")),
        lambda: files.write_file(str(directory / "new.txt"), "synthetic"),
        lambda: files.write_file(str(db), "replacement"),
        lambda: files.delete_path(str(directory), recursive=True),
    ):
        with pytest.raises(files.FileBrowserError):
            operation()
    if kind == "firmlink":
        listing = files.list_directory(str(ancestor), show_hidden=True)
        assert "mobile" not in {entry["name"] for entry in listing["entries"]}
    with get_cached_sqlite_engine().begin() as conn:
        with pytest.raises(ValueError, match="Private mobile storage"):
            media_service.register(conn, scope_id=None, session_id=None, kind="file",
                                   source="test", local_path=str(db))
    assert ui_server._is_show_page_runtime_denied_path(f"@fs{db}", session_id="ses_fake")
    assert paired_store.path.exists() and not (tmp_path / "exported.db").exists()


def test_unknown_expired_and_used_pairing_codes_do_not_query_live_permissions(channel_owner, monkeypatch):
    import secrets
    from datetime import datetime
    from tests.test_device_channel_service import candidate

    phone, ctx, _, _ = channel_owner()
    def issue(challenge):
        return devices.issue_link(phone.viewer, phone.ctx.instance_id, {"challenge": challenge, "mode": "rotate"},
                                  open_source=ctx.open_source)

    # One genuine rotation, then its spent code; unknown and expired codes have the same preflight.
    replacement, challenge = candidate()
    spent = issue(challenge)["code"]

    def redeem(code, credential, prior):
        return devices.redeem_link({"code": code, "credential": credential}, prior, open_source=ctx.open_source)

    assert redeem(spent, replacement, phone.token)["link_epoch"] == phone.epoch
    unused, challenge = candidate()
    pending = issue(challenge)
    monkeypatch.setattr(devices, "live_owner", lambda *_: pytest.fail("unusable code queried live permissions"))
    for code in (secrets.token_urlsafe(32), spent):
        with pytest.raises(MobileError, match="device_unauthorized") as err:
            redeem(code, replacement, phone.token)
        assert err.value.status == 401
    monkeypatch.setattr(devices, "time", SimpleNamespace(time=lambda: datetime.fromisoformat(pending["expires_at"]).timestamp()))
    with pytest.raises(MobileError, match="device_unauthorized") as err:
        redeem(pending["code"], unused, replacement)
    assert err.value.status == 401


def test_replacement_keeps_days_no_longer_readable_on_phone(prepare_moved_device, monkeypatch):
    from tests.fixtures.device_owner_history import owner_phones, upload, read
    _, ctx, add = owner_phones(prepare_moved_device, monkeypatch)
    first, a = add('phone-a')
    # First recent upload at connect initializes the replacement's history cursor to today.
    day = (datetime.now(timezone.utc).date() - timedelta(days=1)).isoformat()
    receipt = upload(ctx, first, a, day, 71, 2)
    second, b = add('phone-b')
    ack = upload(ctx, second, b, day, None, 1, history=True)
    assert ack['history']['complete']
    item, = read(ctx, day, day)
    assert item['value'] == {'count': 71} and item['received_at'] == receipt['received_at']


def heart_manifest(names, **extra):
    return dict(contract=1, app_version="2", os_version="26", timezone="Asia/Shanghai",
                metrics=names, background_delivery=True, push_wake=False, **extra)


def test_heart_values_and_missing_rows_are_distinct(paired_store):
    values = {"heart_rate": {"min_bpm": 50, "average_bpm": 70.5, "max_bpm": 130},
              "resting_heart_rate": {"bpm": 55}, "hrv": {"sdnn_ms": 42.5}}
    paired, _ = pair_device(paired_store, names=list(values))
    device = device_for(paired_store, paired)
    payload = upload_payload(names=tuple(values))
    for row in payload["items"]:
        row["value"] = values[row["metric"]]
    paired_store.upload(device, payload)
    result = paired_store.read(list(values), "2026-11-17", "2026-11-18", caller="test")
    for name, value in values.items():
        assert result["metrics"][name]["items"][0]["availability"] == "not_synced"
        assert result["metrics"][name]["items"][1]["value"] == value
    payload["items"][0]["value"]["average_bpm"] = 140
    with pytest.raises(MobileError, match="invalid_payload"):
        validate_upload(payload, allowed_metrics=list(values))


@pytest.mark.parametrize("metric,value", [
    ("heart_rate", {"min_bpm": 70, "average_bpm": 50, "max_bpm": 80}),
    ("heart_rate", {"min_bpm": 50, "average_bpm": 70, "max_bpm": float("inf")}),
    ("resting_heart_rate", {"bpm": True}),
    ("resting_heart_rate", {"bpm": -1}),
    ("hrv", {"sdnn_ms": float("nan")}),
    ("hrv", {"sdnn_ms": 40, "sample_count": 2}),
])
def test_heart_values_reject_invalid_numbers_and_unknown_fields(metric, value):
    payload = upload_payload(names=(metric,))
    payload["items"][0]["value"] = value
    with pytest.raises(MobileError, match="invalid_payload"):
        validate_upload(payload, allowed_metrics=[metric])


def test_legacy_device_on_new_instance_keeps_four_metric_claims(channel_owner):
    from tests.test_device_health_service import connect

    phone, ctx, _, _ = channel_owner()
    connect(phone, ctx, list(LEGACY_METRICS))
    with pytest.raises(MobileError, match="confirmation_required"):
        devices.create_request(ctx, "health.refresh", {"metrics": ["hrv"]})
    metric = devices.health_read(ctx, ["hrv"], period="today")["metrics"]["hrv"]
    assert metric["confirmation_required"] is True
    assert metric["items"][0]["availability"] == "not_synced"

@pytest.mark.parametrize("average", [72.00000000000001, 71.99999999999999, 72.0005, 71.9995])
def test_heart_average_accepts_only_tiny_boundary_rounding(average):
    payload = upload_payload(names=("heart_rate",))
    payload["items"][0]["value"] = {"min_bpm": 72, "average_bpm": average, "max_bpm": 72}
    validate_upload(payload, allowed_metrics=["heart_rate"])


@pytest.mark.parametrize("value", [
    {"min_bpm": 72, "average_bpm": 72.01, "max_bpm": 72},
    {"min_bpm": 72, "average_bpm": 71.99, "max_bpm": 72},
    {"min_bpm": 72.0001, "average_bpm": 72, "max_bpm": 72},
])
def test_heart_rounding_tolerance_never_hides_invalid_ranges(value):
    payload = upload_payload(names=("heart_rate",))
    payload["items"][0]["value"] = value
    with pytest.raises(MobileError) as error:
        validate_upload(payload, allowed_metrics=["heart_rate"])
    assert (error.value.code, error.value.status) == ("invalid_payload", 422)


@pytest.mark.parametrize("raw_count,expected", [
    (4812.375, 4812),
    (4812.5, 4812),
    (4813.5, 4814),
    (4812.6, 4813),
    (-0.0, 0),
    (float(2**53 - 1), 2**53 - 1),
])
def test_steps_fractional_count_normalizes_to_whole_steps_on_upload(paired_store, raw_count, expected):
    paired, _ = pair_device(paired_store, names=["steps"])
    device = device_for(paired_store, paired)
    payload = upload_payload(seq=1, day="2026-11-18", names=("steps",))
    payload["items"][0]["value"] = {"count": raw_count}
    paired_store.upload(device, payload)
    result = paired_store.read(["steps"], "2026-11-18", "2026-11-18", caller="test")
    stored = result["metrics"]["steps"]["items"][0]["value"]["count"]
    assert stored == expected and type(stored) is int


@pytest.mark.parametrize("bad_count", [
    -0.5, -1, True, False, float("nan"), float("inf"), float("-inf"), float(2**53), "4812", None,
])
def test_steps_rejects_invalid_counts(bad_count):
    payload = upload_payload(names=("steps",))
    payload["items"][0]["value"] = {"count": bad_count}
    with pytest.raises(MobileError) as error:
        validate_upload(payload, allowed_metrics=["steps"])
    assert (error.value.code, error.value.status) == ("invalid_payload", 422)


def test_the_apps_real_shaped_upload_passes_the_contract_unchanged():
    """The App's own serialised upload for real-phone shapes (fractional sums,
    a midnight split, two sources, an empty and a very large day) is pinned to
    this file by `HealthDataReaderTests`; the contract accepts it as it is."""
    sent = json.loads((Path(__file__).parent / "fixtures" / "mobile_health_real_shaped_upload.json").read_text())
    assert sent["window"]["metrics"] == list(METRICS)
    assert validate_upload(json.loads(json.dumps(sent)), allowed_metrics=list(METRICS)) == sent
