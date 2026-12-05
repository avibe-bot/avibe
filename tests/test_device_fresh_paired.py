"""A new test-owned instance starts with a verified pair, not an imported copy."""
from contextlib import closing
import sqlite3

import pytest

from config import paths
from storage import device_cutover as cut
from tests.fixtures.device_fresh_paired import fresh_paired_home  # noqa: F401


@pytest.mark.no_sqlite_template
def test_fresh_home_pairs_through_shipping_preparation(fresh_paired_home):
    registry = paths.get_sqlite_state_path()
    assert registry.is_relative_to(fresh_paired_home)
    with closing(sqlite3.connect(registry.as_uri() + '?mode=ro', uri=True)) as db:
        db.execute('BEGIN')
        assert cut._phase(db)['phase'] == 'paired'
        assert cut.open_paired_source(db).existing_store() is None
