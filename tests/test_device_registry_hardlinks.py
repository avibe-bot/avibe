"""A second directory entry for the main registry is not a supported device root."""
from contextlib import closing
import os
import sqlite3

import pytest

from config import paths
from tests.fixtures.registry_positions import installed_head
from config.v2_config import V2Config
from tests.test_device_legacy_cut import released_home
from vibe import runtime


@pytest.mark.no_sqlite_template
def test_service_refuses_device_move_for_multiply_linked_main(tmp_path, monkeypatch):
    import main

    released_home(tmp_path, 'v3.2.10', monkeypatch, 'released_health_phone.py', 'pair')
    registry = paths.get_sqlite_state_path()
    alias = tmp_path / 'other-registry.sqlite'
    os.link(registry, alias)
    private = registry.parent / 'mobile' / 'mobile.sqlite3'
    before = private.read_bytes()
    try:
        with main._shipping_preparation() as prepare:
            prepare(V2Config.load())
        assert prepare.device_storage.state == 'unusable'
        assert not getattr(prepare, 'device_staged_generation', None)
        assert registry.samefile(alias) and private.read_bytes() == before
        with closing(sqlite3.connect(registry.as_uri() + '?mode=ro', uri=True)) as db:
            assert db.execute('SELECT version_num FROM alembic_version').fetchall() == [(installed_head(),)]
    finally:
        runtime.release_service_instance_lock()
