"""Focused tests for bounded off-loop retention of agent_core/jobs and agent_core/prompts."""

from __future__ import annotations

import asyncio
import json
import os
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event, select

from core import controller as controller_module
from core.agent_core.tools import jobs as jobs_module
from core.agent_core.tools.jobs import (
    FINISHED_JOB_RETENTION_S,
    LocalJobHost,
    prune_finished_jobs,
)
from core.controller import Controller, _run_agent_core_disk_retention_pass
from modules.agents.vibey.prompt_snapshot import (
    SnapshotStore,
    prune_prompt_snapshots,
)
from storage import db as sqlite_db
from storage.models import agent_events, agent_sessions, metadata, run_definitions
from storage.payload_blobs import compact_tool_result


def _make_job_dir(
    root: Path,
    name: str,
    mtime: float,
    *,
    exited: bool = True,
    pid: int | None = None,
    output_bytes: bytes = b"hello output\n",
    extra_meta: dict | None = None,
) -> int:
    job_dir = root / name
    job_dir.mkdir(parents=True, exist_ok=True)
    meta = {
        "version": 1,
        "job_id": name,
        "session_id": "ses_test",
        "response_id": "resp_1",
        "response_seq": 1,
        "tool_call_id": f"call_{name}",
    }
    if extra_meta:
        meta.update(extra_meta)
    (job_dir / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    (job_dir / "decision").write_text("go\n", encoding="utf-8")
    (job_dir / "output.log").write_bytes(output_bytes)
    if exited:
        (job_dir / "exit").write_text("0\n", encoding="utf-8")
    if pid is not None:
        (job_dir / "pid").write_text(f"{pid}\n", encoding="utf-8")

    total = 0
    for child in job_dir.iterdir():
        os.utime(child, (mtime, mtime))
        total += child.stat().st_size
    return total


def _make_prompt_dir(
    prompts_dir: Path,
    session_id: str,
    mtime: float,
    *,
    payload_size: int = 128,
) -> int:
    session_dir = prompts_dir / session_id
    session_dir.mkdir(parents=True, exist_ok=True)
    snap = session_dir / "snapshot.json"
    pend = session_dir / "pending.json"
    snap.write_text(json.dumps({"version": 1, "pad": "x" * payload_size}), encoding="utf-8")
    pend.write_text(json.dumps({"version": 1, "components": []}), encoding="utf-8")
    total = 0
    for child in (snap, pend):
        os.utime(child, (mtime, mtime))
        total += child.stat().st_size
    return total


def test_default_finished_job_retention_is_24_hours_with_2048_pass_batch() -> None:
    import inspect

    assert FINISHED_JOB_RETENTION_S == 24 * 3600
    assert inspect.signature(prune_finished_jobs).parameters["max_entries_per_pass"].default == 2048


def test_prune_finished_jobs_deletes_old_terminal_and_preserves_live_recent_and_unsettled(
    tmp_path: Path, monkeypatch
) -> None:
    jobs_dir = tmp_path / "jobs"
    jobs_dir.mkdir()
    now = 1_800_000_000.0
    old_mtime = now - 73 * 3600
    recent_mtime = now - 12 * 3600

    old_bytes = _make_job_dir(jobs_dir, "job_old01", old_mtime, output_bytes=b"a" * 4096)
    _make_job_dir(jobs_dir, "job_recent01", recent_mtime)
    _make_job_dir(jobs_dir, "job_livepid01", old_mtime, exited=False, pid=os.getpid())
    _make_job_dir(jobs_dir, "job_livecand01", old_mtime, exited=True)
    _make_job_dir(jobs_dir, "job_unsettled01", old_mtime, exited=True)
    _make_job_dir(jobs_dir, "job_watched01", old_mtime, exited=True)

    # Mock live_job_candidates to include job_livecand01.
    canonical_live = str((jobs_dir / "job_livecand01").resolve())
    monkeypatch.setattr(jobs_module, "live_job_candidates", lambda _dirs: {canonical_live})

    stats = prune_finished_jobs(
        jobs_dir,
        max_age_seconds=72 * 3600,
        max_entries_per_pass=50,
        settled=lambda meta: meta["job_id"] != "job_unsettled01",
        unsettled_watches=lambda names: {"job_watched01"}.intersection(names),
        now=now,
    )

    assert stats.deleted == 1
    assert stats.bytes_reclaimed == old_bytes
    assert stats.skipped_recent == 1
    assert stats.skipped_live == 2
    assert stats.skipped_unsettled == 1
    assert stats.skipped_watch_owned == 1
    assert stats.has_more is False
    assert not (jobs_dir / "job_old01").exists()
    for preserved in ("job_recent01", "job_livepid01", "job_livecand01", "job_unsettled01", "job_watched01"):
        assert (jobs_dir / preserved).is_dir()


def test_prune_finished_jobs_never_follows_symlinks_or_touches_non_job_files(tmp_path: Path, monkeypatch) -> None:
    jobs_dir = tmp_path / "jobs"
    jobs_dir.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_secret = outside / "secret.txt"
    outside_secret.write_text("keep-me", encoding="utf-8")

    now = 1_800_000_000.0
    old_mtime = now - 96 * 3600
    os.utime(outside_secret, (old_mtime, old_mtime))

    # Non-job user files and wrapper dir must never be touched.
    user_file = jobs_dir / "notes.txt"
    user_file.write_text("user notes", encoding="utf-8")
    os.utime(user_file, (old_mtime, old_mtime))
    wrapper_dir = jobs_dir / "wrapper"
    wrapper_dir.mkdir()
    (wrapper_dir / "job_wrapper.py").write_text("# wrapper", encoding="utf-8")

    # Top-level symlink named job_* pointing outside jobs_dir.
    top_link = jobs_dir / "job_symlinktop"
    top_link.symlink_to(outside, target_is_directory=True)

    # Real job_* dir containing a symlink pointing to outside file.
    _make_job_dir(jobs_dir, "job_symlinkinner", old_mtime)
    (jobs_dir / "job_symlinkinner" / "escape.log").symlink_to(outside_secret)

    # Valid old job to confirm pruning still runs cleanly.
    valid_bytes = _make_job_dir(jobs_dir, "job_valid01", old_mtime)

    monkeypatch.setattr(jobs_module, "live_job_candidates", lambda _dirs: set())

    stats = prune_finished_jobs(
        jobs_dir,
        settled=lambda _meta: True,
        max_age_seconds=72 * 3600,
        max_entries_per_pass=50,
        now=now,
    )

    assert stats.deleted == 1
    assert stats.bytes_reclaimed == valid_bytes
    assert stats.skipped_invalid >= 2
    assert not (jobs_dir / "job_valid01").exists()
    assert user_file.read_text(encoding="utf-8") == "user notes"
    assert (wrapper_dir / "job_wrapper.py").is_file()
    assert top_link.is_symlink()
    assert (jobs_dir / "job_symlinkinner").is_dir()
    assert outside_secret.read_text(encoding="utf-8") == "keep-me"

    # Symlinked jobs_dir root itself is refused fail-closed.
    root_link = tmp_path / "jobs_link"
    root_link.symlink_to(outside, target_is_directory=True)
    link_stats = prune_finished_jobs(root_link, settled=lambda _meta: True, max_age_seconds=0, now=now)
    assert link_stats.deleted == 0
    assert outside_secret.exists()


def test_prune_finished_jobs_caps_per_pass_and_drains_with_has_more(tmp_path: Path, monkeypatch) -> None:
    jobs_dir = tmp_path / "jobs"
    jobs_dir.mkdir()
    now = 1_800_000_000.0
    old_mtime = now - 80 * 3600
    for idx in range(7):
        _make_job_dir(jobs_dir, f"job_batch{idx:02d}", old_mtime)

    monkeypatch.setattr(jobs_module, "live_job_candidates", lambda _dirs: set())

    pass1 = prune_finished_jobs(
        jobs_dir, settled=lambda _meta: True, max_age_seconds=72 * 3600, max_entries_per_pass=3, now=now
    )
    assert pass1.scanned == 3
    assert pass1.deleted == 3
    assert pass1.has_more is True

    pass2 = prune_finished_jobs(
        jobs_dir, settled=lambda _meta: True, max_age_seconds=72 * 3600, max_entries_per_pass=3, now=now
    )
    assert pass2.scanned == 3
    assert pass2.deleted == 3
    assert pass2.has_more is True

    pass3 = prune_finished_jobs(
        jobs_dir, settled=lambda _meta: True, max_age_seconds=72 * 3600, max_entries_per_pass=3, now=now
    )
    assert pass3.scanned == 1
    assert pass3.deleted == 1
    assert pass3.has_more is False

    remaining = [p.name for p in jobs_dir.iterdir() if p.name.startswith("job_")]
    assert remaining == []


def test_prune_finished_jobs_requires_settled_predicate_and_fails_closed(tmp_path: Path, monkeypatch) -> None:
    jobs_dir = tmp_path / "jobs"
    jobs_dir.mkdir()
    now = 1_800_000_000.0
    _make_job_dir(jobs_dir, "job_old01", now - 96 * 3600)
    monkeypatch.setattr(jobs_module, "live_job_candidates", lambda _dirs: set())

    with pytest.raises(TypeError):
        prune_finished_jobs(jobs_dir, max_age_seconds=72 * 3600, now=now)  # type: ignore[call-arg]

    stats = prune_finished_jobs(jobs_dir, settled=None, max_age_seconds=72 * 3600, now=now)  # type: ignore[arg-type]
    assert stats.deleted == 0
    assert (jobs_dir / "job_old01").is_dir()


def test_interleaved_local_job_host_and_prune_finished_jobs_share_discovery_state(
    tmp_path: Path, monkeypatch
) -> None:
    jobs_dir = tmp_path / "jobs"
    jobs_dir.mkdir()
    now = 1_800_000_000.0
    old_mtime = now - 96 * 3600
    expected = {f"job_share{idx:02d}" for idx in range(9)}
    for name in expected:
        _make_job_dir(jobs_dir, name, old_mtime)

    canonical_root = jobs_dir.resolve()
    real_scandir = os.scandir
    root_scandir_calls = 0

    def _counted_scandir(path):
        nonlocal root_scandir_calls
        if isinstance(path, (str, Path)) and Path(path) == canonical_root:
            root_scandir_calls += 1
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", _counted_scandir)
    monkeypatch.setattr(jobs_module, "_PRUNE_SCAN_PAGE", 3)
    monkeypatch.setattr(jobs_module, "live_job_candidates", lambda _dirs: set())

    # VibeyAgent-style host starts multi-page discovery (page 1 of 3).
    host_a = LocalJobHost(str(jobs_dir))
    assert host_a.prepare_prune() is False
    build_path = jobs_dir / ".prune-build"
    assert build_path.is_file()
    initial_inode = build_path.stat().st_ino
    assert str(canonical_root) in jobs_module._PRUNE_DISCOVERY

    # A second host instance continues page 2 on the exact same .prune-build inode without resetting it.
    host_b = LocalJobHost(str(jobs_dir))
    assert host_b.prepare_prune() is False
    assert build_path.stat().st_ino == initial_inode
    assert root_scandir_calls == 1

    # Controller-style prune_finished_jobs finishes discovery using the same shared scanner and drains page 1.
    pass1 = prune_finished_jobs(
        jobs_dir,
        settled=lambda _meta: True,
        max_age_seconds=72 * 3600,
        max_entries_per_pass=5,
        now=now,
    )
    assert root_scandir_calls == 1
    assert str(canonical_root) not in jobs_module._PRUNE_DISCOVERY
    assert pass1.deleted == 5
    assert pass1.has_more is True

    # Remaining 4 jobs drain cleanly from the shared worklist.
    pass2 = prune_finished_jobs(
        jobs_dir,
        settled=lambda _meta: True,
        max_age_seconds=72 * 3600,
        max_entries_per_pass=5,
        now=now,
    )
    assert root_scandir_calls == 1
    assert pass2.deleted == 4
    assert pass2.has_more is False
    assert [p.name for p in jobs_dir.iterdir() if p.name.startswith("job_")] == []


def test_prune_prompt_snapshots_preserves_active_recent_and_keep_recent_sessions(tmp_path: Path) -> None:
    prompts_dir = tmp_path / "prompts"
    prompts_dir.mkdir()
    now = 1_800_000_000.0

    # Active old session: must be preserved despite age and outside top keep_recent.
    _make_prompt_dir(prompts_dir, "ses_active_old", now - 40 * 86400)
    # Recent session (<14d): must be preserved.
    _make_prompt_dir(prompts_dir, "ses_recent", now - 5 * 86400)
    # Old sessions ranked by age; keep_recent_sessions=2 preserves the 2 newest overall (ses_recent + ses_old_newest).
    _make_prompt_dir(prompts_dir, "ses_old_newest", now - 15 * 86400)
    stale1_bytes = _make_prompt_dir(prompts_dir, "ses_stale_1", now - 25 * 86400, payload_size=256)
    stale2_bytes = _make_prompt_dir(prompts_dir, "ses_stale_2", now - 35 * 86400, payload_size=512)
    stale3_bytes = _make_prompt_dir(prompts_dir, "ses_stale_3", now - 45 * 86400, payload_size=1024)

    # First bounded pass (cap=2): deletes the 2 oldest stale snapshots first (stale_3, stale_2).
    pass1 = prune_prompt_snapshots(
        prompts_dir,
        active_session_ids={"ses_active_old"},
        max_age_seconds=14 * 86400,
        keep_recent_sessions=2,
        max_entries_per_pass=2,
        now=now,
    )
    assert pass1.deleted == 2
    assert pass1.bytes_reclaimed == stale3_bytes + stale2_bytes
    assert pass1.skipped_active == 1
    assert pass1.skipped_recent == 1
    assert pass1.skipped_kept == 1
    assert pass1.has_more is True
    assert not (prompts_dir / "ses_stale_3").exists()
    assert not (prompts_dir / "ses_stale_2").exists()
    assert (prompts_dir / "ses_stale_1").is_dir()

    # Second pass via SnapshotStore.prune() drains the last stale snapshot.
    pass2 = SnapshotStore(tmp_path).prune(
        active_session_ids={"ses_active_old"},
        max_age_seconds=14 * 86400,
        keep_recent_sessions=2,
        max_entries_per_pass=2,
        now=now,
    )
    assert pass2.deleted == 1
    assert pass2.bytes_reclaimed == stale1_bytes
    assert pass2.has_more is False
    assert not (prompts_dir / "ses_stale_1").exists()
    for kept in ("ses_active_old", "ses_recent", "ses_old_newest"):
        assert (prompts_dir / kept).is_dir()


def test_prune_prompt_snapshots_never_follows_symlinks_or_unexpected_entries(tmp_path: Path) -> None:
    prompts_dir = tmp_path / "prompts"
    prompts_dir.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    secret = outside / "snapshot.json"
    secret.write_text("do-not-delete", encoding="utf-8")

    now = 1_800_000_000.0
    old_mtime = now - 30 * 86400
    os.utime(secret, (old_mtime, old_mtime))

    # Top-level symlink, unexpected file, dir with unexpected user file, and dir with nested symlink.
    (prompts_dir / "ses_link").symlink_to(outside, target_is_directory=True)
    stray = prompts_dir / "notes.txt"
    stray.write_text("stray", encoding="utf-8")
    _make_prompt_dir(prompts_dir, "ses_with_extra", old_mtime)
    extra = prompts_dir / "ses_with_extra" / "user_data.txt"
    extra.write_text("important", encoding="utf-8")
    os.utime(extra, (old_mtime, old_mtime))
    _make_prompt_dir(prompts_dir, "ses_with_link", old_mtime)
    (prompts_dir / "ses_with_link" / "pending.json").unlink()
    (prompts_dir / "ses_with_link" / "pending.json").symlink_to(secret)

    stale_bytes = _make_prompt_dir(prompts_dir, "ses_valid_old", old_mtime)

    stats = prune_prompt_snapshots(
        prompts_dir,
        max_age_seconds=14 * 86400,
        keep_recent_sessions=0,
        max_entries_per_pass=20,
        now=now,
    )
    assert stats.deleted == 1
    assert stats.bytes_reclaimed == stale_bytes
    assert stats.skipped_invalid == 4
    assert not (prompts_dir / "ses_valid_old").exists()
    assert (prompts_dir / "ses_link").is_symlink()
    assert stray.read_text(encoding="utf-8") == "stray"
    assert extra.read_text(encoding="utf-8") == "important"
    assert (prompts_dir / "ses_with_link").is_dir()
    assert secret.read_text(encoding="utf-8") == "do-not-delete"


def test_controller_periodic_cleanup_runs_disk_retention_off_loop_with_adaptive_throttle(monkeypatch) -> None:
    controller = object.__new__(Controller)
    controller.config = SimpleNamespace(claude=SimpleNamespace(idle_timeout_seconds=0), codex=None)
    controller.session_handler = SimpleNamespace(
        evict_idle_sessions=AsyncMock(),
        reap_orphaned_claude_sessions=AsyncMock(),
    )
    vibey_stub = SimpleNamespace(_runtimes={"ses_in_flight": object()})
    controller.agent_service = SimpleNamespace(agents={"vibey": vibey_stub}, retry_pending=AsyncMock())
    controller._maybe_cleanup_vault_wal = AsyncMock()

    # Sweep 1 (t=100): runs -> returns has_more=True (switches to 5m backlog cadence)
    # Sweep 2 (t=350): +250s < 300s -> skipped
    # Sweep 3 (t=400): +300s >= 300s -> runs -> returns has_more=False (returns to 30m cadence)
    # Sweep 4 (t=1000): +600s < 1800s -> skipped
    # Sweep 5 (t=2200): +1800s >= 1800s -> runs -> returns has_more=False
    sweep_times = [100.0, 350.0, 400.0, 1000.0, 2200.0]
    outcomes = [True, False, False]
    current_time = sweep_times[0]
    monkeypatch.setattr(controller_module.time, "monotonic", lambda: current_time)
    monkeypatch.setattr(sqlite_db, "checkpoint_sqlite_wal", lambda: None)

    loop_thread_id: int | None = None
    calls: list[tuple[int, frozenset[str]]] = []

    def _fake_retention(*, in_flight_sessions=frozenset()):
        calls.append((threading.get_ident(), frozenset(in_flight_sessions)))
        return outcomes[len(calls) - 1]

    monkeypatch.setattr(controller_module, "_run_agent_core_disk_retention_pass", _fake_retention)

    sweeps = 0

    async def _fake_sleep(_seconds):
        nonlocal sweeps, loop_thread_id, current_time
        if loop_thread_id is None:
            loop_thread_id = threading.get_ident()
        if sweeps >= len(sweep_times):
            raise asyncio.CancelledError
        current_time = sweep_times[sweeps]
        sweeps += 1

    monkeypatch.setattr(controller_module.asyncio, "sleep", _fake_sleep)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(Controller.periodic_cleanup(controller))

    assert len(calls) == 3
    assert loop_thread_id is not None
    assert all(tid != loop_thread_id for tid, _ in calls)
    assert all(sessions == frozenset({"ses_in_flight"}) for _, sessions in calls)
    assert controller._last_agent_core_disk_retention_at == 2200.0
    assert controller._agent_core_disk_retention_has_more is False


def test_controller_disk_retention_skips_shutdown_and_propagates_cancellation(monkeypatch) -> None:
    controller = object.__new__(Controller)
    controller._shutdown_requested = True

    called = False

    def _fake_retention(*, in_flight_sessions=frozenset()):
        nonlocal called
        called = True
        return False

    monkeypatch.setattr(controller_module, "_run_agent_core_disk_retention_pass", _fake_retention)
    asyncio.run(Controller._maybe_prune_agent_core_disk(controller))
    assert called is False

    # Cancellation during off-loop execution must propagate cleanly out of periodic_cleanup.
    controller._shutdown_requested = False
    controller.config = SimpleNamespace(claude=SimpleNamespace(idle_timeout_seconds=0), codex=None)
    controller.session_handler = SimpleNamespace(
        evict_idle_sessions=AsyncMock(),
        reap_orphaned_claude_sessions=AsyncMock(),
    )
    controller.agent_service = SimpleNamespace(agents={}, retry_pending=AsyncMock())
    controller._maybe_cleanup_vault_wal = AsyncMock()
    monkeypatch.setattr(sqlite_db, "checkpoint_sqlite_wal", lambda: None)

    async def _fake_sleep(_seconds):
        return None

    async def _raise_cancelled(*_args, **_kwargs):
        raise asyncio.CancelledError

    monkeypatch.setattr(controller_module.asyncio, "sleep", _fake_sleep)
    monkeypatch.setattr(controller_module.asyncio, "to_thread", _raise_cancelled)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(Controller.periodic_cleanup(controller))


def test_run_agent_core_disk_retention_pass_enforces_j5_and_protects_running_and_pinned_sessions(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True)
    db_path = state_dir / "vibe.sqlite"

    engine = sqlite_db.create_sqlite_engine(db_path)
    metadata.create_all(engine)

    now_iso = "2026-12-15T00:00:00Z"
    with engine.begin() as conn:
        # Insert sessions: running, pinned, and old idle.
        for sid, agent_status, pinned in (
            ("ses_running", "running", 0),
            ("ses_pinned", "idle", 1),
            ("ses_idle_old", "idle", 0),
        ):
            conn.execute(
                agent_sessions.insert().values(
                    id=sid,
                    scope_id=None,
                    agent_id=None,
                    agent_name="vibey",
                    agent_backend="vibey",
                    agent_variant="vibey",
                    session_anchor=f"anchor_{sid}",
                    native_session_id=f"native_{sid}",
                    status="active",
                    visibility="foreground",
                    pinned=pinned,
                    agent_status=agent_status,
                    metadata_json="{}",
                    created_at=now_iso,
                    updated_at=now_iso,
                )
            )
        # Insert committed tool_result for job_settled and job_watched (not for job_unsettled).
        for idx, call_id in enumerate(("call_job_settled01", "call_job_watched01"), start=2):
            conn.execute(
                agent_events.insert().values(
                    id=f"evt_{idx}",
                    session_id="ses_idle_old",
                    platform="avibe",
                    context_seq=idx,
                    event_type="tool_result",
                    visibility="context",
                    content_json=json.dumps(
                        {
                            "version": 1,
                            "message": {
                                "role": "tool_result",
                                "tool_call_id": call_id,
                                "tool_name": "bash",
                                "content": [],
                                "is_error": False,
                            },
                            "details": {},
                        }
                    ),
                    metadata_json="{}",
                    created_at=now_iso,
                    updated_at=now_iso,
                )
            )
        # A committed result settles the job without fetching its archived content.
        settled = agent_events.c.id == "evt_2"
        payload = json.loads(conn.execute(select(agent_events.c.content_json).where(settled)).scalar_one())
        payload["message"]["content"] = [{"type": "text", "text": "x" * 8192}]
        compacted = compact_tool_result(conn, json.dumps(payload), created_at=now_iso)
        assert compacted is not None
        conn.execute(agent_events.update().where(settled).values(content_json=compacted[0]))
        # Insert an unreleased Watch owning job_watched01.
        conn.execute(
            run_definitions.insert().values(
                id="wch_1",
                definition_type="watch",
                name="job watch",
                enabled=1,
                shell_command="true",
                prompt="done",
                timeout_seconds=60,
                metadata_json=json.dumps({"watch_target": {"kind": "job", "job_id": "job_watched01"}}),
                created_at=now_iso,
                updated_at=now_iso,
            )
        )
    engine.dispose()

    jobs_dir = state_dir / "agent_core" / "jobs"
    prompts_dir = state_dir / "agent_core" / "prompts"
    old_job_mtime = time.time() - 96 * 3600
    old_prompt_mtime = time.time() - 30 * 86400

    for jid in ("job_settled01", "job_unsettled01", "job_watched01"):
        _make_job_dir(
            jobs_dir,
            jid,
            old_job_mtime,
            extra_meta={"session_id": "ses_idle_old", "response_seq": 1, "tool_call_id": f"call_{jid}"},
        )

    for sid in ("ses_running", "ses_pinned", "ses_in_flight", "ses_idle_old"):
        _make_prompt_dir(prompts_dir, sid, old_prompt_mtime)

    monkeypatch.setattr(jobs_module, "live_job_candidates", lambda _dirs: set())
    # Keep 0 recent sessions for this test so only active/running/pinned protection decides.
    real_prune_prompts = prune_prompt_snapshots
    monkeypatch.setattr(
        "modules.agents.vibey.prompt_snapshot.prune_prompt_snapshots",
        lambda d, **kw: real_prune_prompts(d, **{**kw, "keep_recent_sessions": 0}),
    )

    reader = sqlite_db.get_cached_sqlite_engine(db_path, read_only=True)
    probes = []
    statements = []

    @event.listens_for(reader, "before_cursor_execute")
    def record(conn, _cursor, sql, _params, *_):
        statements.append(sql)
        if "FROM agent_events" in sql:
            probes.append((conn, conn.connection.driver_connection.in_transaction))

    try:
        has_more = _run_agent_core_disk_retention_pass(in_flight_sessions=frozenset({"ses_in_flight"}))
    finally:
        event.remove(reader, "before_cursor_execute", record)
        sqlite_db.dispose_cached_sqlite_engines(db_path)

    assert len(probes) >= 2 and set(probes) == {(probes[0][0], False)}
    assert not any("SAVEPOINT" in sql or ("payload_blobs" in sql and "data" in sql.lower()) for sql in statements)

    assert has_more is False
    # J5: only settled & non-watch-owned job is deleted.
    assert not (jobs_dir / "job_settled01").exists()
    assert (jobs_dir / "job_unsettled01").is_dir()
    assert (jobs_dir / "job_watched01").is_dir()
    # Prompts: running, pinned, and in-flight sessions preserved; old idle session pruned.
    assert not (prompts_dir / "ses_idle_old").exists()
    assert (prompts_dir / "ses_running").is_dir()
    assert (prompts_dir / "ses_pinned").is_dir()
    assert (prompts_dir / "ses_in_flight").is_dir()


def test_run_agent_core_disk_retention_pass_fails_closed_when_sqlite_missing_or_unreadable(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    state_dir = tmp_path / "state"
    jobs_dir = state_dir / "agent_core" / "jobs"
    prompts_dir = state_dir / "agent_core" / "prompts"

    old_job_mtime = time.time() - 96 * 3600
    old_prompt_mtime = time.time() - 30 * 86400
    _make_job_dir(jobs_dir, "job_missingdb01", old_job_mtime)
    _make_prompt_dir(prompts_dir, "ses_missingdb01", old_prompt_mtime)

    monkeypatch.setattr(jobs_module, "live_job_candidates", lambda _dirs: set())
    real_prune_prompts = prune_prompt_snapshots
    monkeypatch.setattr(
        "modules.agents.vibey.prompt_snapshot.prune_prompt_snapshots",
        lambda d, **kw: real_prune_prompts(d, **{**kw, "keep_recent_sessions": 0}),
    )

    # (a) Missing vibe.sqlite: fail closed with zero deletions for both jobs and prompts.
    assert _run_agent_core_disk_retention_pass() is False
    assert (jobs_dir / "job_missingdb01").is_dir()
    assert (prompts_dir / "ses_missingdb01").is_dir()

    # (b) Present vibe.sqlite but get_cached_sqlite_engine raises: fail closed with zero deletions.
    db_path = state_dir / "vibe.sqlite"
    db_path.write_bytes(b"")
    monkeypatch.setattr(
        sqlite_db,
        "get_cached_sqlite_engine",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("db locked")),
    )
    assert _run_agent_core_disk_retention_pass() is False
    assert (jobs_dir / "job_missingdb01").is_dir()
    assert (prompts_dir / "ses_missingdb01").is_dir()


@pytest.mark.parametrize("failure_mode", ["has_call_instance_result", "unsettled_job_watches", "agent_sessions"])
def test_run_agent_core_disk_retention_pass_fails_closed_on_mid_pass_query_errors(
    tmp_path: Path, monkeypatch, failure_mode: str
) -> None:
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True)
    db_path = state_dir / "vibe.sqlite"

    engine = sqlite_db.create_sqlite_engine(db_path)
    metadata.create_all(engine)
    now_iso = "2026-12-15T00:00:00Z"
    with engine.begin() as conn:
        conn.execute(
            agent_sessions.insert().values(
                id="ses_idle_old",
                scope_id=None,
                agent_id=None,
                agent_name="vibey",
                agent_backend="vibey",
                agent_variant="vibey",
                session_anchor="anchor_ses_idle_old",
                native_session_id="native_ses_idle_old",
                status="active",
                visibility="foreground",
                pinned=0,
                agent_status="idle",
                metadata_json="{}",
                created_at=now_iso,
                updated_at=now_iso,
            )
        )
        conn.execute(
            agent_events.insert().values(
                id="evt_settled",
                session_id="ses_idle_old",
                platform="avibe",
                context_seq=2,
                event_type="tool_result",
                visibility="context",
                content_json=json.dumps(
                    {
                        "version": 1,
                        "message": {
                            "role": "tool_result",
                            "tool_call_id": "call_job_settled01",
                            "tool_name": "bash",
                            "content": [],
                            "is_error": False,
                        },
                        "details": {},
                    }
                ),
                metadata_json="{}",
                created_at=now_iso,
                updated_at=now_iso,
            )
        )
    engine.dispose()

    jobs_dir = state_dir / "agent_core" / "jobs"
    prompts_dir = state_dir / "agent_core" / "prompts"
    _make_job_dir(
        jobs_dir,
        "job_settled01",
        time.time() - 96 * 3600,
        extra_meta={"session_id": "ses_idle_old", "response_seq": 1, "tool_call_id": "call_job_settled01"},
    )
    _make_prompt_dir(prompts_dir, "ses_idle_old", time.time() - 30 * 86400)

    monkeypatch.setattr(jobs_module, "live_job_candidates", lambda _dirs: set())
    real_prune_prompts = prune_prompt_snapshots
    monkeypatch.setattr(
        "modules.agents.vibey.prompt_snapshot.prune_prompt_snapshots",
        lambda d, **kw: real_prune_prompts(d, **{**kw, "keep_recent_sessions": 0}),
    )

    if failure_mode == "has_call_instance_result":
        monkeypatch.setattr(
            "storage.agent_transcript.has_call_instance_result",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("sqlite busy")),
        )
    elif failure_mode == "unsettled_job_watches":
        monkeypatch.setattr(
            "storage.background.SQLiteBackgroundTaskStore.unsettled_job_watches",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("watch query failed")),
        )
    elif failure_mode == "agent_sessions":
        real_get_engine = sqlite_db.get_cached_sqlite_engine

        class _FailingSessionQueryEngine:
            def __init__(self, inner):
                self._inner = inner

            def connect(self):
                inner_ctx = self._inner.connect()

                class _ConnProxy:
                    def __enter__(self_inner):
                        self_inner._conn = inner_ctx.__enter__()
                        return self_inner

                    def __exit__(self_inner, *exc):
                        return inner_ctx.__exit__(*exc)

                    def begin_nested(self_inner):
                        return self_inner._conn.begin_nested()

                    def execute(self_inner, stmt, *args, **kwargs):
                        if "agent_sessions" in str(stmt):
                            raise RuntimeError("agent_sessions query failed")
                        return self_inner._conn.execute(stmt, *args, **kwargs)

                return _ConnProxy()

        monkeypatch.setattr(
            sqlite_db,
            "get_cached_sqlite_engine",
            lambda path, **kw: _FailingSessionQueryEngine(real_get_engine(path, **kw)),
        )

    try:
        assert _run_agent_core_disk_retention_pass() is False
    finally:
        sqlite_db.dispose_cached_sqlite_engines(db_path)

    if failure_mode in ("has_call_instance_result", "unsettled_job_watches"):
        assert (jobs_dir / "job_settled01").is_dir()
    if failure_mode == "agent_sessions":
        assert (prompts_dir / "ses_idle_old").is_dir()


