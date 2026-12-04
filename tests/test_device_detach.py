"""Ownership boundaries for device erasure. All files, including outsiders, are fixtures."""
import json
import os

import pytest

from storage.device_detach import Detachment, DetachUnavailable, owned_parent


@pytest.mark.parametrize('entry', ['symlink', 'hardlink', 'descendant_link'])
def test_detach_only_this_homes_entries(tmp_path, entry):
    home = tmp_path / 'home'
    outside = tmp_path / 'other'
    home.mkdir()
    outside.mkdir()
    keep = outside / 'keep'
    keep.write_bytes(b'owned by the other home')
    live = home / 'mobile'
    if entry == 'symlink':
        live.symlink_to(outside, target_is_directory=True)
    else:
        live.mkdir()
        if entry == 'hardlink':
            os.link(keep, live / 'file')
        else:
            (live / 'link').symlink_to(outside, target_is_directory=True)
    receipt = Detachment.capture(home)
    receipt.detach(home)
    assert not os.path.lexists(live)
    # Recover with the persisted receipt after a crash immediately after rename.
    resumed = Detachment.from_record(json.loads(json.dumps(receipt.to_record())))
    resumed.detach(home)
    # Cleanup can finish after a new store exists; it never walks the live name.
    live.mkdir()
    (live / 'new').write_bytes(b'next generation')
    resumed.purge(home)
    resumed.purge(home)
    assert (live / 'new').read_bytes() == b'next generation'
    assert keep.read_bytes() == b'owned by the other home'
    assert set(home.iterdir()) == {live}


def test_two_actual_parents_refused_but_a_whole_state_alias_is_one(tmp_path):
    a, b = tmp_path / 'first', tmp_path / 'second'
    a.mkdir()
    b.mkdir()
    for parent in (a, b):
        (parent / 'mobile').mkdir()
        (parent / 'mobile' / 'day').write_text(parent.name)
    registry = b / 'main.sqlite3'
    registry.touch()
    (a / registry.name).symlink_to(registry)
    with pytest.raises(DetachUnavailable):
        owned_parent(a, a / registry.name)
    for parent in (a, b):
        assert (parent / 'mobile' / 'day').read_text() == parent.name
    alias = tmp_path / 'alias'
    alias.symlink_to(b, target_is_directory=True)
    assert owned_parent(alias, alias / registry.name) == b


def test_cleanup_does_not_trust_a_quarantine_name(tmp_path):
    root = tmp_path / 'mobile'
    root.mkdir()
    item = Detachment.capture(tmp_path)
    item.detach(tmp_path)
    detached = tmp_path / ('.device-retired-' + item.token)
    detached.rename(tmp_path / 'original')
    detached.mkdir()
    (detached / 'keep').touch()
    with pytest.raises(DetachUnavailable):
        item.purge(tmp_path)
    assert (detached / 'keep').is_file()
