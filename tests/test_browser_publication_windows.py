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
from vibe import browser_publication_recovery as publication_recovery

pytestmark = pytest.mark.skipif(os.name != "nt", reason="native Windows durability")


def test_publication_sends_only_after_both_windows_evidence_files_are_durable(
    paired_config, monkeypatch, synthetic_custody
) -> None:
    _, lifetime, account = _ordered_publication(monkeypatch)
    events = []
    atomic_write = browser_publication.write_atomic

    def record_write(path, data, **kwargs):
        assert kwargs == {"require_directory_sync": True}
        result = atomic_write(path, data, **kwargs)
        if path in (browser_publication._path(), browser_publication._journal_path()):
            events.append(("durable", path))
        return result

    def record_request(config, method, payload):
        if method == "PUT":
            events.append(("put", None))
        return account.request(config, method, payload)

    monkeypatch.setattr(browser_publication, "write_atomic", record_write)
    monkeypatch.setattr(publication_recovery, "request", record_request)

    _publish(lifetime)

    put_index = events.index(("put", None))
    durable_before_put = {path for event, path in events[:put_index] if event == "durable"}
    assert durable_before_put == {
        browser_publication._path(),
        browser_publication._journal_path(),
    }
    assert len(account.lease_writes) == 1


@pytest.mark.parametrize("failed_evidence", ["witness", "journal"])
def test_publication_refuses_put_when_windows_evidence_is_not_durable(
    paired_config, monkeypatch, synthetic_custody, failed_evidence
) -> None:
    _, lifetime, account = _ordered_publication(monkeypatch)
    _publish(lifetime)

    receipt = identity._key_path().read_bytes()
    assert len(account.lease_writes) == 1
    account.calls.clear()
    atomic_write = browser_publication.write_atomic
    rejected_paths = []
    previous_witness = browser_publication._path().read_bytes()

    def reject_evidence(path, data, **kwargs):
        value = json.loads(data)
        is_updated_witness = (
            failed_evidence == "witness"
            and path == browser_publication._path()
            and value.get("phase") == "blocked"
            and data.encode("utf-8") != previous_witness
        )
        is_put_journal = (
            failed_evidence == "journal"
            and path == browser_publication._journal_path()
            and value.get("put") is not None
        )
        if is_updated_witness or is_put_journal:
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

    monkeypatch.setattr(browser_publication, "write_atomic", reject_evidence)

    with pytest.raises(MobileError, match="instance_eligibility_unavailable"):
        _publish(lifetime, 19112)

    expected = (
        browser_publication._path()
        if failed_evidence == "witness"
        else browser_publication._journal_path()
    )
    assert rejected_paths == [expected]
    assert [method for method, _ in account.calls if method == "PUT"] == []
    assert identity._key_path().read_bytes() == receipt
