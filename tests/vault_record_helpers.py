"""Synthetic roots for downstream Vault tests, and old on-disk records for migration tests."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from uuid import uuid4

from sqlalchemy.dialects.sqlite import insert

from storage import vault_service, vault_setup
from storage.models import state_meta, vault_secrets
from storage.vault_crypto import Sealed
from tests.vault_webauthn_helpers import WebAuthnTestCredential


ROOT = WebAuthnTestCredential(rp_id="sandbox.avibe.bot", origin="https://sandbox.avibe.bot").wrap_meta()


def vault_member_request(monkeypatch, tmp_path, *, role="member"):
    """An in-process authenticated non-Owner session for management-route assertions."""
    from urllib.parse import urlsplit

    from tests.ui_server_test_helpers import _save_config, csrf_headers, remote_peer, remote_session_cookie
    from vibe import remote_access, ui_server

    config = _save_config(tmp_path, paired=True, instance_kind="organization")
    monkeypatch.setattr(ui_server, "_ensure_remote_access_monitoring", lambda *_args: None)
    client = ui_server.app.test_client()
    base_url = config.remote_access.vibe_cloud.public_url
    client.set_cookie(
        remote_access.SESSION_COOKIE_NAME,
        remote_session_cookie(config, "member@example.com", "member", role=role, access_source="organization_group",
                              organization_id="org-1", organization_member_id="member-1", organization_role="member", group_ids=[]),
        domain=urlsplit(base_url).hostname,
    )
    headers = csrf_headers(client, base_url=base_url)

    def request(method, path, **kwargs):
        return client.request(method, path, base_url=base_url, headers=headers, environ_base=remote_peer(), **kwargs)

    return request


def seed_root(conn) -> None:
    """A preserved, factorless shared root. Never replace an existing setup."""
    conn.execute(insert(state_meta).values(
        key=vault_setup.META_KEY, updated_at=datetime.now(timezone.utc).isoformat(),
        value_json=json.dumps({"v": 1, "source": "legacy-record", "wrap_meta": json.dumps(ROOT)}),
    ).on_conflict_do_nothing(index_elements=[state_meta.c.key]))


def wrapped(label: str) -> str:
    return json.dumps({**ROOT, "wrapped_dek": label, "dek_nonce": "fixture-nonce"})


def protected_envelope(value: Sealed) -> Sealed:
    return Sealed(value.ciphertext, value.nonce, wrapped(value.wrap_meta))


def create_fixture_secret(conn, *, sealed: Sealed, protection="standard", fields=None, **kwargs):
    """Give opaque record labels in delivery/ACL fixtures a shared root before the real write."""
    if protection == "protected":
        seed_root(conn)
        sealed = protected_envelope(sealed)
        if fields:
            fields = [{**field, "sealed": protected_envelope(field["sealed"])} for field in fields]
    return vault_service.create_secret(conn, protection=protection, sealed=sealed, fields=fields, **kwargs)


def create_fixture_via_api(payload, **kwargs):
    """Same synthetic shared root for tests that exercise the API rather than storage."""
    from vibe import api

    def record(value):
        return {**value, "wrap_meta": wrapped(value["wrap_meta"])}

    with api._vault_engine().begin() as conn:
        seed_root(conn)
    payload = {**payload, "sealed": record(payload["sealed"])}
    if payload.get("fields"):
        payload["fields"] = [{**field, "sealed": record(field["sealed"])} for field in payload["fields"]]
    return api.create_vault_secret(payload, **kwargs)


def insert_legacy_record(conn, *, name, sealed, kind="static") -> None:
    """Simulate records that predate mandatory setup, including malformed or split roots."""
    now = datetime.now(timezone.utc).isoformat()
    conn.execute(vault_secrets.insert().values(
        id=f"vlt_{uuid4().hex}", name=name, protection="protected", kind=kind, source="manual",
        ciphertext=sealed.ciphertext, nonce=sealed.nonce, wrap_meta=sealed.wrap_meta,
        created_at=now, updated_at=now,
    ))
