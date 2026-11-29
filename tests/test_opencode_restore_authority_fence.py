"""An unreadable replacement must not turn a stale native grant into a stop receipt."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from modules.agents.opencode import caller_context as bridge
from storage import message_deliveries as store
from storage.db import create_sqlite_engine
from storage.models import metadata as schema
from tests.test_message_delivery_authority import _seed_session
from tests.test_opencode_restore_polls import ATTEMPT_ID, _build_agent, _make_poll
from tests.test_opencode_server import OpenCodeServerClient, _FakeResponse
from vibe.i18n import t


@pytest.mark.parametrize("case", ["absent", "busy", "still_listed_idle", "malformed", "bad_entry", "request_failed", "not_busy", "rejected", "missing_owner", "successor", "equal_owner", "equal_local"])
def test_failed_restore_publication_observes_only_the_owned_native_turn(tmp_path, monkeypatch, case):
    engine = create_sqlite_engine(tmp_path / "restore.sqlite")
    schema.create_all(engine)
    base, native, logical, token = "ses_authority", "native", "restored", "binding-token"
    owner = {"sub": "caller", "vibe_instance_role": "owner"}
    claims = None if case == "equal_local" else owner if case == "equal_owner" else {}
    with engine.begin() as conn:
        _seed_session(conn)
        row = store.insert_delivery(
            conn, delivery_id="input", session_id=base, priority="p3", state="queued", dispatch_text="test",
            snapshot=store.message_snapshot(scope_id=None, session_id=base, platform="avibe", author="harness",
                source="harness", message_type="harness", text="test",
                metadata={} if claims is None else {"resource_user_context": claims}),
        )
        store.claim_start_batch(conn, turn_id=logical, session_id=base, backend="opencode", deliveries=[row],
                                dispatch_text="test", attempt_id=ATTEMPT_ID)
        turn = store.get_turn(conn, logical)
        assert store.bind_native_start(conn, logical, expected_version=turn["version"], runtime_key="run",
                                       runtime_turn_id=native, native_turn_id=f"opencode:{native}:1")
        assert store.materialize_start_acceptance(conn, turn_id=logical, evidence={"kind": "native_start"})
    monkeypatch.setattr("storage.db.get_cached_sqlite_engine", lambda: engine)
    poll = _make_poll(platform="avibe", base_session_id=base, opencode_session_id=native)
    poll.processing_indicator = {
        "opencode_generation_id": "ocg_test", "delivery_start_attempt_id": ATTEMPT_ID,
        "opencode_caller_binding_token": token,
        "opencode_native_steering": {"target_session_id": base, "logical_turn_id": "missing" if case == "missing_owner" else logical},
    }
    agent, _, removed, _ = _build_agent({native: poll})
    path = tmp_path / "generation.json"
    old_env = {"AVIBE_SESSION_ID": base, "AVIBE_CALLER_REMOTE": "0"} if case == "equal_local" else {
        "AVIBE_SESSION_ID": base, "AVIBE_CALLER_REMOTE": "1", "AVIBE_CALLER_RESOURCE_CONTEXT": json.dumps(owner)}
    for session_id, binding_token in ((native, "successor-token" if case == "successor" else token), ("unrelated", "other-token")):
        assert bridge.bind_session(session_id, None, path=path, base_env={}, working_dir=tmp_path,
                                   extra_env=old_env, binding_token=binding_token)
    initial = json.loads(path.read_text())["sessions"]
    monkeypatch.setattr("modules.agents.opencode.agent.other_runtimes_live_records", lambda: [])
    server = agent._test_server
    server.caller_context_binding_path = lambda: path
    lock = asyncio.Lock()
    agent._session_manager.get_session_lock = lambda key: lock if key == base else pytest.fail("wrong Session")
    attempted, aborts, observations = [], [], []
    def fail_write(file, data):
        assert file == path
        entry = data["sessions"].get(native)
        if entry is not None:  # removal after a confirmed stop is allowed
            attempted.append(bridge.env_authority(entry["env"]))
            raise OSError("publication unavailable")
        original_write(file, data)
    original_write = bridge._write_bindings
    monkeypatch.setattr(bridge, "_write_bindings", fail_write)
    async def abort(session_id, directory):
        assert lock.locked() and (session_id, directory) == (native, poll.working_path)
        aborts.append(session_id)
        return case != "rejected"
    def get(url, *, headers):
        assert url.endswith("/session/status") and lock.locked()
        if not aborts:
            return _FakeResponse(status=200, json_data={} if case == "not_busy" else {native: {"type": "busy"}})
        observations.append(native)
        if case == "request_failed":
            return _FakeResponse(status=503)
        reply = {"absent": {"unrelated": {"type": "busy"}}, "malformed": [], "bad_entry": {"other": {}},
                 "still_listed_idle": {native: {"type": "idle"}}}.get(case, {native: {"type": "busy"}})
        return _FakeResponse(status=200, json_data=reply)
    client = OpenCodeServerClient("http://test.invalid")
    client._get_http_session = AsyncMock(return_value=SimpleNamespace(get=get))
    server.abort_session, server.active_session_statuses = abort, client.active_session_statuses
    notice = AsyncMock()
    monkeypatch.setattr("modules.agents.opencode.agent.emit_replayed_backend_failure", notice)
    # Stop before natural poll completion: that separate terminal event would legitimately remove the file.
    async def observe(poll_info, server):
        await asyncio.Event().wait()
    agent._poll_loop.run_restored_poll_loop = observe
    async def restore():
        await agent.restore_active_polls()
        return json.loads(path.read_text())["sessions"], list(removed)
    after, retired = asyncio.run(restore())
    assert after["unrelated"] == initial["unrelated"]
    if case != "successor":  # Conditional publication need not write over a different token.
        assert len(attempted) >= 3 and all(a.snapshot == claims for a in attempted)
    postcondition = case in ("absent", "busy", "still_listed_idle", "malformed", "bad_entry", "request_failed")
    assert aborts == ([native] if postcondition or case == "rejected" else [])
    if postcondition:
        assert observations
    if case == "absent":
        assert native not in after and retired == [native]
        assert notice.await_args.kwargs["turn_id"] == logical
        assert notice.await_args.kwargs["display_text"] == t("error.opencodeAuthorityStopped", "en")
    else:
        assert after[native] == initial[native] and not retired
        if case.startswith("equal_"):
            notice.assert_not_awaited()
        else:
            assert notice.await_args.kwargs["turn_id"] is None
            assert notice.await_args.kwargs["display_text"] == t("error.opencodeAuthorityUnfenced", "en")
