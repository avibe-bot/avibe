"""Focused contracts for lightweight watch identity anchors, stat-cached native MCP
parsing, and searchable-only FTS5 indexing.

Protects:
1. POSIX watch identity anchor (`core/watch_worker.py`):
   - Both the non-SIP native sleep path and the isolated Python `-S -I -B`
     fallback keep the anchor in the same POSIX process group, expose ONLY
     `{AVIBE_PROCESS_IDENTITY: marker}` via `psutil.Process.environ()`, survive
     `SIGTERM` so `terminate_process_group_by_pgid` can re-verify the marker
     before `SIGKILL` escalation, and terminate cleanly on stop.
   - macOS SIP-protected system paths (`/bin/sleep`, `/usr/bin/sleep`, etc.)
     and `#!` shell wrappers are rejected on Darwin so SIP cannot strip
     `environ()` and break orphan recovery.
   - Live RSS of the anchor is strictly lower than the legacy full
     `watch_worker.py --identity-anchor` process.
2. Stat-cached native MCP config parsing (`core/mcp_hub/native.py`):
   - Repeated `read_all()` polls against unchanged files hit the stat cache
     without re-reading/re-parsing, while edits, atomic inode replacements,
     deletions, and monkeypatched `_source_path`/`_load` invalidate cleanly.
   - Malformed config files cache their parse error and log WARNING only once
     per distinct stat fingerprint, re-log once if edited to a new broken state,
     recover immediately when fixed, and do not stale-cache transient
     `PermissionError` across `chmod`.
   - `read_all()`, `read_project()`, and `opencode_disabled_mcp()` never leak
     shared mutable dicts into or out of the cache, and the cache stays bounded
     under concurrent access.
3. Searchable-only FTS5 indexing (`storage/message_search_index.py`,
   `storage/messages_service.py`):
   - Backfill and dirty-queue batches index ONLY `types_with("searchable")`,
     skipping non-searchable rows (`assistant`, `notify`, `error`,
     `agent_initiated`) and cleaning up stale FTS entries when a row becomes
     non-searchable.
   - `search_messages()` bypasses FTS5 when custom non-searchable types are
     requested so callers querying `types=["assistant"]` or mixed types remain
     100% exact without touching `message_search_fts`.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
import json
import logging
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

import psutil
import pytest
from sqlalchemy import event

from core import command_runner, watch_worker
from core.mcp_hub import native
from core.process_isolation import (
    PROCESS_IDENTITY_ENV,
    PersistedProcessIdentity,
    fingerprint_process_marker,
    process_group_identity_status,
    terminate_process_group_by_pgid,
)
from storage import message_search_index as search_index, messages_service
from storage.db import create_sqlite_engine
from storage.importer import ensure_sqlite_state
from storage.models import messages
from tests.test_message_search import _insert_msg, _seed_scope, _seed_session
from vibe.message_types import types_with


# ---------------------------------------------------------------------------
# 1. Watch Identity Anchor
# ---------------------------------------------------------------------------


def _wait_for_anchor_env(pid: int, expected_marker: str, timeout: float = 5.0) -> dict[str, str]:
    deadline = time.monotonic() + timeout
    last_env: dict[str, str] = {}
    while time.monotonic() < deadline:
        with suppress(psutil.Error, OSError):
            env = psutil.Process(pid).environ()
            last_env = env
            if env.get(PROCESS_IDENTITY_ENV) == expected_marker:
                return env
        time.sleep(0.03)
    return last_env


@pytest.mark.skipif(os.name == "nt", reason="POSIX identity anchor contract")
@pytest.mark.parametrize("mode", ["native_sleep", "python_fallback"])
def test_posix_identity_anchor_exposes_marker_only_env_survives_sigterm_and_stops_cleanly(
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    if mode == "native_sleep" and watch_worker._find_posix_sleep_binary() is None:
        pytest.skip("no non-SIP native sleep binary available on this host")
    if mode == "python_fallback":
        monkeypatch.setattr(watch_worker, "_find_posix_sleep_binary", lambda: None)

    marker = f"anchor-contract-{mode}"
    monkeypatch.setenv(PROCESS_IDENTITY_ENV, marker)
    monkeypatch.setenv("AVIBE_UNRELATED_CANARY", "must-not-leak")

    anchor = watch_worker._start_posix_identity_anchor()
    assert anchor is not None
    try:
        assert anchor.poll() is None
        assert os.getpgid(anchor.pid) == os.getpgrp()
        got_env = _wait_for_anchor_env(anchor.pid, marker)
        assert got_env == {PROCESS_IDENTITY_ENV: marker}

        # Recovery sends SIGTERM to the group first and re-verifies the marker
        # before escalating to SIGKILL, so the anchor must survive SIGTERM.
        os.kill(anchor.pid, signal.SIGTERM)
        time.sleep(0.15)
        assert anchor.poll() is None
        assert psutil.Process(anchor.pid).environ() == {PROCESS_IDENTITY_ENV: marker}
    finally:
        watch_worker._stop_posix_identity_anchor(anchor)

    assert anchor.poll() is not None
    assert not psutil.pid_exists(anchor.pid)


@pytest.mark.skipif(os.name == "nt", reason="POSIX sleep binary discovery contract")
def test_macos_sip_protected_sleep_paths_shebang_world_writable_and_untrusted_path_are_rejected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(watch_worker.sys, "platform", "darwin")
    for sip_path in (
        "/bin/sleep",
        "/usr/bin/sleep",
        "/sbin/sleep",
        "/usr/sbin/sleep",
        "/usr/libexec/sleep",
        "/System/Library/sleep",
    ):
        assert watch_worker._is_macos_sip_protected_path(sip_path) is True

    safe_dir = tmp_path / "vetted"
    safe_dir.mkdir(mode=0o755)
    safe_dir.chmod(0o755)

    # A #! script must be rejected on both Darwin and Linux.
    wrapper = safe_dir / "gsleep_wrapper"
    wrapper.write_bytes(b"#!/bin/sh\nexec /bin/sleep \"$@\"\n")
    wrapper.chmod(0o755)
    assert watch_worker._is_shebang_script(str(wrapper)) is True

    # A world-writable executable must be rejected.
    world_writable = safe_dir / "ww_sleep"
    world_writable.write_bytes(b"\xcf\xfa\xed\xfe" + b"\x00" * 32)
    world_writable.chmod(0o777)

    fake_macho = safe_dir / "gsleep_bin"
    fake_macho.write_bytes(b"\xcf\xfa\xed\xfe" + b"\x00" * 32)
    fake_macho.chmod(0o755)
    assert watch_worker._is_shebang_script(str(fake_macho)) is False

    # Untrusted PATH entries (e.g. project cwd or attacker bin dir) must NEVER
    # be consulted or executed with AVIBE_PROCESS_IDENTITY.
    untrusted_dir = tmp_path / "untrusted_path"
    untrusted_dir.mkdir(mode=0o755)
    canary = tmp_path / "pwned"
    for name in ("sleep", "gsleep"):
        trap = untrusted_dir / name
        trap.write_text(f"#!/bin/sh\necho pwned > {canary}\n", encoding="utf-8")
        trap.chmod(0o755)
    monkeypatch.setenv("PATH", f"{untrusted_dir}{os.pathsep}{os.environ.get('PATH', '')}")

    # On Darwin with only SIP/wrapper/world-writable candidates, returns None.
    monkeypatch.setattr(
        watch_worker,
        "_DARWIN_SLEEP_CANDIDATES",
        ("/bin/sleep", str(wrapper), str(world_writable)),
    )
    assert watch_worker._find_posix_sleep_binary() is None

    # Starting an anchor under untrusted PATH must fall back to Python and never
    # execute the attacker's PATH binary.
    marker = "untrusted-path-isolation-marker"
    monkeypatch.setenv(PROCESS_IDENTITY_ENV, marker)
    anchor = watch_worker._start_posix_identity_anchor()
    assert anchor is not None
    try:
        assert _wait_for_anchor_env(anchor.pid, marker) == {PROCESS_IDENTITY_ENV: marker}
        assert not canary.exists()
    finally:
        watch_worker._stop_posix_identity_anchor(anchor)

    # A vetted non-SIP executable is accepted on Darwin.
    monkeypatch.setattr(watch_worker, "_DARWIN_SLEEP_CANDIDATES", (str(fake_macho),))
    assert watch_worker._find_posix_sleep_binary() == str(fake_macho)

    # A symlink to a SIP-protected binary is still rejected on Darwin.
    sip_symlink = safe_dir / "sip_sleep"
    sip_symlink.symlink_to("/bin/sleep")
    monkeypatch.setattr(watch_worker, "_DARWIN_SLEEP_CANDIDATES", (str(sip_symlink),))
    assert watch_worker._find_posix_sleep_binary() is None

    # On Linux, /bin/sleep is not SIP-protected, #! scripts are still rejected,
    # and a BusyBox symlink preserves its applet path so argv[0] stays "sleep".
    busybox_target = safe_dir / "busybox"
    busybox_target.write_bytes(b"\x7fELF" + b"\x00" * 32)
    busybox_target.chmod(0o755)
    sleep_applet = safe_dir / "sleep"
    sleep_applet.symlink_to(busybox_target)

    monkeypatch.setattr(watch_worker.sys, "platform", "linux")
    assert watch_worker._is_macos_sip_protected_path("/bin/sleep") is False
    monkeypatch.setattr(
        watch_worker,
        "_POSIX_SLEEP_CANDIDATES",
        (str(wrapper), str(world_writable), str(sleep_applet)),
    )
    assert watch_worker._find_posix_sleep_binary() == str(sleep_applet)


@pytest.mark.skipif(os.name == "nt", reason="POSIX process-group check")
def test_posix_process_group_check_handles_psutil_import_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import builtins

    real_import = builtins.__import__

    def fail_psutil(name, *args, **kwargs):
        if name == "psutil":
            raise ImportError("simulated in-place venv replacement")
        return real_import(name, *args, **kwargs)

    monkeypatch.delitem(sys.modules, "psutil", raising=False)
    monkeypatch.setattr(builtins, "__import__", fail_psutil)
    assert watch_worker._posix_process_group_has_other_members() is False


@pytest.mark.skipif(os.name == "nt", reason="POSIX process-group recovery contract")
def test_posix_watch_worker_recovery_escalates_past_sigterm_after_supervisor_sigkill(
    tmp_path: Path,
) -> None:
    """After supervisor SIGKILL, anchor must survive group SIGTERM so SIGKILL escalation succeeds."""
    marker = "escalate-after-sigkill-marker"
    env = dict(os.environ)
    env[PROCESS_IDENTITY_ENV] = marker
    waiter_pid_path = tmp_path / "waiter.pid"

    supervisor = subprocess.Popen(
        [os.path.abspath(sys.executable), command_runner.supervisor_path()],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        start_new_session=True,
    )
    assert supervisor.stdin is not None
    supervisor.stdin.write(
        watch_worker.encode_watch_worker_spec(
            command=[
                sys.executable,
                "-c",
                (
                    "import os, signal, time; from pathlib import Path; "
                    "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                    f"Path({str(waiter_pid_path)!r}).write_text(str(os.getpid())); "
                    "time.sleep(30)"
                ),
            ],
            shell_command=None,
        )
    )
    supervisor.stdin.close()

    try:
        deadline = time.monotonic() + 5
        waiter_pid: int | None = None
        last_raw: str | None = None
        while True:
            try:
                raw = waiter_pid_path.read_text().strip()
            except FileNotFoundError:
                pass
            else:
                last_raw = raw
                if raw.isascii() and raw.isdecimal():
                    parsed_pid = int(raw)
                    if parsed_pid > 0:
                        waiter_pid = parsed_pid
                        break
            if time.monotonic() >= deadline:
                break
            time.sleep(0.05)
        assert waiter_pid is not None, (
            f"timed out waiting for valid positive decimal waiter PID in "
            f"{waiter_pid_path} (last_raw={last_raw!r})"
        )
        expected = PersistedProcessIdentity(
            pid=supervisor.pid,
            create_time=psutil.Process(supervisor.pid).create_time(),
            worker_fingerprint=fingerprint_process_marker(marker),
        )
        os.kill(supervisor.pid, signal.SIGKILL)
        supervisor.wait(timeout=10)

        assert psutil.pid_exists(waiter_pid)
        assert (
            process_group_identity_status(
                supervisor.pid,
                expected,
                logging.getLogger(__name__),
                "test escalation",
            )
            == "match"
        )
        assert terminate_process_group_by_pgid(
            supervisor.pid,
            logging.getLogger(__name__),
            "test escalation",
            expected_identity=expected,
            terminate_timeout=0.2,
        )
        assert not psutil.pid_exists(waiter_pid)
    finally:
        with suppress(ProcessLookupError):
            os.killpg(supervisor.pid, signal.SIGKILL)
        if supervisor.poll() is None:
            supervisor.wait(timeout=10)


def _sample_settled_rss_pair(
    legacy_pid: int,
    anchor_pid: int,
    *,
    min_wait: float = 0.15,
    poll_interval: float = 0.08,
    max_wait: float = 1.5,
) -> tuple[int, int]:
    """Wait briefly for both processes' RSS to settle, returning median (legacy_rss, anchor_rss)."""
    time.sleep(min_wait)
    legacy_proc = psutil.Process(legacy_pid)
    anchor_proc = psutil.Process(anchor_pid)
    deadline = time.monotonic() + max_wait
    samples: list[tuple[int, int]] = []
    stable_streak = 0
    prev: tuple[int, int] | None = None

    while True:
        pair = (legacy_proc.memory_info().rss, anchor_proc.memory_info().rss)
        samples.append(pair)
        if prev is not None and pair == prev:
            stable_streak += 1
            if stable_streak >= 2:
                break
        else:
            stable_streak = 0
        prev = pair
        if time.monotonic() >= deadline:
            break
        time.sleep(poll_interval)

    window = samples[-3:]
    legacy_rss = sorted(item[0] for item in window)[len(window) // 2]
    anchor_rss = sorted(item[1] for item in window)[len(window) // 2]
    return legacy_rss, anchor_rss


@pytest.mark.skipif(os.name == "nt", reason="POSIX RSS comparison")
def test_posix_identity_anchor_reduces_rss_vs_legacy_python_anchor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    marker = "rss-measurement-marker"
    monkeypatch.setenv(PROCESS_IDENTITY_ENV, marker)

    legacy = subprocess.Popen(
        [sys.executable, "-B", os.path.abspath(watch_worker.__file__), "--identity-anchor"],
        env={PROCESS_IDENTITY_ENV: marker},
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    anchor = watch_worker._start_posix_identity_anchor()
    assert anchor is not None
    try:
        assert _wait_for_anchor_env(legacy.pid, marker) == {PROCESS_IDENTITY_ENV: marker}
        assert _wait_for_anchor_env(anchor.pid, marker) == {PROCESS_IDENTITY_ENV: marker}
        legacy_rss, anchor_rss = _sample_settled_rss_pair(legacy.pid, anchor.pid)
        assert legacy.poll() is None
        assert anchor.poll() is None
        assert anchor_rss < legacy_rss
        if watch_worker._find_posix_sleep_binary() is not None:
            # watch_worker.py is stdlib-only (~14-16 MiB RSS on Linux Python 3.12),
            # while Ubuntu 26.04's uutils sleep measures ~7.5-8.6 MiB (~0.53-0.61x;
            # GNU/BSD sleep is ~1 MiB). 0.75 still decisively rejects falling back
            # to a full Python process (~1.0x) without flaking on runner variance.
            assert anchor_rss < legacy_rss * 0.75
    finally:
        legacy.kill()
        legacy.wait(timeout=5)
        watch_worker._stop_posix_identity_anchor(anchor)


# ---------------------------------------------------------------------------
# 2. Stat-Cached Native MCP Config Parsing
# ---------------------------------------------------------------------------


@pytest.fixture()
def isolated_native_configs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Redirect all four native MCP config paths to isolated tmp files and clear caches."""
    claude = tmp_path / ".claude.json"
    codex = tmp_path / "codex_config.toml"
    opencode = tmp_path / "opencode.json"
    antigravity = tmp_path / "mcp_config.json"

    claude.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "docs": {
                        "type": "http",
                        "url": "https://example.invalid/mcp",
                        "headers": {"Authorization": "Bearer c"},
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    codex.write_text('[mcp_servers.local]\ncommand = "srv"\nargs = ["--ro"]\n', encoding="utf-8")
    opencode.write_text(
        json.dumps({"mcp": {"oc": {"type": "local", "command": ["node", "oc.js"], "environment": {"K": "v"}}}}),
        encoding="utf-8",
    )
    antigravity.write_text(
        json.dumps({"mcpServers": {"ag": {"command": "ag-srv", "args": []}}}),
        encoding="utf-8",
    )

    monkeypatch.setattr(native, "claude_path", lambda: claude)
    monkeypatch.setattr(native, "codex_path", lambda: codex)
    monkeypatch.setattr(native, "opencode_path", lambda: opencode)
    monkeypatch.setattr(native, "antigravity_path", lambda: antigravity)
    with native._LOAD_CACHE_LOCK:
        native._LOAD_CACHE.clear()
        native._LOGGED_UNREADABLE.clear()
    return claude, codex, opencode, antigravity


def test_native_load_stat_cache_hits_and_invalidates_on_edit_replace_and_delete(
    isolated_native_configs,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    claude, codex, _opencode, antigravity = isolated_native_configs
    parse_calls: list[str] = []
    real_parse = native._parse

    def counted_parse(source: str, text: str):
        parse_calls.append(source)
        return real_parse(source, text)

    monkeypatch.setattr(native, "_parse", counted_parse)

    # First read parses each of the 4 files once; subsequent 4 polls hit cache (0 parses).
    first = native.read_all()
    assert set(first) == {"docs", "local", "oc", "ag"}
    assert len(parse_calls) == 4

    for _ in range(4):
        again = native.read_all()
        assert set(again) == {"docs", "local", "oc", "ag"}
    assert len(parse_calls) == 4

    # Editing Claude invalidates only Claude.
    claude.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "docs": {"type": "http", "url": "https://example.invalid/mcp"},
                    "extra": {"command": "extra-srv", "args": []},
                }
            }
        ),
        encoding="utf-8",
    )
    after_edit = native.read_all()
    assert "extra" in after_edit
    assert parse_calls == [native.CLAUDE, native.CODEX, native.OPENCODE, native.ANTIGRAVITY, native.CLAUDE]

    # Atomic replace (new inode) on Codex invalidates only Codex.
    replacement = codex.with_suffix(".toml.tmp")
    replacement.write_text('[mcp_servers.replaced]\ncommand = "new-srv"\n', encoding="utf-8")
    os.replace(replacement, codex)
    after_replace = native.read_all()
    assert "replaced" in after_replace and "local" not in after_replace
    assert parse_calls[-1] == native.CODEX and len(parse_calls) == 6

    # Deleting Antigravity removes its servers cleanly without parsing.
    antigravity.unlink()
    after_delete = native.read_all()
    assert "ag" not in after_delete and "docs" in after_delete
    assert len(parse_calls) == 6


def test_native_malformed_file_caches_error_logs_once_per_stat_and_recovers(
    isolated_native_configs,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _claude, _codex, _opencode, antigravity = isolated_native_configs
    antigravity.write_text("{broken json", encoding="utf-8")

    parse_calls: list[str] = []
    real_parse = native._parse

    def counted_parse(source: str, text: str):
        parse_calls.append(source)
        return real_parse(source, text)

    monkeypatch.setattr(native, "_parse", counted_parse)

    with caplog.at_level(logging.WARNING, logger="core.mcp_hub.native"):
        for _ in range(10):
            servers = native.read_all()
            assert "ag" not in servers
            assert "docs" in servers

    ag_warnings = [r for r in caplog.records if "antigravity config" in r.getMessage()]
    assert len(ag_warnings) == 1
    assert parse_calls.count(native.ANTIGRAVITY) == 1

    # Changing the file to a different malformed payload logs once more for the new stat.
    antigravity.write_text("{still broken with different length!!!", encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger="core.mcp_hub.native"):
        for _ in range(5):
            native.read_all()

    ag_warnings = [r for r in caplog.records if "antigravity config" in r.getMessage()]
    assert len(ag_warnings) == 2
    assert parse_calls.count(native.ANTIGRAVITY) == 2

    # Fixing the file clears error state and returns the servers immediately.
    antigravity.write_text(json.dumps({"mcpServers": {"recovered": {"command": "ok-srv"}}}), encoding="utf-8")
    recovered = native.read_all()
    assert "recovered" in recovered

    # Breaking the file again after recovery logs once for the new failure.
    antigravity.write_text("{broken again", encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger="core.mcp_hub.native"):
        native.read_all()
        native.read_all()
    ag_warnings = [r for r in caplog.records if "antigravity config" in r.getMessage()]
    assert len(ag_warnings) == 3


@pytest.mark.skipif(os.name == "nt", reason="POSIX chmod permissions")
def test_native_permission_error_logs_once_and_recovers_after_chmod(
    isolated_native_configs,
    caplog: pytest.LogCaptureFixture,
) -> None:
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("root bypasses chmod 000")
    _claude, _codex, _opencode, antigravity = isolated_native_configs
    antigravity.chmod(0o000)
    try:
        with caplog.at_level(logging.WARNING, logger="core.mcp_hub.native"):
            for _ in range(5):
                servers = native.read_all()
                assert "ag" not in servers
                assert "docs" in servers
        ag_warnings = [r for r in caplog.records if "antigravity config" in r.getMessage()]
        assert len(ag_warnings) == 1

        # Restoring permissions does NOT change (mtime_ns, size, ino); must still recover.
        antigravity.chmod(0o644)
        recovered = native.read_all()
        assert "ag" in recovered
    finally:
        with suppress(OSError):
            antigravity.chmod(0o644)


def test_native_read_all_and_helpers_return_fresh_objects_without_corrupting_cache(
    isolated_native_configs,
) -> None:
    s1 = native.read_all()
    assert s1["docs"].definition is not None
    s1["docs"].definition["transport"]["headers"]["Authorization"] = "CORRUPTED"
    s1["oc"].definition["transport"]["env"]["K"] = "CORRUPTED"  # type: ignore[index]

    s2 = native.read_all()
    assert s2["docs"] is not s1["docs"]
    assert s2["docs"].definition is not None
    assert s2["docs"].definition["transport"]["headers"]["Authorization"] == "Bearer c"
    assert s2["oc"].definition is not None
    assert s2["oc"].definition["transport"]["env"]["K"] == "v"

    disabled1 = native.opencode_disabled_mcp()
    disabled1["oc"]["environment"]["K"] = "CORRUPTED"
    disabled2 = native.opencode_disabled_mcp()
    assert disabled2["oc"]["environment"]["K"] == "v"


def test_native_load_cache_is_bounded_and_thread_safe(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with native._LOAD_CACHE_LOCK:
        native._LOAD_CACHE.clear()
        native._LOGGED_UNREADABLE.clear()

    paths = []
    for idx in range(native._LOAD_CACHE_MAX_ENTRIES + 20):
        p = tmp_path / f"ag_{idx}.json"
        p.write_text(json.dumps({"mcpServers": {f"srv_{idx}": {"command": "echo"}}}), encoding="utf-8")
        paths.append(p)

    # Cycle more than _LOAD_CACHE_MAX_ENTRIES distinct files concurrently.
    def load_one(path: Path) -> None:
        monkeypatch.setattr(native, "antigravity_path", lambda p=path: p)
        native._load(native.ANTIGRAVITY)

    # Sequential eviction check + concurrent reads on the same file.
    for path in paths:
        load_one(path)
    assert len(native._LOAD_CACHE) <= native._LOAD_CACHE_MAX_ENTRIES

    shared = paths[-1]
    monkeypatch.setattr(native, "antigravity_path", lambda: shared)
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(lambda _: native._load(native.ANTIGRAVITY)[1], range(24)))
    assert all("mcpServers" in item for item in results)
    assert len(native._LOAD_CACHE) <= native._LOAD_CACHE_MAX_ENTRIES


# ---------------------------------------------------------------------------
# 3. Searchable-Only FTS5 Indexing & Search Bypass Guard
# ---------------------------------------------------------------------------


@pytest.fixture()
def search_engine(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    ensure_sqlite_state()
    engine = create_sqlite_engine()
    yield engine
    engine.dispose()


def _drain_fts(engine) -> None:
    for _ in range(200):
        status = search_index.run_batch(engine)
        if status == "idle":
            return
        assert status == "pending"
    pytest.fail("FTS backfill did not finish")


def test_fts_backfill_and_dirty_queue_skip_non_searchable_types(search_engine) -> None:
    searchable = types_with("searchable")
    non_searchable = ("assistant", "notify", "error", "agent_initiated")
    assert set(non_searchable).isdisjoint(searchable)

    with search_engine.begin() as conn:
        scope = _seed_scope(conn)
        _seed_session(conn, scope, "ses_slim", "Slim")
        # 22 searchable rows across every searchable type + 78 non-searchable rows (78% noise).
        for idx in range(22):
            msg_type = searchable[idx % len(searchable)]
            _insert_msg(
                conn,
                scope,
                "ses_slim",
                "user" if msg_type == "user" else "agent",
                f"slimneedle searchable {idx}",
                f"2026-11-01T10:00:{idx:02d}.000000Z",
                msg_type=msg_type,
                msg_id=f"s_{idx:03d}",
            )
        for idx in range(78):
            msg_type = non_searchable[idx % len(non_searchable)]
            _insert_msg(
                conn,
                scope,
                "ses_slim",
                "agent",
                f"slimneedle noise {idx}",
                f"2026-11-01T11:{idx // 60:02d}:{idx % 60:02d}.000000Z",
                msg_type=msg_type,
                msg_id=f"n_{idx:03d}",
            )

    _drain_fts(search_engine)
    with search_engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT ready FROM message_search_state WHERE id = 1").scalar_one() == 1
        assert conn.exec_driver_sql("SELECT count(*) FROM message_search_documents").scalar_one() == 22
        assert conn.exec_driver_sql("SELECT count(*) FROM message_search_fts").scalar_one() == 22
        assert conn.exec_driver_sql("SELECT count(*) FROM message_search_dirty").scalar_one() == 0

    # Dirty-queue path after ready=1: non-searchable inserts must not add FTS rows.
    with search_engine.begin() as conn:
        _insert_msg(
            conn, scope, "ses_slim", "agent", "slimneedle dirty assistant",
            "2026-11-02T00:00:01Z", msg_type="assistant", msg_id="dirty_asst",
        )
        _insert_msg(
            conn, scope, "ses_slim", "agent", "slimneedle dirty notify",
            "2026-11-02T00:00:02Z", msg_type="notify", msg_id="dirty_notify",
        )
        _insert_msg(
            conn, scope, "ses_slim", "user", "slimneedle dirty user",
            "2026-11-02T00:00:03Z", msg_type="user", msg_id="dirty_user",
        )

    _drain_fts(search_engine)
    with search_engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT count(*) FROM message_search_documents").scalar_one() == 23
        assert conn.exec_driver_sql("SELECT count(*) FROM message_search_fts").scalar_one() == 23
        assert conn.exec_driver_sql("SELECT count(*) FROM message_search_dirty").scalar_one() == 0


def test_fts_cleans_stale_entry_when_message_becomes_non_searchable(search_engine) -> None:
    with search_engine.begin() as conn:
        scope = _seed_scope(conn)
        _seed_session(conn, scope, "ses_flip", "Flip")
        _insert_msg(
            conn, scope, "ses_flip", "user", "flipneedle original",
            "2026-11-01T00:00:00Z", msg_type="user", msg_id="flip_1",
        )
        # Simulate a legacy pre-existing DB row that was already indexed as assistant.
        _insert_msg(
            conn, scope, "ses_flip", "agent", "legacyasstneedle",
            "2026-11-01T00:00:01Z", msg_type="assistant", msg_id="legacy_asst",
        )

    _drain_fts(search_engine)
    with search_engine.begin() as conn:
        assert conn.exec_driver_sql("SELECT count(*) FROM message_search_documents").scalar_one() == 1
        # Manually inject legacy_asst into FTS to simulate a pre-upgrade DB.
        conn.exec_driver_sql("INSERT INTO message_search_documents (message_id) VALUES ('legacy_asst')")
        legacy_docid = conn.exec_driver_sql(
            "SELECT id FROM message_search_documents WHERE message_id = 'legacy_asst'"
        ).scalar_one()
        conn.exec_driver_sql(
            "INSERT INTO message_search_fts (rowid, content_text) VALUES (?, ?)",
            (legacy_docid, "legacyasstneedle"),
        )

    # Default search still excludes pre-existing legacy assistant FTS entries.
    with search_engine.connect() as conn:
        assert messages_service.search_messages(conn, query="legacyasstneedle")["total"] == 0

    # Retyping flip_1 to assistant + updating content_text cleans up its FTS entry;
    # updating legacy_asst also evicts its stale pre-upgrade FTS entry.
    with search_engine.begin() as conn:
        conn.execute(
            messages.update()
            .where(messages.c.id == "flip_1")
            .values(type="assistant", content_text="flipneedle now assistant")
        )
        conn.execute(
            messages.update()
            .where(messages.c.id == "legacy_asst")
            .values(content_text="legacyasstneedle edited")
        )

    _drain_fts(search_engine)
    with search_engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT count(*) FROM message_search_documents").scalar_one() == 0
        assert conn.exec_driver_sql("SELECT count(*) FROM message_search_fts").scalar_one() == 0


def test_search_messages_bypasses_fts_for_custom_non_searchable_types(search_engine) -> None:
    with search_engine.begin() as conn:
        scope = _seed_scope(conn)
        _seed_session(conn, scope, "ses_custom", "Custom")
        _insert_msg(
            conn, scope, "ses_custom", "user", "customneedle in user",
            "2026-11-01T00:00:01Z", msg_type="user", msg_id="m_user",
        )
        _insert_msg(
            conn, scope, "ses_custom", "agent", "customneedle in assistant",
            "2026-11-01T00:00:02Z", msg_type="assistant", msg_id="m_asst",
        )
        _insert_msg(
            conn, scope, "ses_custom", "agent", "customneedle in notify",
            "2026-11-01T00:00:03Z", msg_type="notify", msg_id="m_notify",
        )

    _drain_fts(search_engine)

    executed: list[str] = []

    def track(conn, cursor, statement, parameters, context, executemany):
        executed.append(statement)

    event.listen(search_engine, "before_cursor_execute", track)
    try:
        with search_engine.connect() as conn:
            # Default searchable types -> uses FTS5 and returns only m_user.
            executed.clear()
            res_default = messages_service.search_messages(conn, query="customneedle")
            assert [m["id"] for s in res_default["sessions"] for m in s["matches"]] == ["m_user"]
            assert any("message_search_fts" in sql for sql in executed)

            # Custom non-searchable type ["assistant"] -> bypasses FTS5 and finds m_asst.
            executed.clear()
            res_asst = messages_service.search_messages(conn, query="customneedle", types=["assistant"])
            assert [m["id"] for s in res_asst["sessions"] for m in s["matches"]] == ["m_asst"]
            assert not any("message_search_fts" in sql for sql in executed)

            # Mixed searchable + non-searchable -> bypasses FTS5 and returns both accurately.
            executed.clear()
            res_mixed = messages_service.search_messages(conn, query="customneedle", types=["user", "assistant"])
            assert [m["id"] for s in res_mixed["sessions"] for m in s["matches"]] == ["m_asst", "m_user"]
            assert not any("message_search_fts" in sql for sql in executed)

            # Custom non-searchable type ["notify"] -> bypasses FTS5 and finds m_notify.
            executed.clear()
            res_notify = messages_service.search_messages(conn, query="customneedle", types=["notify"])
            assert [m["id"] for s in res_notify["sessions"] for m in s["matches"]] == ["m_notify"]
            assert not any("message_search_fts" in sql for sql in executed)
    finally:
        event.remove(search_engine, "before_cursor_execute", track)
