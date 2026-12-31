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
    runtime.mark_service_instance_started()
    return paired


def _values(config):
    return [getattr(config.remote_access.vibe_cloud, item.field) for item in system.REMOTE_FIELDS]


def _a_later_start(*fields):
    """As if these envelopes, or all, had been written before this service began."""
    for path in (system.SystemSecretStore().root / "remote.vibe_cloud").iterdir():
        if not fields or path.name.split(".")[1] in fields:
            os.utime(path, (time.time() - 9999,) * 2)


@pytest.mark.parametrize("label,cut", [("recovery", None), ("model-hub-migration", None), ("invalid-json", "}"), ("invalid-json", '"')])
def test_after_a_later_start_the_values_leave_the_copy(ready, label, cut):
    path, values = paths.get_config_path(), _values(ready)
    written = path.read_bytes()
    if cut == "}":  # Damaged, and it holds them all the same.
        written = written[:-3]
    elif cut:  # It ends with a whole credential, before the closing quote.
        end = max(written.index(json.dumps(value).encode()) + len(json.dumps(value)) - 1 for value in values)
        written = written[:end]
    copy = _backup_config_file(path, label, content=written)
    os.utime(copy, (1_700_000_000,) * 2)

    assert system.maintain_config_credentials() and V2Config.load().remote_access.vibe_cloud.has_sealed_credentials()
    assert system.maintain_config_credentials() and copy.read_bytes() == written  # Not on the day of the move.

    _a_later_start()
    assert system.maintain_config_credentials()
    expected = written
    for value in values:
        assert value.encode() not in copy.read_bytes()
        expected = expected.replace(value.encode(), b"")
    assert copy.read_bytes() == expected != written
    assert copy.stat().st_mtime == 1_700_000_000 and copy.stat().st_mode & 0o777 == 0o600


def test_a_credential_sealed_by_this_run_keeps_the_copies_whatever_the_age_of_the_others(ready):
    copy = _backup_config_file(paths.get_config_path(), "recovery")
    whole = copy.read_bytes()
    assert system.maintain_config_credentials()
    _a_later_start("tunnel_token", "instance_secret")
    assert system.maintain_config_credentials() and copy.read_bytes() == whole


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


@pytest.mark.skipif(os.name == "nt" or not hasattr(os, "geteuid") or os.geteuid() == 0, reason="needs a file its user may not read")
def test_one_copy_that_refuses_does_not_keep_the_others(ready):
    path = paths.get_config_path()
    whole = path.read_bytes()
    first, second = (path.with_name(f"{path.name}.bak-{label}-{digit * 20}") for label, digit in (("invalid-json", "1"), ("recovery", "2")))
    for copy in (first, second):
        copy.write_bytes(whole)
    values = [value.encode() for value in _values(ready)]
    assert system.maintain_config_credentials()
    _a_later_start()
    first.chmod(0)
    try:
        assert system.maintain_config_credentials()
    finally:
        first.chmod(0o600)
    assert first.read_bytes() == whole and not any(value in second.read_bytes() for value in values)


@pytest.mark.parametrize("stale", [False, True])
@pytest.mark.parametrize("saves", [True, False])
def test_a_blanked_copy_that_is_put_back_keeps_the_binding(ready, saves, stale):
    path = paths.get_config_path()
    copy = _backup_config_file(path, "recovery")
    assert system.maintain_config_credentials()
    _a_later_start()
    assert system.maintain_config_credentials()
    before = V2Config.load().remote_access.vibe_cloud

    document = json.loads(copy.read_text())
    if stale:  # From before the token was renewed: not in force, so it was not looked for.
        document["remote_access"]["vibe_cloud"]["tunnel_token"] = "an-older-token"
    path.write_text(json.dumps(document))
    system.invalidate_remote_access_cache()
    assert V2Config.load().remote_access.vibe_cloud == before
    if saves:
        V2Config.load().save()
    assert system.maintain_config_credentials()

    raw = json.loads(path.read_text())["remote_access"]["vibe_cloud"]
    assert all(raw[item.field + "_ref"] and not raw[item.field] for item in system.REMOTE_FIELDS)
    assert not V2Config.load().has_saved_binding and system.require_remote_access(V2Config.load()).instance_id == before.instance_id


def test_a_file_that_names_another_avibe_does_not_get_this_binding(ready):
    path = paths.get_config_path()
    assert system.maintain_config_credentials()
    document = json.loads(path.read_text())
    cloud = document["remote_access"]["vibe_cloud"]
    for item in system.REMOTE_FIELDS:
        for end in ("_ref", "_generation", "_masked"):
            cloud.pop(item.field + end, None)
    cloud["instance_id"] = "inst_other"
    path.write_text(json.dumps(document))
    config = V2Config.load()
    assert not config.has_saved_binding and not config.remote_access.vibe_cloud.has_any_credential()
