"""The simple rewrite sink, private state and owner HTTP boundary (PERMISSIONS-013)."""

import asyncio
import errno
import json
import os
import sqlite3
import stat
from contextlib import closing
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

import pytest

from config import paths
from core.handlers.model_hub import source_filter_log as contract
from core.tool_activity import step_id
from storage import source_filter_log as log
from storage.backups import create_sqlite_migration_backup
from tests.test_model_hub_api import _remote_model_hub_client
from tests.test_model_hub_search_chain import answers, wire
from tests.test_model_hub_source_filter import filtered_owner, search
from tests.ui_server_test_helpers import csrf_headers, remote_peer

URL = "/api/settings/experimental/source-filter/log"


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "instance"))
    state = paths.get_state_dir()
    state.mkdir(parents=True, exist_ok=True)
    previous = contract.current_sink()
    contract.set_sink(None)
    yield state / log.FILE_NAME
    contract.set_sink(previous)


@pytest.fixture
def entry():
    return contract.RewriteLogEntry(
        id="r1", created_at=datetime.now(timezone.utc).isoformat(timespec="microseconds"),
        tool="read", hook="after_read", session_id="ses1", turn_id="turn-1",
        call_ref=step_id("msg-1", "call/1"), model="test", effort="low", elapsed_ms=20,
        outcome="rewritten", reason=None, original_text="private-before", rewritten_text="private-after",
        usage={"input_tokens": 90, "output_tokens": 10}, truncated=False,
    )


async def test_lazy_service_scripts_and_empty_owner_operations_create_nothing(tmp_path, isolated, monkeypatch, entry):
    service = filtered_owner(tmp_path)
    answers(monkeypatch, service, wire())
    assert (await search(service))["record"]["sources"]
    log.maintain()
    assert log.list_entries()["count"] == log.delete(None) == 0
    assert log.detail(entry.id) is None
    assert not list(isolated.parent.glob("source-filter-*"))
    # Actual service registration, not a test-injected sink.
    await contract.record_safely(entry)
    assert log.detail(entry.id) == asdict(entry)
    if os.name != "nt":
        assert stat.S_IMODE(isolated.stat().st_mode) == 0o600


async def test_utf8_bounds_and_total_committed_size(isolated, entry, monkeypatch):
    sink = log.SQLiteRewriteLogSink()
    await sink.record(replace(entry, original_text="界" * 333334, rewritten_text="x" * 1000001))
    row = log.detail(entry.id)
    assert row["original_text"] == "界" * 333333 and row["rewritten_text"] == "x" * 1000000
    assert row["truncated"] is True and log.list_entries()["bytes"] == isolated.stat().st_size
    assert log.MAX_BYTES == 50_000_000
    # Exercise the physical bound with small records: out-of-order writes and
    # a middle timestamp force eviction by event time rather than insertion.
    log.delete(None)
    monkeypatch.setattr(log, "MAX_BYTES", 250_000)
    for n in (3, 1, 2):
        when = datetime.now(timezone.utc) - timedelta(hours=4 - n)
        await sink.record(replace(entry, id=str(n), created_at=when.isoformat(), original_text="a" * 100000))
    assert [item["id"] for item in log.list_entries()["entries"]] == ["3", "2"]
    assert isolated.stat().st_size <= 250_000
    log.delete(None)
    assert not isolated.exists()


async def test_concurrent_count_pruning_and_expiry_during_disabled_trace_retention(isolated, entry, monkeypatch):
    from core.controller import Controller
    from storage.importer import ensure_sqlite_state

    ensure_sqlite_state()
    sink = log.SQLiteRewriteLogSink()
    assert log.MAX_ENTRIES == 200 and log.MAX_DAYS == 7
    monkeypatch.setattr(log, "MAX_ENTRIES", 4)
    await asyncio.gather(*(sink.record(replace(entry, id=str(i))) for i in range(6)))
    assert [row["id"] for row in log.list_entries()["entries"]] == ["5", "4", "3", "2"]
    expired = (datetime.now(timezone.utc) - timedelta(days=8)).isoformat()
    await sink.record(replace(entry, id="expired", created_at=expired))
    with closing(sqlite3.connect(isolated)) as db, db:
        assert db.execute("SELECT count(*) FROM rewrites WHERE id = 'expired'").fetchone()[0] == 0
        db.execute("UPDATE rewrites SET created_at = ? WHERE id = '4'", (expired,))
    assert log.detail("4") is None and log.list_entries()["count"] == 3
    controller = Controller.__new__(Controller)
    monkeypatch.setattr(controller, "_agent_events_retention_config", lambda: None)
    assert controller._run_agent_events_retention_pass() == {"status": "disabled"}
    with closing(sqlite3.connect(isolated)) as db:
        assert db.execute("SELECT count(*) FROM rewrites").fetchone()[0] == 3