def test_prune_finished_jobs_drains_sustained_backlog_without_starving_old_items(
    tmp_path: Path, monkeypatch
) -> None:
    """Old settled jobs finish draining within one worklist rotation even under continuous arrivals."""
    jobs_dir = tmp_path / "jobs"
    jobs_dir.mkdir()
    monkeypatch.setattr(jobs_module, "live_job_candidates", lambda _dirs: set())

    now = 1_800_000_000.0
    old_mtime = now - 25 * 3600
    recent_mtime = now - 6 * 3600
    unsettled_id = "job_unsettled00"
    watched_id = "job_watched00"
    live_id = "job_live00"
    unknown_meta_id = "job_unknownmeta00"

    aged_settled_ids = [f"job_old{i:03d}" for i in range(45)]
    for jid in aged_settled_ids:
        _make_job_dir(jobs_dir, jid, old_mtime, exited=True)
    for i in range(15):
        _make_job_dir(jobs_dir, f"job_recent{i:03d}", recent_mtime, exited=True)
    _make_job_dir(jobs_dir, unsettled_id, old_mtime, exited=True)
    _make_job_dir(jobs_dir, watched_id, old_mtime, exited=True)
    _make_job_dir(jobs_dir, live_id, old_mtime, exited=False, pid=os.getpid())
    # Corrupted meta.json (unknown state) must be preserved fail-closed.
    _make_job_dir(jobs_dir, unknown_meta_id, old_mtime, exited=True)
    (jobs_dir / unknown_meta_id / "meta.json").write_text("{not-json", encoding="utf-8")
    os.utime(jobs_dir / unknown_meta_id / "meta.json", (old_mtime, old_mtime))

    def settled(meta: dict) -> bool:
        return meta.get("job_id") != unsettled_id

    # Drain the first worklist in bounded pages while new arrivals keep entering the directory.
    total_deleted = 0
    passes = 0
    arrivals = 0
    while True:
        passes += 1
        # Simulate continuous new arrivals during the rotation (must never reset or starve the worklist).
        for _ in range(3):
            arrivals += 1
            _make_job_dir(jobs_dir, f"job_arrival{arrivals:03d}", now - 60, exited=True)
        stats = prune_finished_jobs(
            jobs_dir,
            settled=settled,
            max_entries_per_pass=12,
            unsettled_watches=lambda names: {watched_id}.intersection(names),
            now=now,
        )
        total_deleted += stats.deleted
        if not stats.has_more:
            break
        assert passes < 20, "worklist rotation failed to terminate"

    # Every aged settled job was reclaimed in a single rotation; none starved behind new arrivals.
    assert total_deleted == len(aged_settled_ids)
    for jid in aged_settled_ids:
        assert not (jobs_dir / jid).exists()
    # Protected jobs and unknown-state entries remain intact.
    for preserved in (unsettled_id, watched_id, live_id, unknown_meta_id):
        assert (jobs_dir / preserved).is_dir()
    for i in range(15):
        assert (jobs_dir / f"job_recent{i:03d}").is_dir()

    # Advance clock past 24h: arrivals from the previous rotation are now discovered and reclaimed cleanly.
    later = now + 25 * 3600
    second_deleted = 0
    while True:
        stats = prune_finished_jobs(
            jobs_dir,
            settled=settled,
            max_entries_per_pass=20,
            unsettled_watches=lambda names: {watched_id}.intersection(names),
            now=later,
        )
        second_deleted += stats.deleted
        if not stats.has_more:
            break
    assert second_deleted == 15 + arrivals
    for preserved in (unsettled_id, watched_id, live_id, unknown_meta_id):
        assert (jobs_dir / preserved).is_dir()


