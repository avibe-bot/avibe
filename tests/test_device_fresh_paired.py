"""A new test-owned instance starts with a verified pair, not an imported copy."""
import pytest

from config import paths
from tests.fixtures.device_fresh_paired import fresh_paired_home  # noqa: F401
from vibe.device_cutover_handoff import cut_state


@pytest.mark.no_sqlite_template
def test_fresh_home_pairs_through_shipping_preparation(fresh_paired_home):
    assert paths.get_sqlite_state_path().is_relative_to(fresh_paired_home)
    assert cut_state() == 'paired'