async def test_corruption_recovery_and_evidence_retention(isolated, tmp_path, entry, caplog):
    evidence = b"not a database: private-before"
    isolated.write_bytes(evidence)
    isolated.chmod(0o600)
    service = filtered_owner(tmp_path)
    assert service.source_filter_status()["hooks"]
    with pytest.raises(log.LogUnavailable):
        log.list_entries()
    assert isolated.read_bytes() == evidence
    log.maintain()
    assert not isolated.exists() and log.list_entries()["bytes"] == len(evidence)
    await contract.current_sink().record(entry)
    assert log.detail(entry.id) == asdict(entry)
    quarantine = isolated.with_name(log.FILE_NAME + ".corrupt")
    assert quarantine.read_bytes() == evidence
    if os.name != "nt":
        assert stat.S_IMODE(quarantine.stat().st_mode) == 0o600
    assert log.list_entries()["bytes"] == isolated.stat().st_size + len(evidence)
    assert "moved aside" in caplog.text and entry.original_text not in caplog.text
    isolated.write_bytes(b"second failure")
    await contract.current_sink().record(entry)
    assert quarantine.read_bytes() == b"second failure"
    assert list(isolated.parent.glob(log.FILE_NAME + ".corrupt*")) == [quarantine]
    expired = (datetime.now(timezone.utc) - timedelta(days=8)).timestamp()
    os.utime(quarantine, (expired, expired))
    log.maintain()
    assert not quarantine.exists() and log.detail(entry.id) == asdict(entry)
    isolated.write_bytes(evidence)
    await contract.current_sink().record(entry)
    assert log.delete(None) == 1 and not quarantine.exists() and not isolated.exists()


def test_owner_clear_removes_corrupt_live_file_and_evidence(tmp_path, isolated, entry):
    client, options = _client(tmp_path, "owner")
    isolated.write_bytes(b"broken SQLite")
    asyncio.run(log.SQLiteRewriteLogSink().record(entry))
    isolated.write_bytes(b"another broken SQLite")
    assert client.delete(URL, **options).status_code == 200
    assert not list(isolated.parent.glob(log.FILE_NAME + "*"))
    assert log.list_entries()["bytes"] == 0


def test_delete_body_without_http1_framing_cannot_clear_log(tmp_path, entry):
    client, options = _client(tmp_path, "owner")
    asyncio.run(log.SQLiteRewriteLogSink().record(entry))

    def without_length(request):
        request.headers.pop("content-length", None)
        request.headers.pop("transfer-encoding", None)

    client._client.event_hooks["request"].append(without_length)
    assert client.delete(URL, json={"id": "other"}, **options).status_code == 400
    assert log.detail(entry.id) == asdict(entry)


@pytest.mark.parametrize("fault", ["locked", "read-only", "full", "missing-dir"])
async def test_unavailable_store_does_not_block_service_or_call(tmp_path, isolated, monkeypatch, entry, caplog, fault):
    await log.SQLiteRewriteLogSink().record(entry)
    with closing(sqlite3.connect(isolated)) as db, monkeypatch.context() as patch:
        if fault == "locked":
            db.execute("BEGIN EXCLUSIVE")
        elif fault == "read-only":
            isolated.chmod(0o400)
        elif fault == "full":
            def full(*args, **kwargs):
                raise OSError(errno.ENOSPC, entry.original_text)

            patch.setattr(log, "_open_lock", full)
        else:
            patch.setattr(paths, "get_state_dir", lambda: tmp_path / "missing")
        service = filtered_owner(tmp_path)
        assert service.source_filter_status()["hooks"]
        await contract.current_sink().record(replace(entry, id="lost"))
        log.maintain()
        answers(monkeypatch, service, wire())
        assert (await search(service))["record"]["sources"][0]["url"] == "https://example.test/a"
        assert "rewrite log unavailable" in caplog.text and entry.original_text not in caplog.text
        isolated.chmod(0o600)
    assert not (tmp_path / "missing").exists()
    assert log.detail(entry.id) and not log.detail("lost")
    assert not list(isolated.parent.glob("*.corrupt*"))


async def test_approximate_match_requires_unique_candidate_near_completion(entry):
    sink = log.SQLiteRewriteLogSink()
    item = replace(entry, call_ref=None, elapsed_ms=90_000)
    await sink.record(item)
    assert log.by_call("ses1", None, "read", item.created_at)["entry"] is None
    completion = (datetime.fromisoformat(item.created_at) + timedelta(seconds=90)).isoformat()
    assert log.by_call("ses1", None, "read", completion)["entry"]["id"] == item.id
    await sink.record(replace(item, id="r2"))
    assert log.by_call("ses1", None, "read", completion) == {"entry": None, "match": None}


