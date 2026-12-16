"""Check the merged feed against its three actual ledgers, including a three-way tie."""

from datetime import datetime, timezone
import time

from sqlalchemy import select

from storage import device_activity as ledger, device_activity_feed as feed
from storage.db import get_cached_sqlite_engine
from storage.device_legacy_provider import catalog_store
from storage.models import (
    agent_sessions,
    device_activity_events as events,
    device_health_links as links,
    device_schedule_links as sl,
    remote_device_sessions as sessions,
    system_schedule_operations as ops,
)
from tests.fixtures.device_storage.released_health_days import seed_day
from tests.test_device_health_cleanup import pair_health_install
from tests.test_instance_device_registry import install  # noqa: F401
from tests.test_system_schedule_service import _create, _seed_schedule_session
from vibe.authorization import AuthorizationContext


def enrollment():
    with get_cached_sqlite_engine().connect() as conn:
        sid, mid, key = conn.execute(select(links.c.issuer_sid, links.c.mobile_id, links.c.device_id)).one()
        row = conn.execute(select(sessions).where(sessions.c.session_id == sid)).mappings().one()
    return (row['binding'], row['subject'], True, sid), mid, key, row['signed_in_at']


def test_scoped_page_title_label_and_retention(tmp_path, install, monkeypatch, prepare_moved_device):
    from config import paths
    from storage.migrations import run_migrations
    from tests.fixtures.registry_positions import PARENT, parent_writer_context

    def with_alarm():
        # Write before the seal, then restore the installed graph/model before the real move.
        with parent_writer_context(monkeypatch, tmp_path):
            run_migrations(paths.get_sqlite_state_path(), revision=PARENT)
            engine = get_cached_sqlite_engine()
            _seed_schedule_session(engine)
            _create()
            _, _, _, signed_in = enrollment()
            at = datetime.fromtimestamp(signed_in - 2, timezone.utc)
            with engine.begin() as conn:
                conn.execute(ops.update().where(ops.c.operation_id == 'wake-up').values(
                    created_at=at.isoformat(timespec='milliseconds').replace('+00:00', 'Z')))
        return install

    store = prepare_moved_device('clear-enrollment', configure=with_alarm).mobile_store()
    pair_health_install(install, monkeypatch)
    viewer, mid, key, signed_in = enrollment()
    stamp = signed_in - 2
    at = datetime.fromtimestamp(stamp, timezone.utc)
    engine = get_cached_sqlite_engine()
    identity = {'id': 'inst_123', 'owner': 'owner@test.invalid', 'owner_subject': 'owner'}
    excluded = stamp - ledger.RETENTION_SECONDS
    with engine.begin() as conn:
        conn.execute(
            sl.insert().values(
                operation_id="wake-up",
                registry_activity_id=37,
                registry_device=key,
                registry_subject="owner",
                registry_binding=viewer[0],
            )
        )
        conn.execute(links.update().where(links.c.mobile_id == mid).values(linked_at=at.isoformat()))
        for when in (stamp, excluded):
            ledger.record(conn, kind="remoteAccessOn", binding=viewer[0], subject="owner", device=key, now=when)
    with store.transaction() as mobile:
        mobile.execute(
            "INSERT INTO accesses(at,caller,session_id,operation,metrics,from_day,to_day,device_id) VALUES(?,?,?,?,?,?,?,?)",
            (at.isoformat(), "agent", "ses-schedule", "health.read", '["steps"]', "2026-01-01", "2026-01-01", mid),
        )
    owner = AuthorizationContext(instance_role="owner", subject="owner", is_remote=True)
    denied = AuthorizationContext(instance_role="viewer", subject="other", is_remote=True)
    loopback = (viewer[0], None, True, None)

    def page(v=viewer, ctx=owner, email=identity['owner'], cursor=None, size=100, health_scope=identity):
        with engine.connect() as conn:
            conn.exec_driver_sql('BEGIN')
            return feed.list_page(conn, v, ctx, identity['id'], email, limit=size, raw_cursor=cursor, device=key,
                                  paired_activity=True, health_identity=health_scope)

    rows = page()["items"]
    kinds = [r["kind"] for r in rows]
    assert kinds[-3:] == ["alarmCreated", "healthRead", "remoteAccessOn"]
    assert rows[-3]["label"] == "Wake up" and rows[-2]["task"] == "Schedule test"
    ids = []
    cursor = None
    while True:
        part = page(cursor=cursor, size=1)
        ids += [r["id"] for r in part["items"]]
        cursor = part["next_cursor"]
        if cursor is None:
            break
        assert page((viewer[0], "other", False, None), denied, None, cursor)["items"] == []
    assert ids == [r["id"] for r in rows] and len(ids) == len(set(ids))
    assert page(loopback, owner)["items"][-3]["label"] == "Wake up"
    assert page(loopback, owner)["items"][-2]["task"] == "Schedule test"
    other = dict(identity, owner='wrong@example.invalid', owner_subject='other')
    wrong = page(loopback, owner, other['owner'], health_scope=other)['items'][-2]
    assert wrong['kind'] == 'alarmCreated' and 'label' not in wrong
    hidden = page(viewer, denied)["items"]
    assert "label" not in hidden[-3] and "task" not in hidden[-2]
    with engine.begin() as conn:
        conn.execute(sl.update().where(sl.c.operation_id == "wake-up").values(registry_subject="other"))
    assert "label" not in page()["items"][-3]  # Owner reads Session, does not own the phone.
    with engine.begin() as conn:
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == "ses-schedule").values(status="archived"))
    assert "task" not in page()["items"][-2]
    ledger.prune(engine, stamp)
    with engine.connect() as conn:
        assert conn.scalar(select(events.c.id).where(events.c.at == excluded)) is None
        assert conn.scalar(select(events.c.id).where(events.c.at == stamp)) is not None


def test_seven_health_metrics_reach_catalog_and_hrv_only_activity(prepare_moved_device, tagged_device_seed):
    """Exercise the producers consumed by all three Devices wire adapters."""
    from core.mobile_health_contract import METRICS
    from storage import device_catalog

    store = prepare_moved_device('auth-personal-subject').mobile_store()
    viewer, mid, key, _ = enrollment()
    identity = {'id': 'inst_123', 'owner': 'owner@test.invalid', 'owner_subject': 'owner'}
    day = seed_day(tagged_device_seed('auth-personal-subject'))
    store.read(["hrv"], day, day, caller="synthetic-agent")
    engine = get_cached_sqlite_engine()
    owner = AuthorizationContext(instance_role="owner", subject="owner", is_remote=True)

    def snapshot(conn):
        with catalog_store(conn) as paired:
            return device_catalog.snapshot(conn, viewer, identity['id'], identity['owner'], int(time.time()),
                                           health_identity=identity, paired_store=paired)

    with engine.connect() as conn:
        conn.exec_driver_sql('BEGIN')
        rows, _, unlinked = snapshot(conn)
        function = next(f for f in rows[key]["functions"] if f["kind"] == "health")
        assert function["data"] == list(METRICS) and unlinked == []
        items = feed.list_page(conn, viewer, owner, identity["id"], identity["owner"],
                               device=key, limit=100, raw_cursor=None, paired_activity=True, health_identity=identity)["items"]
        assert next(item for item in items if item["kind"] == "healthRead")["data"] == ["hrv"]
    # Lose the registry association, not the Health pairing or its synced scope.
    with engine.begin() as conn:
        conn.execute(links.delete().where(links.c.mobile_id == mid))
        _, _, unlinked = snapshot(conn)
        assert unlinked[0]["data"] == list(METRICS)
