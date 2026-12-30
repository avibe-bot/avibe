"""After the move the three values leave the older copies of config.json that Avibe wrote, and nothing else changes in them."""
import json
import os
import time

import pytest

from config import paths
from config.v2_config import V2Config, _backup_config_file
from tests.test_remote_system_credentials import paired  # noqa: F401
from tests.test_system_secrets import custody  # noqa: F401
from tests.test_system_secrets_migration import owner  # noqa: F401
from vibe import runtime, system_secrets as system


@pytest.fixture
def ready(owner, paired, monkeypatch):
    monkeypatch.setattr(system, "REMOTE_ACCESS_SEALING_ENABLED", True)
    monkeypatch.setattr(system, "_old_copies_blanked", False)
    key = paths.get_remote_access_key_dir() / "machine.key"
    key.parent.mkdir(parents=True, exist_ok=True)
    key.write_bytes(b"k" * 32)  # The double of avault keeps none.
    runtime.mark_service_instance_started()
    return paired


def _values(config):
    return [getattr(config.remote_access.vibe_cloud, item.field) for item in system.REMOTE_FIELDS]


def _a_later_start():
    os.utime(paths.get_remote_access_key_dir() / "machine.key", (time.time() - 9999,) * 2)


@pytest.mark.parametrize("label", ["recovery", "model-hub-migration", "invalid-json"])
def test_after_a_later_start_the_values_leave_the_copy(ready, label):
    path, values = paths.get_config_path(), _values(ready)
    whole = path.read_bytes()
    written = whole[:-3] if label == "invalid-json" else whole  # Damaged, and it holds them all the same.
    copy = _backup_config_file(path, label, content=written)
    os.utime(copy, (1_700_000_000,) * 2)

    assert system.maintain_config_credentials() and V2Config.load().remote_access.vibe_cloud.has_sealed_credentials()
    assert system.maintain_config_credentials() and copy.read_bytes() == written  # Not on the day of the move.

    _a_later_start()
    assert system.maintain_config_credentials()
    expected = written
    for value in values:
        assert value.encode() not in copy.read_bytes()
        expected = expected.replace(json.dumps(value).encode(), b'""')
    assert copy.read_bytes() == expected != written
    assert copy.stat().st_mtime == 1_700_000_000 and copy.stat().st_mode & 0o777 == 0o600


def test_a_file_that_avibe_did_not_name_is_left_alone(ready):
    path = paths.get_config_path()
    whole = path.read_bytes()
    others = [path.with_name(path.name + end) for end in (".bak", ".bak-mine", ".bak-recovery-20261231", ".bak.before-fix", ".old")]
    for other in others:
        other.write_bytes(whole)
    link = path.with_name(path.name + ".bak-recovery-" + "1" * 20)
    link.symlink_to(others[0])
    assert system.maintain_config_credentials()
    _a_later_start()
    assert system.maintain_config_credentials()
    assert all(other.read_bytes() == whole for other in others) and link.is_symlink()


def test_while_the_binding_cannot_be_opened_the_copies_keep_everything(ready, custody, monkeypatch):
    copy = _backup_config_file(paths.get_config_path(), "recovery")
    whole = copy.read_bytes()
    assert system.maintain_config_credentials()
    _a_later_start()
    monkeypatch.setattr(system, "_unseal", lambda items, **_: [dict(key=item["key"], ok=False, code="avault_unavailable") for item in items])
    system.invalidate_remote_access_cache()
    assert system.maintain_config_credentials() and copy.read_bytes() == whole