async def test_managed_backup_never_copies_private_history(isolated, entry):
    await log.SQLiteRewriteLogSink().record(entry)
    assert entry.original_text.encode() in isolated.read_bytes()
    primary = paths.get_sqlite_state_path()
    with closing(sqlite3.connect(primary)) as db, db:
        db.execute("CREATE TABLE sentinel (value TEXT)")
    backup = create_sqlite_migration_backup(primary)
    assert (backup / "vibe.sqlite").exists()
    for file in backup.rglob("*"):
        if file.is_file():
            assert not file.name.startswith("source-filter-")
            assert entry.original_text.encode() not in file.read_bytes()


def _client(tmp_path, role):
    client, origin = _remote_model_hub_client(tmp_path, role=role)
    return client, {"base_url": origin, "environ_base": remote_peer(), "headers": csrf_headers(client, base_url=origin)}


@pytest.mark.parametrize("role", ["viewer"])
def test_non_owner_refused_before_lookup_or_delete(tmp_path, entry, role):
    client, options = _client(tmp_path, role)
    asyncio.run(log.SQLiteRewriteLogSink().record(entry))
    for method, path in ((client.get, ""), (client.get, "/r1"), (client.get, "/by-call"),
                         (client.delete, "/r1"), (client.delete, "")):
        response = method(URL + path, **options)
        assert response.status_code == 403 and entry.original_text.encode() not in response.content
    assert log.detail("r1") == asdict(entry)


@pytest.mark.parametrize("role", ["owner", "member"])
def test_owner_pages_call_links_detail_and_deletion(tmp_path, entry, isolated, role):
    client, options = _client(tmp_path, role)
    sink = log.SQLiteRewriteLogSink()
    for item in (entry, replace(entry, id="r2", call_ref=None),
                 replace(entry, id="r3", outcome="unchanged", tool="bash", session_id="ses2", call_ref=None)):
        asyncio.run(sink.record(item))

    def get(suffix="", **params):
        response = client.get(URL + suffix + "?" + urlencode(params), **options)
        assert response.status_code == 200 and response.headers["cache-control"] == "private, no-store"
        data = response.get_json()
        if suffix in ("", "/by-call"):
            assert "private-" not in json.dumps(data) and "_text" not in json.dumps(data)
        return data

    page = get(limit=1, tool="read", outcome="rewritten", session_id="ses1")
    assert page["entries"][0]["id"] == "r2" and page["next_cursor"]
    assert (page["count"], page["bytes"], page["max_entries"], page["max_days"]) == (3, isolated.stat().st_size, 200, 7)
    assert get("/r1")["entry"] == asdict(entry)
    assert get(tool="bash")["entries"][0]["id"] == "r3"
    assert not get(outcome="failed_passed")["entries"] and not get(session_id="other")["entries"]
    assert get("/by-call", session_id="ses1", call_ref=entry.call_ref)["match"] == "exact"
    assert get("/by-call", session_id="ses2", call_ref=entry.call_ref)["entry"] is None
    nearby = get("/by-call", session_id="ses1", tool="read", at=entry.created_at)
    assert nearby["match"] == "approximate" and nearby["entry"]["id"] == "r2"
    assert client.get(URL + "?cursor=bad", **options).status_code == 400
    assert client.delete(URL + "?tool=read", **options).status_code == 400
    assert client.delete(URL, json={"id": "r2"}, **options).status_code == 400
    assert client.delete(URL, base_url=options["base_url"], environ_base=remote_peer()).status_code == 403
    assert client.delete(URL + "/r2", **options).get_json()["deleted"] == 1
    next_page = get(cursor=page["next_cursor"])
    assert [row["id"] for row in next_page["entries"]] == ["r1"] and next_page["next_cursor"] is None
    assert client.delete(URL + "/r2", **options).status_code == 404
    assert client.get(URL + "/r2", **options).status_code == 404
    assert client.delete(URL, **options).get_json()["deleted"] == 2
    assert client.delete(URL, **options).get_json()["deleted"] == 0
    assert get()["entries"] == []
    asyncio.run(sink.record(entry))
    isolated.chmod(0o400)
    try:
        error = client.get(URL, **options)
        assert error.status_code == 503 and error.get_json()["error"] == "source_filter_log_unavailable"
    finally:
        isolated.chmod(0o600)
