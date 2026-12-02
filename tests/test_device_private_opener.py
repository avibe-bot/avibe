"""The switched serving boundary applies before released file admission, even on reconnect."""
from contextlib import closing

import pytest

from core import device_channel_release
from core.mobile_health_contract import MobileError
from storage.mobile_store import MobileStore, open_mobile_reader
from tests.fixtures.device_fresh_paired import started_pair
from config.v2_config import V2Config


@pytest.mark.no_sqlite_template
def test_unresolved_private_opener_cannot_admit_create_read_or_reopen(tmp_path, monkeypatch):
    # A real released handle survives in memory; the service seals that same file.
    old = MobileStore()
    assert old.path.resolve().is_relative_to(tmp_path.resolve())
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    with started_pair(monkeypatch, V2Config.default(), test_root=tmp_path) as source:
        with closing(source.mobile_store().open_reader(0)) as db:
            assert db.execute('SELECT count(*) FROM health_days').fetchone()[0] == 0
        new = tmp_path / 'never-created' / 'private.sqlite3'
        with pytest.raises(MobileError, match='private_storage_unavailable'):
            MobileStore(new)
        assert not new.parent.exists()
        with pytest.raises(MobileError, match='private_storage_unavailable'):
            with closing(open_mobile_reader(old.path)):
                pytest.fail('unbound read was admitted')
        with pytest.raises(MobileError, match='private_storage_unavailable'):
            with old.transaction():
                pytest.fail('stale writer was admitted')
