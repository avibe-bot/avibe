"""Native Windows durability behavior for ordered browser publication."""

from __future__ import annotations

import json
import os

import pytest

from config import atomic_io
from core.mobile_health_contract import MobileError
from storage import browser_publication
from tests.test_browser_channel_identity import (
    _ordered_publication,
    _publish,
    paired_config,
    synthetic_custody,
)
from vibe import browser_channel_identity as identity

pytestmark = pytest.mark.skipif(os.name != "nt", reason="native Windows durability")


def test_publication_requires_confirmed_windows_journal_durability(
    paired_config, monkeypatch, synthetic_custody
) -> None:
    _, lifetime, account = _ordered_publication(monkeypatch)

    _publish(lifetime)

    receipt = identity._key_path().read_bytes()
    assert len(account.lease_writes) == 1
    account.calls.clear()
    atomic_write = browser_publication.write_atomic
    rejected_paths = []

    def reject_put_journal(path, data, **kwargs):
        value = json.loads(data)
        if value.get("put") is not None:
            assert kwargs == {"require_directory_sync": True}
            rejected_paths.append(path)
            with monkeypatch.context() as fault:
                fault.setattr(
                    atomic_io,
                    "_replace_snapshot_windows_durable",
                    lambda *_: (_ for _ in ()).throw(
                        OSError("injected write-through confirmation failure")
                    ),
                )
                return atomic_write(path, data, **kwargs)
        return atomic_write(path, data, **kwargs)

    monkeypatch.setattr(browser_publication, "write_atomic", reject_put_journal)

    with pytest.raises(MobileError, match="instance_eligibility_unavailable"):
        _publish(lifetime, 19112)

    assert rejected_paths == [browser_publication._path()]
    assert account.calls == []
    assert identity._key_path().read_bytes() == receipt
