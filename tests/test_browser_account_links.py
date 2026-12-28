from __future__ import annotations

import hashlib
import sqlite3
import time
from dataclasses import replace
from types import SimpleNamespace
from uuid import uuid4

import pytest
from alembic import command
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from core import device_channel_release
from core.mobile_health_contract import MobileError
from storage import browser_account_links, device_channel_registry as registry, migrations
from storage.db import get_cached_sqlite_engine
from storage.importer import ensure_sqlite_state
from storage.models import remote_device_sessions
from vibe import device_storage_state, ui_server
from vibe.browser_channel_identity import credential_digest

OWNER = registry.Owner("pairing", "instance", "owner", "pairing-epoch")
CREDENTIAL = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
NOW = 1_800_000_000


@pytest.fixture
def evidence():
    ensure_sqlite_state()
    return browser_account_links.BrowserInstallation(
        subject="shared-account", instance_id=OWNER.instance, binding_id="cloud-binding",
        account_session_id=str(uuid4()), credential_digest=credential_digest(CREDENTIAL), expires_at=NOW + 60,
    )


def test_link_keeps_raw_digest_and_uses_no_web_session(evidence):
    with registry.settings_writer() as conn:
        epoch = browser_account_links.install(conn, OWNER, evidence, NOW)
    with get_cached_sqlite_engine().connect() as conn:
        row, session_id = browser_account_links.known(
            conn, OWNER, evidence.credential_digest, evidence.binding_id, NOW,
        )
        assert row["epoch"] == epoch
        assert row["subject"] == "shared-account"
        assert row["display_name"] is None
        assert row["credential_hash"] == hashlib.sha256(bytes(32)).hexdigest()
        assert session_id == evidence.account_session_id
        assert conn.scalar(select(func.count()).select_from(remote_device_sessions)) == 0
        with pytest.raises(MobileError, match="unknown_credential"):
            registry.known_device(conn, CREDENTIAL, NOW, expected_kind="browser_extension")
        with pytest.raises(MobileError, match="instance_not_eligible"):
            browser_account_links.known(conn, OWNER, evidence.credential_digest, "previous-binding", NOW)


def test_rollback_does_not_spend_digest_but_replay_cannot_install_twice(evidence):
    with pytest.raises(RuntimeError, match="abort issuance"), registry.settings_writer() as conn:
        browser_account_links.install(conn, OWNER, evidence, NOW)
        raise RuntimeError("abort issuance")
    with registry.settings_writer() as conn:
        browser_account_links.install(conn, OWNER, evidence, NOW)
    with pytest.raises(MobileError, match="credential_reused"), registry.settings_writer() as conn:
        browser_account_links.install(conn, OWNER, evidence, NOW)


def test_registry_sign_out_retires_browser_account_link(evidence):
    with registry.settings_writer() as conn:
        browser_account_links.install(conn, OWNER, evidence, NOW)
        row, _ = browser_account_links.known(conn, OWNER, evidence.credential_digest, evidence.binding_id, NOW)
        registry.end_signed_scope(
            conn, OWNER.binding, evidence.subject, owner=False, caller=None,
            device_id=row["device_id"], keeper_device=None, now=NOW + 1,
        )
    with get_cached_sqlite_engine().connect() as conn:
        with pytest.raises(MobileError, match="credential_retired"):
            browser_account_links.known(conn, OWNER, evidence.credential_digest, evidence.binding_id, NOW + 1)


def test_stale_assertion_does_not_reserve_credential(evidence):
    with pytest.raises(MobileError, match="instance_not_eligible"), registry.settings_writer() as conn:
        browser_account_links.install(conn, OWNER, replace(evidence, expires_at=NOW), NOW)
    with registry.settings_writer() as conn:
        assert browser_account_links.install(conn, OWNER, evidence, NOW)


@pytest.mark.parametrize("stored_name", [None, "Browser extension"])
@pytest.mark.parametrize("channel_enabled", [False, True])
def test_devices_list_localizes_browser_links_without_editing_rows(evidence, monkeypatch, stored_name, channel_enabled):
    monkeypatch.setattr(device_channel_release, "SHIPS_BROWSER_ACCOUNT_CHANNEL", channel_enabled)
    monkeypatch.setattr(ui_server, "_device_viewer", lambda: (OWNER.binding, evidence.subject, True, None))
    monkeypatch.setattr(ui_server, "_device_read_scope", lambda _: ((OWNER.instance, None), {}, {}, {}))
    monkeypatch.setattr(ui_server, "_device_owner_fields", lambda: {})
    monkeypatch.setattr(ui_server, "_host_network_fields", lambda _: {})
    monkeypatch.setattr(ui_server, "_desktop_computer_use_supported", lambda: False)

    async def storage_state():
        return SimpleNamespace(state="waiting", localized=lambda _: {"state": "waiting"})

    monkeypatch.setattr(device_storage_state, "current_state_async", storage_state)
    now = int(time.time())
    with registry.settings_writer() as conn:
        epoch = browser_account_links.install(conn, OWNER, replace(evidence, expires_at=now + 60), now)
        conn.execute(registry.links.update().where(registry.links.c.epoch == epoch).values(display_name=stored_name))
        link, _ = browser_account_links.known(conn, OWNER, evidence.credential_digest, evidence.binding_id, now)
    with TestClient(ui_server.app, base_url="http://127.0.0.1", client=("127.0.0.1", 55123)) as client:
        for language, label in (("en-US", "Browser extension"), ("zh-CN", "浏览器扩展")):
            response = client.get("/api/devices", headers={"Accept-Language": language})
            assert response.status_code == 200, response.text
            row, = [row for row in response.json()["mine"] if row["id"] == link["device_id"]]
            assert row["kind"] == "browser"
            assert row["display_name"] == label
            assert row["functions"] == [{"kind": "notifications", "on": False, "can_change": False}]
        monkeypatch.setattr(ui_server, "_device_viewer", lambda: (OWNER.binding, evidence.subject, False, None))
        response = client.get("/api/devices")
        assert response.status_code == 200, response.text
        assert all(row["id"] != link["device_id"] for group in ("mine", "others", "unattributed")
                   for row in response.json()[group])
    with get_cached_sqlite_engine().connect() as conn:
        row, _ = browser_account_links.known(conn, OWNER, evidence.credential_digest, evidence.binding_id, now)
        assert row["display_name"] == stored_name


def test_browser_account_migration_round_trip_leaves_existing_registry_data(tmp_path):
    path = tmp_path / "browser-migration.sqlite"
    parent, revision = "20261215_0118", "20261215_0119"
    migrations.run_migrations(path, revision=parent)
    with sqlite3.connect(path) as conn:
        conn.execute("insert into device_channel_digests (digest, state) values ('existing-link', 'installed')")

    migrations.run_migrations(path, revision=revision)
    with sqlite3.connect(path) as conn:
        conn.execute("insert into browser_account_links values ('epoch', 'binding', 'account-session')")

    command.downgrade(migrations.alembic_config(path), parent)
    with sqlite3.connect(path) as conn:
        assert conn.execute("select digest, state from device_channel_digests").fetchall() == [
            ("existing-link", "installed"),
        ]
        assert conn.execute("select name from sqlite_master where name = 'browser_account_links'").fetchone() is None
