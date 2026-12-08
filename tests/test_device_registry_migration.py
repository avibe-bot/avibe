"""The registry is an additive successor to the Live Activity schema."""

import sqlite3

from alembic import command
import pytest

from storage import migrations, web_push_service
from storage.db import create_sqlite_engine
from storage.models import live_activity_trackings


@pytest.mark.no_sqlite_template
def test_account_signout_migration_keeps_older_session_and_adds_no_account_work(tmp_path):
    path = tmp_path / 'registry.sqlite'
    prev, head = '20261121_0095', '20261121_0096'
    migrations.run_migrations(path, revision=prev)
    with sqlite3.connect(path) as db:
        db.execute("INSERT INTO remote_device_sessions(session_id,binding,subject,email,login_role,device_id,identity_source,kind,"
                   "signed_in_at,last_active_at,cookie_exp,expires_at) VALUES ('old','binding','person','fixture','owner','device','session','browser',1,1,10,50)")
    migrations.run_migrations(path, revision=head)
    with sqlite3.connect(path) as db:
        assert db.execute('SELECT version_num FROM alembic_version').fetchone() == (head,)
        assert db.execute('SELECT session_id FROM remote_device_sessions').fetchall() == [('old',)]
        assert db.execute('SELECT count(*) FROM remote_account_refs').fetchone() == (0,)
        assert db.execute('SELECT count(*) FROM remote_account_revocations').fetchone() == (0,)
    command.downgrade(migrations.alembic_config(path), prev)
    with sqlite3.connect(path) as db:
        assert db.execute('SELECT session_id FROM remote_device_sessions').fetchall() == [('old',)]


@pytest.mark.no_sqlite_template
def test_device_functions_migration_round_trip_preserves_prior_operations(tmp_path):
    path = tmp_path / "state.sqlite"
    previous, current = "20261120_0094", "20261121_0095"
    migrations.run_migrations(path, revision=previous)
    original = ("op-old", 1, "session", "instance", "alarm", "fixture", "2030-01-01", "UTC", None, "2026-01-01", "2026-01-01")
    with sqlite3.connect(path) as db:
        db.execute("INSERT INTO system_schedule_operations VALUES (?,?,?,?,?,?,?,?,?,?,?)", original)
    migrations.run_migrations(path, revision=current)
    with sqlite3.connect(path) as db:
        assert db.execute('SELECT * FROM system_schedule_operations').fetchall() == [original]
        assert db.execute('SELECT count(*) FROM device_schedule_links').fetchone() == (0,)
        assert db.execute("SELECT COUNT(*) FROM device_activity_events").fetchone() == (0,)
    command.downgrade(migrations.alembic_config(path), previous)
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT * FROM system_schedule_operations").fetchall() == [original]
        assert db.execute("SELECT name FROM sqlite_master WHERE name='device_health_links'").fetchone() is None
    migrations.run_migrations(path, revision=current)


@pytest.mark.no_sqlite_template
def test_registry_upgrade_and_downgrade_preserve_live_activity_and_subscription(tmp_path):
    path = tmp_path / "state.sqlite"
    previous, registry = "20261120_0093", "20261120_0094"
    migrations.run_migrations(path, revision=previous)
    engine = create_sqlite_engine(path)
    with engine.begin() as conn:
        web_push_service.upsert_subscription(
            conn,
            user_key="remote:account",
            device_id="phone",
            payload={
                "endpoint": "https://example.invalid/apns/phone",
                "keys": {"p256dh": "fixture", "auth": "fixture"},
            },
        )
        conn.execute(
            live_activity_trackings.insert().values(
                activity_id="activity",
                owner_user_key="remote:account",
                session_id="session",
                turn_id="turn",
                push_registration_id="r" * 43,
                activity_token="ab" * 32,
                status="tracking",
                last_phase="working",
                last_timestamp=100,
                confirmed_at=100,
                requested_at=100,
                created_at=100,
                updated_at=100,
                started_at=100,
                expires_at=200,
            )
        )
    engine.dispose()

    def snapshot(expected_revision, has_registry):
        with sqlite3.connect(path) as db:
            assert db.execute("SELECT version_num FROM alembic_version").fetchall() == [(expected_revision,)]
            names = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            tables = {"remote_device_sessions", "remote_device_push_links", "remote_device_deadlines"}
            assert names & tables == (tables if has_registry else set())
            return (
                db.execute("SELECT * FROM live_activity_trackings").fetchall(),
                db.execute("SELECT * FROM web_push_subscriptions").fetchall(),
                db.execute("SELECT value_json FROM state_meta WHERE key='compatibility_epoch'").fetchone(),
            )

    before = snapshot(previous, False)
    migrations.run_migrations(path, revision=registry)
    assert snapshot(registry, True) == before
    command.downgrade(migrations.alembic_config(path), previous)
    assert snapshot(previous, False) == before


def test_persisted_legacy_editor_device_role_snapshots_read_as_member(tmp_path):
    from storage import device_account_signout, device_registry
    from storage.models import metadata, remote_device_push_links, remote_device_sessions

    engine = create_sqlite_engine(tmp_path / "device_roles.sqlite")
    try:
        metadata.create_all(engine)
        with engine.begin() as conn:
            conn.execute(
                remote_device_sessions.insert(),
                [
                    dict(
                        session_id="sid-editor", binding="binding", subject="person-a",
                        email="a@example.invalid", login_role="editor", device_id="dev-editor",
                        identity_source="session", kind="browser", signed_in_at=10,
                        last_active_at=20, cookie_exp=500, expires_at=500,
                    ),
                    dict(
                        session_id="sid-unknown", binding="binding", subject="person-b",
                        email="b@example.invalid", login_role="unknown-role", device_id="dev-unknown",
                        identity_source="session", kind="browser", signed_in_at=10,
                        last_active_at=20, cookie_exp=500, expires_at=500,
                    ),
                ],
            )
            sub = web_push_service.upsert_subscription(
                conn,
                user_key="remote:person-c",
                device_id="push-c",
                payload={
                    "endpoint": "https://example.invalid/push/c",
                    "keys": {"p256dh": "fixture", "auth": "fixture"},
                },
            )
            conn.execute(
                remote_device_push_links.insert().values(
                    subscription_id=sub["id"], binding="binding", subject="person-c",
                    email="c@example.invalid", login_role="editor", push_id="push-c",
                    session_id="sid-expired", device_id="dev-push-editor",
                )
            )
            listed = {
                row["id"]: row
                for row in device_registry.list_devices(
                    "binding", "person-a", owner=True, caller="sid-editor", now=100, conn=conn
                )
            }
        assert listed["dev-editor"]["account"]["login_role"] == "member"
        assert listed["dev-push-editor"]["account"]["login_role"] == "member"
        assert listed["dev-unknown"]["account"]["login_role"] is None
        assert device_account_signout.receipt_group(None, "person-a", "editor") == "others"
        assert device_account_signout.receipt_group(None, "person-a", "owner") == "mine"
        assert device_account_signout.receipt_group(None, "person-a", "unknown-role") is None
    finally:
        engine.dispose()
