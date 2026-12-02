"""Installed assistant definitions and historical Agent identities have different lifetimes."""

import sqlite3

import pytest
from alembic import command
from sqlalchemy import select

from core.vibe_agents import VibeAgentStore, agent_reference_is_usable
from storage import configured_assistants as registry
from storage.db import get_cached_sqlite_engine
from storage import migrations
from storage.models import agents


def test_definition_and_routing_identity_share_one_transaction(sqlite_schema_db_factory, tmp_path):
    engine = get_cached_sqlite_engine(sqlite_schema_db_factory(tmp_path / "registry.sqlite"))
    checked = registry.CheckedCommand("local-test --private-arg", True, [{"id": "m", "label": "Model"}])
    assert "private-arg" not in repr(checked)
    with pytest.raises(RuntimeError, match="abort"):
        with engine.begin() as conn:
            discarded = registry.create(conn, name="Test", verified=checked)
            raise RuntimeError("abort")
    with engine.begin() as conn:
        assert registry.settings_rows(conn) == []
        assert conn.execute(select(agents.c.id).where(agents.c.id == discarded)).scalar() is None
        backend = registry.create(conn, name="Test", verified=checked)
        registry.change(conn, backend, name="Renamed", enabled=False)
    with engine.connect() as conn:
        assert registry.settings_rows(conn, backend) == [{"id": backend, "name": "Renamed", "enabled": False,
            "command": "local-test --private-arg", "capabilities": {"can_resume": True, "offers_models": True}}]
        assert registry.picker_metadata(conn, {backend}) == {backend: {"backend_display_name": "Renamed",
            "backend_capabilities": {"can_resume": True, "offers_models": True}}}
        route = conn.execute(select(agents).where(agents.c.id == backend)).one()
        assert route.name == route.backend == backend and not route.enabled and route.model == "m"
        assert "private-arg" not in repr(route)
    with engine.begin() as conn:
        registry.remove(conn, backend)
    with engine.connect() as conn:
        assert registry.settings_rows(conn) == []
        row = conn.execute(select(agents).where(agents.c.id == backend)).mappings().one()
        route = VibeAgentStore._from_row(row)
        assert route.name == backend and route.archived_at and not route.enabled
        assert route.to_dict()["display_name"] == "Renamed"
        assert not agent_reference_is_usable(enabled=route.enabled, archived_at=route.archived_at, metadata=route.metadata)


@pytest.mark.no_sqlite_template
def test_additive_registry_preserves_0105_data_and_replays(tmp_path):
    path = tmp_path / "state.sqlite"
    parent, revision = "20261201_0105", "20261201_0106"
    migrations.run_migrations(path, revision=parent)
    with sqlite3.connect(path) as db:
        db.execute("INSERT INTO session_who_lines VALUES('existing','existing line','then')")
    migrations.run_migrations(path, revision=revision)
    with sqlite3.connect(path) as db:
        db.execute("INSERT INTO configured_assistants VALUES('fixture','Example','local-fixture',1,0,'[]')")
    command.stamp(migrations.alembic_config(path), parent)
    migrations.run_migrations(path, revision=revision)
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT command FROM configured_assistants").fetchall() == [("local-fixture",)]
    command.downgrade(migrations.alembic_config(path), parent)
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT * FROM session_who_lines").fetchall() == [("existing", "existing line", "then")]
        assert not db.execute("SELECT name FROM sqlite_master WHERE name='configured_assistants'").fetchall()
