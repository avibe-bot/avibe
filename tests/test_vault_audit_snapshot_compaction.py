"""Snapshot interning for ``delivered`` Vault audit rows.

Protects the compact-write contract for high-volume ``delivered`` audit rows:
- When ``permits_compact_writes(conn)`` is True, repeated ``delivered`` rows
  intern ``_resource_access_snapshot`` into a single ``vault_audit_access_snapshots``
  row (``{"ref": N}``), share refs with ``proxied`` rows for identical snapshots,
  shrink persisted ``delivery`` bytes by >70%, and hydrate identically through
  public audit APIs (both owner fast-path and ACL-filtered readers, including
  after secret deletion/recreation and ACL changes).
- When ``permits_compact_writes(conn)`` is False, ``delivered`` rows stay inline
  with zero snapshot allocation or regression on legacy compatibility epochs.
- Existing ``proxied`` compaction and inline lifecycle tombstones (``created``,
  ``deleted``) remain unchanged.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
from threading import Barrier

import pytest
from sqlalchemy import select

from storage import compatibility, resource_access_service, vault_service as vs
from storage.db import create_sqlite_engine
from storage.models import metadata, state_meta, vault_audit, vault_audit_access_snapshots, vault_secrets
from storage.vault_crypto import Sealed
from storage.vault_snapshots import HIGH_WATER_KEY
from vibe import api


NOW = "2026-12-15T10:00:00+00:00"


def _member():
    # Non-remote Member uses the ACL-filtered audit reader rather than the owner fast path.
    return resource_access_service.ResourceUserContext(
        subject="reader",
        organization_id="org_01JTESTORG0000000000000000",
        organization_member_id="mem_01JTESTMEM0000000000000000",
        organization_role="member",
        instance_role="member",
        is_remote=False,
        instance_access_source="organization_group",
    )


def _create_secret_with_policy(
    conn,
    name: str = "AWS_CHAINBOT_AUTOMATION",
    *,
    access_level: str = "public",
    group_ids: list[str] | None = None,
) -> str:
    vs.create_secret(conn, name=name, sealed=Sealed("ct", "nonce", "wrap"))
    resource_id = conn.execute(select(vault_secrets.c.id).where(vault_secrets.c.name == name)).scalar_one()
    resource_access_service.ensure_resource_policy(
        conn,
        resource_kind="vault_secret",
        resource_id=resource_id,
        organization_id="org_01JTESTORG0000000000000000",
        owner_user_id="usr_01JTESTOWNER00000000000000",
        access_level=access_level,
        group_ids=list(group_ids or []),
        policy_revision=3,
        last_applied_control_plane_revision=12,
    )
    return resource_id


def _seed_epoch(conn, epoch: int) -> None:
    conn.execute(
        state_meta.insert(),
        [
            {"key": compatibility.COMPATIBILITY_EPOCH_KEY, "value_json": str(epoch), "updated_at": NOW},
            {"key": HIGH_WATER_KEY, "value_json": "0", "updated_at": NOW},
        ],
    )


@pytest.fixture
def vault_db(tmp_path):
    engine = create_sqlite_engine(tmp_path / "vault_audit_compaction.sqlite")
    metadata.create_all(engine)
    try:
        yield engine
    finally:
        engine.dispose()


def test_delivered_audit_rows_intern_snapshot_shrink_payload_and_preserve_acl_parity(vault_db, monkeypatch):
    monkeypatch.setattr(compatibility, "VERIFIED_COMPACT_WRITER_EPOCH", 3)
    with vault_db.begin() as conn:
        _seed_epoch(conn, 3)
        assert compatibility.permits_compact_writes(conn) is True
        _create_secret_with_policy(conn, "AWS_CHAINBOT_AUTOMATION", access_level="public")

        # Measure realistic inline delivery size on the exact same captured identity first.
        captures = vs.capture_deliveries(conn, ["AWS_CHAINBOT_AUTOMATION"], delivery_mode="run")
        assert len(captures) == 1
        snapshot = captures[0].identity.access_snapshot
        inline_delivery_bytes = len(
            json.dumps({"mode": "run", "fields": ["value"], "_resource_access_snapshot": snapshot}).encode("utf-8")
        )

        # Record 5 repeated delivered events + 1 proxied event for the same secret/policy.
        for i in range(5):
            vs.record_deliveries(
                conn,
                [captures[0].identity],
                requester={"source": "agent-cli", "session_id": f"ses-{i}"},
                mode="run",
            )
        vs.record_proxy_use(
            conn,
            captures[0].identity,
            requester={"source": "proxy", "session_id": "ses-proxy"},
            delivery={"host": "api.example.test", "method": "POST", "status": 200},
        )

        # Also record a denied/missing-policy delivered row to verify fail-closed ACL filtering on refs.
        denied_snapshot = deepcopy(snapshot)
        denied_snapshot["resources"][0]["policy"] = None
        vs.audit(
            conn,
            "delivered",
            secret_name="AWS_CHAINBOT_AUTOMATION",
            requester={"source": "agent-cli", "session_id": "ses-denied"},
            delivery={"mode": "fetch", "fields": ["value"]},
            access_snapshot=denied_snapshot,
        )

        delivered_rows = list(
            conn.execute(
                select(vault_audit)
                .where(vault_audit.c.event == "delivered")
                .order_by(vault_audit.c.ts.asc(), vault_audit.c.id.asc())
            ).mappings()
        )
        proxied_row = conn.execute(select(vault_audit).where(vault_audit.c.event == "proxied")).mappings().one()
        snapshots = list(conn.execute(select(vault_audit_access_snapshots).order_by(vault_audit_access_snapshots.c.id)).mappings())
        high_water = conn.execute(
            select(state_meta.c.value_json).where(state_meta.c.key == HIGH_WATER_KEY)
        ).scalar_one()

        assert len(delivered_rows) == 6
        # Only 2 unique snapshots exist: the 5 allowed delivered + 1 proxied share ref 1, denied gets ref 2.
        assert len(snapshots) == 2
        assert high_water == "2"

        allowed_delivered = delivered_rows[:5]
        allowed_refs = set()
        for row in allowed_delivered:
            payload = json.loads(row["delivery"])
            assert payload["mode"] == "run"
            assert payload["fields"] == ["value"]
            assert set(payload["_resource_access_snapshot"]) == {"ref"}
            allowed_refs.add(payload["_resource_access_snapshot"]["ref"])
            compact_delivery_bytes = len(row["delivery"].encode("utf-8"))
            assert compact_delivery_bytes < inline_delivery_bytes * 0.30, (
                f"expected >70% reduction, got {compact_delivery_bytes} vs {inline_delivery_bytes} bytes"
            )
        assert allowed_refs == {1}
        # Proxied shares the exact same interned snapshot row with delivered.
        assert json.loads(proxied_row["delivery"])["_resource_access_snapshot"] == {"ref": 1}
        assert json.loads(delivered_rows[5]["delivery"])["_resource_access_snapshot"] == {"ref": 2}
        assert json.loads(snapshots[0]["snapshot"]) == snapshot
        assert json.loads(snapshots[1]["snapshot"]) == denied_snapshot

        # Mutate live state: delete and recreate secret with a new ID and private policy.
        # Historical compacted delivered rows must keep evaluating their interned historical snapshot.
        vs.delete_secret(conn, "AWS_CHAINBOT_AUTOMATION")
        _create_secret_with_policy(conn, "AWS_CHAINBOT_AUTOMATION", access_level="private")

        # Non-compacted lifecycle rows (created + deleted) must stay inline and never allocate snapshot refs.
        lifecycle_rows = list(
            conn.execute(
                select(vault_audit).where(vault_audit.c.event.in_(("created", "deleted")))
            ).mappings()
        )
        assert len(lifecycle_rows) == 3  # 2 created + 1 deleted
        for row in lifecycle_rows:
            body = json.loads(row["delivery"])
            assert "ref" not in body["_resource_access_snapshot"]
            assert body["_resource_access_snapshot"]["version"] == 1
        assert conn.execute(select(state_meta.c.value_json).where(state_meta.c.key == HIGH_WATER_KEY)).scalar_one() == "2"

    # Verify read-path parity via both list_audit() and public api.get_vault_audit().
    monkeypatch.setattr(api, "_vault_engine", lambda: vault_db)
    monkeypatch.setattr(api, "resolve_resource_access_context", _member)
    filtered_events = api.get_vault_audit(secret_name="AWS_CHAINBOT_AUTOMATION", limit=50)["events"]
    filtered_delivered = [row for row in filtered_events if row["event"] == "delivered"]
    assert len(filtered_delivered) == 5
    assert {row["id"] for row in filtered_delivered} == {row["id"] for row in allowed_delivered}
    assert all(json.loads(row["delivery"]) == {"mode": "run", "fields": ["value"]} for row in filtered_delivered)
    assert "_resource_access_snapshot" not in json.dumps(filtered_events)

    with vault_db.connect() as conn:
        owner_events = vs.list_audit(conn, secret_name="AWS_CHAINBOT_AUTOMATION", limit=50)
        owner_delivered = [row for row in owner_events if row["event"] == "delivered"]
        assert len(owner_delivered) == 6
        assert "_resource_access_snapshot" not in json.dumps(owner_events)


@pytest.mark.parametrize(
    ("epoch", "proof"),
    [
        (2, 3),
        (3, None),
        (3, 2),
    ],
)
def test_delivered_audit_rows_stay_inline_when_compact_writes_not_permitted(vault_db, monkeypatch, epoch, proof):
    monkeypatch.setattr(compatibility, "VERIFIED_COMPACT_WRITER_EPOCH", proof)
    with vault_db.begin() as conn:
        _seed_epoch(conn, epoch)
        assert compatibility.permits_compact_writes(conn) is False
        _create_secret_with_policy(conn, "BWH_KIWIVM_API", access_level="public")

        captures = vs.capture_deliveries(conn, ["BWH_KIWIVM_API"], delivery_mode="run")
        expected_snapshot = captures[0].identity.access_snapshot
        vs.record_deliveries(
            conn,
            [captures[0].identity],
            requester={"source": "agent-cli", "session_id": "ses-legacy"},
            mode="run",
        )

        row = conn.execute(select(vault_audit).where(vault_audit.c.event == "delivered")).mappings().one()
        body = json.loads(row["delivery"])
        assert body["mode"] == "run"
        assert body["fields"] == ["value"]
        assert body["_resource_access_snapshot"] == expected_snapshot
        assert conn.execute(select(vault_audit_access_snapshots)).all() == []
        assert conn.execute(select(state_meta.c.value_json).where(state_meta.c.key == HIGH_WATER_KEY)).scalar_one() == "0"

        # Filtered reader and owner both read back cleanly without touching the empty snapshot table.
        filtered = [r for r in vs.list_audit(conn, secret_name="BWH_KIWIVM_API", user_context=_member()) if r["event"] == "delivered"]
        assert len(filtered) == 1
        assert json.loads(filtered[0]["delivery"]) == {"mode": "run", "fields": ["value"]}


def test_delivered_compaction_fails_closed_on_missing_allocator_and_missing_ref(vault_db, monkeypatch):
    monkeypatch.setattr(compatibility, "VERIFIED_COMPACT_WRITER_EPOCH", 3)
    with vault_db.begin() as conn:
        _seed_epoch(conn, 3)
        _create_secret_with_policy(conn, "GOMAMI_API_TOKEN", access_level="public")
        captures = vs.capture_deliveries(conn, ["GOMAMI_API_TOKEN"], delivery_mode="run")
        conn.execute(state_meta.delete().where(state_meta.c.key == HIGH_WATER_KEY))

    with pytest.raises(ValueError, match="allocator"):
        with vault_db.begin() as conn:
            vs.record_deliveries(conn, [captures[0].identity], mode="run")

    with vault_db.connect() as conn:
        assert conn.execute(select(vault_audit).where(vault_audit.c.event == "delivered")).first() is None
        assert conn.execute(select(vault_audit_access_snapshots)).first() is None

    # Restore allocator, write a valid compacted delivered row, then simulate missing snapshot target.
    with vault_db.begin() as conn:
        conn.execute(state_meta.insert().values(key=HIGH_WATER_KEY, value_json="0", updated_at=NOW))
        vs.record_deliveries(conn, [captures[0].identity], mode="run")
        row_id = conn.execute(select(vault_audit.c.id).where(vault_audit.c.event == "delivered")).scalar_one()
        conn.execute(vault_audit_access_snapshots.delete())

        # Filtered reader fails closed (never falls back to current public ACL); owner stream stays redacted.
        assert row_id not in {r["id"] for r in vs.list_audit(conn, secret_name="GOMAMI_API_TOKEN", user_context=_member())}
        owner_rows = [r for r in vs.list_audit(conn, secret_name="GOMAMI_API_TOKEN") if r["id"] == row_id]
        assert len(owner_rows) == 1
        assert json.loads(owner_rows[0]["delivery"]) == {"mode": "run", "fields": ["value"]}


def test_concurrent_delivered_audits_converge_on_single_snapshot_row(vault_db, monkeypatch):
    monkeypatch.setattr(compatibility, "VERIFIED_COMPACT_WRITER_EPOCH", 3)
    with vault_db.begin() as conn:
        _seed_epoch(conn, 3)
        _create_secret_with_policy(conn, "CONCURRENT_TOKEN", access_level="public")
        captures = vs.capture_deliveries(conn, ["CONCURRENT_TOKEN"], delivery_mode="run")
        identity = captures[0].identity

    barrier = Barrier(2)

    def deliver():
        barrier.wait(timeout=10)
        with vault_db.begin() as conn:
            vs.record_deliveries(conn, [identity], mode="run")

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(deliver) for _ in range(2)]
        for future in futures:
            future.result(timeout=15)

    with vault_db.connect() as conn:
        assert len(conn.execute(select(vault_audit_access_snapshots)).all()) == 1
        rows = conn.execute(select(vault_audit.c.delivery).where(vault_audit.c.event == "delivered")).scalars().all()
        assert len(rows) == 2
        assert all(json.loads(raw)["_resource_access_snapshot"] == {"ref": 1} for raw in rows)
