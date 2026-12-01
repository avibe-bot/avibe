"""Installed assistant definitions and historical Agent identities have different lifetimes."""

import pytest
from sqlalchemy import select

from storage import configured_assistants as registry
from storage.db import get_cached_sqlite_engine
from storage.models import agents


def test_definition_and_routing_identity_share_one_transaction(sqlite_schema_db_factory, tmp_path):
    engine = get_cached_sqlite_engine(sqlite_schema_db_factory(tmp_path / "registry.sqlite"))
    checked = registry.CheckedCommand("local-test --private-arg", True, [{"id": "m", "label": "Model"}])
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
        route = conn.execute(select(agents).where(agents.c.id == backend)).one()
        assert route.name == backend and route.archived_at and not route.enabled