def test_has_call_instance_result_fails_closed_on_missing_blob_and_missing_version(
    tmp_path: Path, monkeypatch
) -> None:
    """Controller J5 settlement rejects missing blobs and unversioned inline rows without reading blob data."""
    from storage.agent_transcript import has_call_instance_result
    from storage.models import payload_blobs

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True)
    db_path = state_dir / "vibe.sqlite"
    engine = sqlite_db.create_sqlite_engine(db_path)
    metadata.create_all(engine)
    now_iso = "2027-01-01T00:00:00Z"

    with engine.begin() as conn:
        conn.execute(
            agent_sessions.insert().values(
                id="ses_j5",
                scope_id=None,
                agent_id=None,
                agent_name="vibey",
                agent_backend="vibey",
                agent_variant="vibey",
                session_anchor="anchor_ses_j5",
                native_session_id="native_ses_j5",
                status="active",
                visibility="foreground",
                pinned=0,
                agent_status="idle",
                metadata_json="{}",
                created_at=now_iso,
                updated_at=now_iso,
            )
        )
        # 1. Valid inline tool_result (version=1) -> True with zero payload_blobs queries.
        conn.execute(
            agent_events.insert().values(
                id="evt_inline_ok",
                session_id="ses_j5",
                platform="avibe",
                context_seq=2,
                event_type="tool_result",
                visibility="context",
                content_json=json.dumps(
                    {
                        "version": 1,
                        "message": {
                            "role": "tool_result",
                            "tool_call_id": "call_inline_ok",
                            "tool_name": "bash",
                            "content": [],
                            "is_error": False,
                        },
                        "details": {},
                    }
                ),
                metadata_json="{}",
                created_at=now_iso,
                updated_at=now_iso,
            )
        )
        # 2. Inline tool_result missing version -> False (fail-closed).
        conn.execute(
            agent_events.insert().values(
                id="evt_missing_ver",
                session_id="ses_j5",
                platform="avibe",
                context_seq=3,
                event_type="tool_result",
                visibility="context",
                content_json=json.dumps(
                    {
                        "message": {
                            "role": "tool_result",
                            "tool_call_id": "call_missing_ver",
                            "tool_name": "bash",
                            "content": [],
                            "is_error": False,
                        },
                        "details": {},
                    }
                ),
                metadata_json="{}",
                created_at=now_iso,
                updated_at=now_iso,
            )
        )
        # 3. Compacted tool_result with existing blob -> True without reading payload_blobs.data.
        ok_payload = {
            "version": 1,
            "message": {
                "role": "tool_result",
                "tool_call_id": "call_blob_ok",
                "tool_name": "bash",
                "content": [{"type": "text", "text": "a" * 8192}],
                "is_error": False,
            },
            "details": {},
        }
        compacted_ok = compact_tool_result(conn, json.dumps(ok_payload), created_at=now_iso)
        assert compacted_ok is not None
        conn.execute(
            agent_events.insert().values(
                id="evt_blob_ok",
                session_id="ses_j5",
                platform="avibe",
                context_seq=4,
                event_type="tool_result",
                visibility="context",
                content_json=compacted_ok[0],
                metadata_json="{}",
                created_at=now_iso,
                updated_at=now_iso,
            )
        )
        # 4. Compacted tool_result whose payload_blobs row is missing -> False (fail-closed).
        missing_payload = {
            "version": 1,
            "message": {
                "role": "tool_result",
                "tool_call_id": "call_blob_missing",
                "tool_name": "bash",
                "content": [{"type": "text", "text": "b" * 8192}],
                "is_error": False,
            },
            "details": {},
        }
        compacted_missing = compact_tool_result(conn, json.dumps(missing_payload), created_at=now_iso)
        assert compacted_missing is not None
        conn.execute(
            agent_events.insert().values(
                id="evt_blob_missing",
                session_id="ses_j5",
                platform="avibe",
                context_seq=5,
                event_type="tool_result",
                visibility="context",
                content_json=compacted_missing[0],
                metadata_json="{}",
                created_at=now_iso,
                updated_at=now_iso,
            )
        )
        conn.execute(payload_blobs.delete().where(payload_blobs.c.sha256 == compacted_missing[1]))

    statements: list[str] = []

    @event.listens_for(engine, "before_cursor_execute")
    def record(_conn, _cursor, sql, _params, *_):
        statements.append(sql)

    try:
        with engine.connect() as conn:
            assert has_call_instance_result(conn, "ses_j5", 1, "call_inline_ok") is True
            assert not any("payload_blobs" in sql for sql in statements)
            assert has_call_instance_result(conn, "ses_j5", 1, "call_missing_ver") is False
            assert has_call_instance_result(conn, "ses_j5", 1, "call_blob_ok") is True
            assert has_call_instance_result(conn, "ses_j5", 1, "call_blob_missing") is False
            assert not any("SAVEPOINT" in sql or ("payload_blobs" in sql and "data" in sql.lower()) for sql in statements)
    finally:
        engine.dispose()

    # End-to-end controller retention pass preserves jobs whose transcript result is missing a version or blob.
    jobs_dir = state_dir / "agent_core" / "jobs"
    old_mtime = time.time() - 26 * 3600
    for jid, cid in (
        ("job_okinline01", "call_inline_ok"),
        ("job_okblob01", "call_blob_ok"),
        ("job_nover01", "call_missing_ver"),
        ("job_noblob01", "call_blob_missing"),
    ):
        _make_job_dir(
            jobs_dir,
            jid,
            old_mtime,
            extra_meta={"session_id": "ses_j5", "response_id": "resp_1", "response_seq": 1, "tool_call_id": cid},
        )
    monkeypatch.setattr(jobs_module, "live_job_candidates", lambda _dirs: set())
    try:
        assert _run_agent_core_disk_retention_pass() is False
    finally:
        sqlite_db.dispose_cached_sqlite_engines(db_path)

    assert not (jobs_dir / "job_okinline01").exists()
    assert not (jobs_dir / "job_okblob01").exists()
    assert (jobs_dir / "job_nover01").is_dir()
    assert (jobs_dir / "job_noblob01").is_dir()
