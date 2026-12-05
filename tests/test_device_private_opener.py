"""The switched serving boundary applies before private file admission, even on reconnect."""
from contextlib import closing
import sqlite3
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from config.v2_config import V2Config
from core.mobile_health_contract import MobileError
from storage.mobile_store import MobileStore, open_mobile_reader


@pytest.mark.no_sqlite_template
def test_unresolved_private_opener_cannot_admit_create_read_or_reopen(tmp_path, prepare_moved_device):
    source = prepare_moved_device('empty-file', configure=V2Config.default)
    original = source.private
    assert original.is_file() and original.is_relative_to(tmp_path)
    with closing(source.mobile_store().open_reader(0)) as db:
        assert db.execute('SELECT count(*) FROM health_days').fetchone()[0] == 0

    new = tmp_path / 'never-created' / 'private.sqlite3'
    with pytest.raises(MobileError, match='private_storage_unavailable'):
        MobileStore(new)
    assert not new.parent.exists()
    with pytest.raises(MobileError, match='private_storage_unavailable'):
        with closing(open_mobile_reader(original)):
            pytest.fail('unbound read was admitted')

    # Unit assertion: a path alone cannot authorize reconnect. This is not a
    # released process or a claim that its handle survived the guarded restart.
    unbound = SimpleNamespace(path=original)
    with patch.object(sqlite3, 'connect', side_effect=AssertionError('unbound SQLite open')) as connect:
        with pytest.raises(MobileError, match='private_storage_unavailable'):
            with MobileStore.transaction(unbound):
                pytest.fail('unbound writer was admitted')
        connect.assert_not_called()
