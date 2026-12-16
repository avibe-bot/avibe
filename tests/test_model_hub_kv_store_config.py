from __future__ import annotations

import errno
import os
import re
import stat
import struct
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import yaml

from core import private_fs
from core.process_isolation import PersistedProcessIdentity, fingerprint_process_marker
from vibe.model_hub_runtime import state as state_module
from vibe.model_hub_runtime import supervisor as supervisor_module
from vibe.model_hub_runtime.client import EngineClient
from vibe.model_hub_runtime.config import (
    ENGINE_KV_STORE_SYNC_INTERVAL,
    ENGINE_KV_STORE_SYNC_MODE,
    ENGINE_KV_STORE_TTL_REFRESH_THRESHOLD,
    render_engine_config,
)
from vibe.model_hub_runtime.state import EngineStateStore
from vibe.model_hub_runtime.supervisor import EngineSupervisor, EngineUnavailableError


_BBOLT_MAGIC = 0xED0CDAED
_BBOLT_VERSION = 2
_BBOLT_BRANCH_FLAG = 0x01
_BBOLT_LEAF_FLAG = 0x02
_BBOLT_META_FLAG = 0x04
_BBOLT_FREELIST_FLAG = 0x10
_BBOLT_PGID_NO_FREELIST = 0xFFFFFFFFFFFFFFFF
_CORRUPT_NAME_RE = re.compile(r"^kv\.db\.corrupt\.\d{8}T\d{6}Z-[0-9a-f]{8}$")


def _test_fnv1a64(data: bytes) -> int:
    digest = 14695981039346656037
    for byte in data:
        digest ^= byte
        digest = (digest * 1099511628211) & 0xFFFFFFFFFFFFFFFF
    return digest


def _pack_meta_page(
    *,
    pgid: int,
    page_size: int,
    flags: int = _BBOLT_META_FLAG,
    magic: int = _BBOLT_MAGIC,
    version: int = _BBOLT_VERSION,
    root_pgid: int = 3,
    freelist_pgid: int = 2,
    total_pgid: int = 4,
    txid: int = 1,
    corrupt_checksum: bool = False,
) -> bytes:
    header = struct.pack("<QHHI", pgid, flags, 0, 0)
    meta_body = struct.pack(
        "<IIIIQQQQQ",
        magic,
        version,
        page_size,
        0,
        root_pgid,
        0,
        freelist_pgid,
        total_pgid,
        txid,
    )
    checksum = _test_fnv1a64(meta_body)
    if corrupt_checksum:
        checksum ^= 1
    page = header + meta_body + struct.pack("<Q", checksum)
    return page.ljust(page_size, b"\x00")


def _pack_page_header(
    *,
    pgid: int,
    page_size: int,
    flags: int,
    count: int = 0,
    overflow: int = 0,
) -> bytes:
    span = (1 + overflow) * page_size
    return struct.pack("<QHHI", pgid, flags, count, overflow).ljust(span, b"\x00")


def _build_bbolt_bytes(
    page_size: int,
    *,
    meta0: bytes | None = None,
    meta1: bytes | None = None,
    pages: dict[int, bytes] | None = None,
    total_pages: int = 4,
    root_pgid: int = 3,
    freelist_pgid: int = 2,
    root_flags: int = _BBOLT_LEAF_FLAG,
) -> bytes:
    page0 = (
        meta0
        if meta0 is not None
        else _pack_meta_page(
            pgid=0,
            page_size=page_size,
            root_pgid=root_pgid,
            freelist_pgid=freelist_pgid,
            total_pgid=total_pages,
            txid=2,
        )
    )
    page1 = (
        meta1
        if meta1 is not None
        else _pack_meta_page(
            pgid=1,
            page_size=page_size,
            root_pgid=root_pgid,
            freelist_pgid=freelist_pgid,
            total_pgid=total_pages,
            txid=1,
        )
    )
    body = bytearray(page_size * total_pages)
    body[0 : len(page0)] = page0
    if total_pages >= 2:
        body[page_size : page_size + len(page1)] = page1
    page_map = dict(pages) if pages is not None else {}
    if pages is None:
        if freelist_pgid not in (0, _BBOLT_PGID_NO_FREELIST) and freelist_pgid < total_pages:
            page_map.setdefault(
                freelist_pgid,
                _pack_page_header(pgid=freelist_pgid, page_size=page_size, flags=_BBOLT_FREELIST_FLAG),
            )
        if 2 <= root_pgid < total_pages:
            page_map.setdefault(
                root_pgid,
                _pack_page_header(pgid=root_pgid, page_size=page_size, flags=root_flags),
            )
    for pgid, content in page_map.items():
        start = pgid * page_size
        body[start : start + len(content)] = content
    return bytes(body)


def _write_private_file(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    private_fs.make_private_file(path)


def _stub_supervisor_os_process_hooks(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_capture(pid: int, marker: str, **_kwargs: object) -> PersistedProcessIdentity:
        return PersistedProcessIdentity(
            pid=pid,
            create_time=1.0,
            worker_fingerprint=fingerprint_process_marker(marker),
        )

    monkeypatch.setattr(supervisor_module, "capture_spawned_process_identity", fake_capture)
    monkeypatch.setattr(supervisor_module, "reap_orphaned_process_tree", lambda *_a, **_kw: "absent")
    monkeypatch.setattr(supervisor_module, "reap_marked_processes", lambda *_a, **_kw: "absent")
    monkeypatch.setattr(supervisor_module, "signal_process_tree", lambda *_a, **_kw: None)


def _fake_installer(tmp_path: Path) -> MagicMock:
    binary = tmp_path / "cli-proxy-api"
    binary.write_bytes(b"fake-binary")
    installer = MagicMock()
    installer.status.return_value = {
        "installed": True,
        "version": "8.1.20",
        "path": str(binary),
        "install_dir": str(tmp_path / "install-8.1.20"),
    }
    return installer


@pytest.mark.parametrize("engine_version", ["8.1.20", "v8.1.20", "8.2.0"])
def test_render_engine_config_emits_kv_store_for_8_1_20_and_newer(
    tmp_path: Path,
    engine_version: str,
) -> None:
    store = EngineStateStore(tmp_path / "state")
    instance_dir, runtime_secrets = store.prepare_instance("install-1")

    rendered = yaml.safe_load(
        render_engine_config(
            instance_dir / "config.yaml",
            host="127.0.0.1",
            port=18231,
            auth_dir=store.auth_dir,
            runtime_secrets=runtime_secrets,
            sources=(),
            state_store=store,
            engine_version=engine_version,
        )
    )

    assert rendered["server"] == {
        "server-id": runtime_secrets.server_id,
        "kv-store": {
            "sync-mode": ENGINE_KV_STORE_SYNC_MODE,
            "sync-interval": ENGINE_KV_STORE_SYNC_INTERVAL,
            "ttl-refresh-threshold": ENGINE_KV_STORE_TTL_REFRESH_THRESHOLD,
        },
    }
    assert rendered["server"]["kv-store"] == {
        "sync-mode": "periodic",
        "sync-interval": "5s",
        "ttl-refresh-threshold": 0.5,
    }


@pytest.mark.parametrize("engine_version", ["8.1.2", "v8.1.2", "8.1.12", "v8.1.19"])
def test_render_engine_config_omits_kv_store_for_pre_8_1_20_v8_engines(
    tmp_path: Path,
    engine_version: str,
) -> None:
    store = EngineStateStore(tmp_path / "state")
    instance_dir, runtime_secrets = store.prepare_instance("install-1")

    rendered = yaml.safe_load(
        render_engine_config(
            instance_dir / "config.yaml",
            host="127.0.0.1",
            port=18231,
            auth_dir=store.auth_dir,
            runtime_secrets=runtime_secrets,
            sources=(),
            state_store=store,
            engine_version=engine_version,
        )
    )

    assert rendered["server"] == {"server-id": runtime_secrets.server_id}


@pytest.mark.parametrize("engine_version", ["8.0.63", None, "", "not-a-version"])
def test_render_engine_config_omits_server_section_below_8_1_2_or_unparseable(
    tmp_path: Path,
    engine_version: str | None,
) -> None:
    store = EngineStateStore(tmp_path / "state")
    instance_dir, runtime_secrets = store.prepare_instance("install-1")

    rendered = yaml.safe_load(
        render_engine_config(
            instance_dir / "config.yaml",
            host="127.0.0.1",
            port=18231,
            auth_dir=store.auth_dir,
            runtime_secrets=runtime_secrets,
            sources=(),
            state_store=store,
            engine_version=engine_version,
        )
    )

    assert "server" not in rendered


@pytest.mark.parametrize("page_size", [4096, 16384])
@pytest.mark.parametrize("mode", ["both_valid", "only_meta0_valid", "only_meta1_valid", "no_freelist_sync", "branch_root"])
def test_quarantine_leaves_valid_bbolt_kv_db_untouched(
    tmp_path: Path,
    page_size: int,
    mode: str,
) -> None:
    store = EngineStateStore(tmp_path / "state")
    store.audit_auth_permissions()
    kv_path = store.auth_dir / "kv.db"

    zero_page = b"\x00" * page_size
    if mode == "both_valid":
        raw = _build_bbolt_bytes(page_size)
    elif mode == "only_meta0_valid":
        raw = _build_bbolt_bytes(page_size, meta1=zero_page)
    elif mode == "only_meta1_valid":
        raw = _build_bbolt_bytes(page_size, meta0=zero_page)
    elif mode == "no_freelist_sync":
        # bbolt writes pgidNoFreelist (0xFFFFFFFFFFFFFFFF) when NoFreelistSync=true (periodic mode).
        raw = _build_bbolt_bytes(
            page_size,
            meta0=_pack_meta_page(
                pgid=0, page_size=page_size, freelist_pgid=_BBOLT_PGID_NO_FREELIST, total_pgid=4, txid=5
            ),
            meta1=_pack_meta_page(
                pgid=1, page_size=page_size, freelist_pgid=_BBOLT_PGID_NO_FREELIST, total_pgid=4, txid=4
            ),
            freelist_pgid=_BBOLT_PGID_NO_FREELIST,
        )
    else:
        raw = _build_bbolt_bytes(
            page_size,
            freelist_pgid=_BBOLT_PGID_NO_FREELIST,
            root_flags=_BBOLT_BRANCH_FLAG,
        )
    _write_private_file(kv_path, raw)

    assert store.quarantine_corrupt_kv_store() is None
    assert kv_path.read_bytes() == raw
    assert list(store.auth_dir.glob("kv.db.corrupt.*")) == []


def test_quarantine_skips_missing_and_empty_kv_db(tmp_path: Path) -> None:
    store = EngineStateStore(tmp_path / "state")
    assert store.quarantine_corrupt_kv_store() is None
    assert store.quarantine_corrupt_kv_store(force=True) is None

    store.audit_auth_permissions()
    kv_path = store.auth_dir / "kv.db"
    _write_private_file(kv_path, b"")

    assert store.quarantine_corrupt_kv_store() is None
    assert store.quarantine_corrupt_kv_store(force=True) is None
    assert kv_path.exists()
    assert kv_path.stat().st_size == 0


@pytest.mark.parametrize(
    ("case", "payload"),
    [
        ("truncated", b"short-corrupt-header"),
        ("all_zero", b"\x00" * (2 * 4096)),
        (
            "bad_magic",
            _build_bbolt_bytes(
                4096,
                meta0=_pack_meta_page(pgid=0, page_size=4096, magic=0xDEADBEEF),
                meta1=_pack_meta_page(pgid=1, page_size=4096, magic=0xDEADBEEF),
            ),
        ),
        (
            "bad_version",
            _build_bbolt_bytes(
                4096,
                meta0=_pack_meta_page(pgid=0, page_size=4096, version=1),
                meta1=_pack_meta_page(pgid=1, page_size=4096, version=1),
            ),
        ),
        (
            "bad_checksum",
            _build_bbolt_bytes(
                16384,
                meta0=_pack_meta_page(pgid=0, page_size=16384, corrupt_checksum=True),
                meta1=_pack_meta_page(pgid=1, page_size=16384, corrupt_checksum=True),
            ),
        ),
        (
            "total_pgid_exceeds_file_size",
            _build_bbolt_bytes(
                4096,
                meta0=_pack_meta_page(pgid=0, page_size=4096, total_pgid=10),
                meta1=_pack_meta_page(pgid=1, page_size=4096, total_pgid=10),
                total_pages=4,
            ),
        ),
        (
            "active_meta1_higher_txid_truncated_while_meta0_fits",
            _build_bbolt_bytes(
                16384,
                meta0=_pack_meta_page(pgid=0, page_size=16384, total_pgid=4, txid=5),
                meta1=_pack_meta_page(pgid=1, page_size=16384, total_pgid=12, txid=6),
                total_pages=4,
            ),
        ),
        (
            "active_meta0_higher_txid_truncated_while_meta1_fits",
            _build_bbolt_bytes(
                16384,
                meta0=_pack_meta_page(pgid=0, page_size=16384, total_pgid=12, txid=7),
                meta1=_pack_meta_page(pgid=1, page_size=16384, total_pgid=4, txid=6),
                total_pages=4,
            ),
        ),
        (
            "active_total_pgid_below_two",
            _build_bbolt_bytes(
                4096,
                meta0=_pack_meta_page(pgid=0, page_size=4096, total_pgid=1, txid=3),
                meta1=_pack_meta_page(pgid=1, page_size=4096, total_pgid=4, txid=2),
                total_pages=4,
            ),
        ),
        (
            "missing_meta_flag",
            _build_bbolt_bytes(
                4096,
                meta0=_pack_meta_page(pgid=0, page_size=4096, flags=0),
                meta1=_pack_meta_page(pgid=1, page_size=4096, flags=0),
            ),
        ),
        (
            "wrong_pgid",
            _build_bbolt_bytes(
                4096,
                meta0=_pack_meta_page(pgid=1, page_size=4096),
                meta1=_pack_meta_page(pgid=0, page_size=4096),
            ),
        ),
        # Valid meta0/meta1 + zeroed active root page 5 ("Page expected to be: 5, self identifies as 0")
        (
            "valid_meta_zeroed_root_page",
            _build_bbolt_bytes(
                16384,
                root_pgid=5,
                freelist_pgid=_BBOLT_PGID_NO_FREELIST,
                total_pages=6,
                pages={5: b"\x00" * 16384},
            ),
        ),
        # Valid meta0/meta1 + bad root page flags
        (
            "valid_meta_bad_root_page_flags",
            _build_bbolt_bytes(
                4096,
                freelist_pgid=_BBOLT_PGID_NO_FREELIST,
                pages={3: _pack_page_header(pgid=3, page_size=4096, flags=_BBOLT_META_FLAG)},
            ),
        ),
        # Valid meta0/meta1 + root page overflow past total_pgid
        (
            "valid_meta_root_overflow_past_total_pgid",
            _build_bbolt_bytes(
                4096,
                freelist_pgid=_BBOLT_PGID_NO_FREELIST,
                total_pages=4,
                pages={3: struct.pack("<QHHI", 3, _BBOLT_LEAF_FLAG, 0, 2).ljust(4096, b"\x00")},
            ),
        ),
        # Valid meta0/meta1 + zeroed freelist page
        (
            "valid_meta_zeroed_freelist_page",
            _build_bbolt_bytes(
                4096,
                freelist_pgid=2,
                root_pgid=3,
                total_pages=4,
                pages={
                    2: b"\x00" * 4096,
                    3: _pack_page_header(pgid=3, page_size=4096, flags=_BBOLT_LEAF_FLAG),
                },
            ),
        ),
        # Valid meta0/meta1 + freelist page collides with root_pgid
        (
            "valid_meta_freelist_collides_with_root",
            _build_bbolt_bytes(
                4096,
                freelist_pgid=3,
                root_pgid=3,
                total_pages=4,
                pages={3: _pack_page_header(pgid=3, page_size=4096, flags=_BBOLT_LEAF_FLAG)},
            ),
        ),
        # Valid meta0/meta1 + freelist page overflow collides with root_pgid
        (
            "valid_meta_freelist_overflow_overlaps_root",
            _build_bbolt_bytes(
                4096,
                freelist_pgid=2,
                root_pgid=3,
                total_pages=5,
                pages={
                    2: struct.pack("<QHHI", 2, _BBOLT_FREELIST_FLAG, 0, 1).ljust(4096, b"\x00"),
                    3: _pack_page_header(pgid=3, page_size=4096, flags=_BBOLT_LEAF_FLAG),
                },
            ),
        ),
    ],
)
def test_quarantine_moves_corrupt_kv_db_preserves_oauth_and_passes_auth_audit(
    tmp_path: Path,
    case: str,
    payload: bytes,
) -> None:
    store = EngineStateStore(tmp_path / "state")
    store.audit_auth_permissions()
    oauth_path = store.auth_dir / "claude-user.json"
    _write_private_file(oauth_path, b'{"type":"claude","prefix":"avibe-test"}\n')
    kv_path = store.auth_dir / "kv.db"
    kv_path.write_bytes(payload)
    if os.name != "nt":
        os.chmod(kv_path, 0o644)

    backup = store.quarantine_corrupt_kv_store()

    assert backup is not None, case
    assert not kv_path.exists()
    assert backup.parent == store.auth_dir
    assert _CORRUPT_NAME_RE.fullmatch(backup.name) is not None
    assert backup.read_bytes() == payload
    if os.name != "nt":
        assert stat.S_IMODE(backup.lstat().st_mode) == 0o600
    assert oauth_path.read_bytes() == b'{"type":"claude","prefix":"avibe-test"}\n'
    store.audit_auth_permissions()


def test_quarantine_prunes_oldest_matching_backups_only_without_touching_prefix_neighbors(tmp_path: Path) -> None:
    store = EngineStateStore(tmp_path / "state")
    store.audit_auth_permissions()

    oldest = store.auth_dir / "kv.db.corrupt.20260101T000000Z-11111111"
    newer = store.auth_dir / "kv.db.corrupt.20260102T000000Z-22222222"
    oauth_path = store.auth_dir / "codex-user.json"
    custom_json = store.auth_dir / "kv.db.corrupt.00-custom.json"
    forensic_save = store.auth_dir / "kv.db.corrupt.00-forensic-save"
    zz_notes = store.auth_dir / "kv.db.corrupt.zz-notes.txt"
    _write_private_file(oldest, b"old-1")
    _write_private_file(newer, b"old-2")
    _write_private_file(oauth_path, b'{"type":"codex"}\n')
    _write_private_file(custom_json, b'{"type":"claude","prefix":"custom"}\n')
    _write_private_file(forensic_save, b"operator-forensic-copy")
    _write_private_file(zz_notes, b"operator-notes")

    symlink_target = tmp_path / "outside.bin"
    symlink_target.write_bytes(b"keep-target")
    symlink_backup = store.auth_dir / "kv.db.corrupt.20200101T000000Z-00000000"
    created_symlink = False
    try:
        symlink_backup.symlink_to(symlink_target)
        created_symlink = True
    except OSError:
        pass

    kv_path = store.auth_dir / "kv.db"
    _write_private_file(kv_path, b"corrupt-current")

    backup = store.quarantine_corrupt_kv_store()

    assert backup is not None
    assert not oldest.exists()
    assert newer.exists()
    assert backup.exists()
    assert oauth_path.read_bytes() == b'{"type":"codex"}\n'
    assert custom_json.read_bytes() == b'{"type":"claude","prefix":"custom"}\n'
    assert forensic_save.read_bytes() == b"operator-forensic-copy"
    assert zz_notes.read_bytes() == b"operator-notes"
    matching_regular_backups = [
        entry
        for entry in store.auth_dir.iterdir()
        if _CORRUPT_NAME_RE.fullmatch(entry.name) is not None and stat.S_ISREG(entry.lstat().st_mode)
    ]
    assert {entry.name for entry in matching_regular_backups} == {newer.name, backup.name}
    if created_symlink:
        assert symlink_backup.is_symlink()
        assert symlink_target.read_bytes() == b"keep-target"


def test_quarantine_skips_on_transient_read_oserror(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = EngineStateStore(tmp_path / "state")
    store.audit_auth_permissions()
    kv_path = store.auth_dir / "kv.db"
    raw = _build_bbolt_bytes(4096)
    _write_private_file(kv_path, raw)

    def failing_read(_fd: int, _offset: int, _size: int) -> bytes:
        raise OSError(errno.EIO, "transient read error")

    monkeypatch.setattr(state_module, "_read_exact_at", failing_read)

    assert store.quarantine_corrupt_kv_store() is None
    assert kv_path.read_bytes() == raw
    assert list(store.auth_dir.glob("kv.db.corrupt.*")) == []


def test_quarantine_refuses_symlink_and_directory_kv_db(tmp_path: Path) -> None:
    store = EngineStateStore(tmp_path / "state")
    store.audit_auth_permissions()
    kv_path = store.auth_dir / "kv.db"

    target = tmp_path / "external.bin"
    target.write_bytes(b"corrupt-looking-outside-file")
    try:
        kv_path.symlink_to(target)
    except OSError:
        pytest.skip("symlinks unavailable on this platform")

    assert store.quarantine_corrupt_kv_store() is None
    assert store.quarantine_corrupt_kv_store(force=True) is None
    assert kv_path.is_symlink()
    assert target.read_bytes() == b"corrupt-looking-outside-file"
    assert list(store.auth_dir.glob("kv.db.corrupt.*")) == []

    kv_path.unlink()
    kv_path.mkdir(mode=0o700)
    assert store.quarantine_corrupt_kv_store() is None
    assert store.quarantine_corrupt_kv_store(force=True) is None
    assert kv_path.is_dir()


@pytest.mark.skipif(os.name == "nt", reason="POSIX flock semantics")
def test_quarantine_skips_flock_held_corrupt_kv_db(tmp_path: Path) -> None:
    import fcntl

    store = EngineStateStore(tmp_path / "state")
    store.audit_auth_permissions()
    kv_path = store.auth_dir / "kv.db"
    _write_private_file(kv_path, b"corrupt-while-locked")

    fd = os.open(kv_path, os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert store.quarantine_corrupt_kv_store() is None
        assert store.quarantine_corrupt_kv_store(force=True) is None
        assert kv_path.exists()
        assert list(store.auth_dir.glob("kv.db.corrupt.*")) == []
    finally:
        os.close(fd)

    backup = store.quarantine_corrupt_kv_store()
    assert backup is not None
    assert not kv_path.exists()
    assert backup.read_bytes() == b"corrupt-while-locked"


def test_supervisor_start_quarantines_corrupt_kv_db_before_spawning_engine(tmp_path: Path) -> None:
    store = EngineStateStore(tmp_path / "state")
    store.audit_auth_permissions()
    kv_path = store.auth_dir / "kv.db"
    _write_private_file(kv_path, b"torn-kv-db-after-power-loss")

    observed_before_spawn: dict[str, object] = {}

    def fake_spawn(cmd: list[str], **kwargs: object) -> object:
        observed_before_spawn["kv_exists"] = kv_path.exists()
        observed_before_spawn["backups"] = [p.name for p in store.auth_dir.glob("kv.db.corrupt.*")]
        observed_before_spawn["config_text"] = Path(cmd[cmd.index("-config") + 1]).read_text(encoding="utf-8")
        raise OSError("stop-before-real-spawn")

    supervisor = EngineSupervisor(
        installer=_fake_installer(tmp_path),
        state_store=store,
        process_factory=fake_spawn,
    )

    with pytest.raises(EngineUnavailableError):
        supervisor.ensure_running()

    assert observed_before_spawn["kv_exists"] is False
    assert len(observed_before_spawn["backups"]) == 1
    assert _CORRUPT_NAME_RE.fullmatch(observed_before_spawn["backups"][0]) is not None
    rendered = yaml.safe_load(str(observed_before_spawn["config_text"]))
    assert rendered["server"]["kv-store"] == {
        "sync-mode": "periodic",
        "sync-interval": "5s",
        "ttl-refresh-threshold": 0.5,
    }


def test_supervisor_retries_once_after_pre_readiness_exit_with_header_valid_kv_db(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Deep interior-page bbolt panic passes header check, exits 2, quarantines kv.db once, and recovers on retry."""
    _stub_supervisor_os_process_hooks(monkeypatch)
    store = EngineStateStore(tmp_path / "state")
    store.audit_auth_permissions()
    kv_path = store.auth_dir / "kv.db"
    header_valid_bytes = _build_bbolt_bytes(16384, freelist_pgid=_BBOLT_PGID_NO_FREELIST)
    _write_private_file(kv_path, header_valid_bytes)

    attempts: list[dict[str, object]] = []

    def fake_spawn(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        attempt_index = len(attempts) + 1
        attempts.append({"attempt": attempt_index, "kv_exists": kv_path.exists(), "stderr": kwargs.get("stderr")})
        if attempt_index == 1:
            return SimpleNamespace(pid=41001, poll=lambda: 2, wait=lambda timeout=None: 2)
        return SimpleNamespace(pid=41002, poll=lambda: None, wait=lambda timeout=None: 0)

    monkeypatch.setattr(EngineClient, "health", lambda self: True)
    monkeypatch.setattr(EngineClient, "management_request", lambda self, _m, _p, **_kw: {"files": []})

    supervisor = EngineSupervisor(
        installer=_fake_installer(tmp_path),
        state_store=store,
        process_factory=fake_spawn,
        startup_timeout=1.0,
    )

    connection = supervisor.ensure_running()

    assert connection is not None
    assert len(attempts) == 2
    assert attempts[0]["kv_exists"] is True
    assert attempts[1]["kv_exists"] is False
    assert not kv_path.exists()
    backups = [entry for entry in store.auth_dir.iterdir() if _CORRUPT_NAME_RE.fullmatch(entry.name)]
    assert len(backups) == 1
    assert backups[0].read_bytes() == header_valid_bytes
    store.audit_auth_permissions()
    supervisor._process = None


def test_supervisor_limits_kv_quarantine_retry_to_once_when_second_attempt_also_exits(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_supervisor_os_process_hooks(monkeypatch)
    store = EngineStateStore(tmp_path / "state")
    store.audit_auth_permissions()
    kv_path = store.auth_dir / "kv.db"
    header_valid_bytes = _build_bbolt_bytes(4096, freelist_pgid=_BBOLT_PGID_NO_FREELIST)
    _write_private_file(kv_path, header_valid_bytes)

    spawn_count = 0

    def fake_spawn(_cmd: list[str], **_kwargs: object) -> SimpleNamespace:
        nonlocal spawn_count
        spawn_count += 1
        if spawn_count == 2:
            # Even if attempt 2 recreated kv.db before crashing, startup must not loop past 1 retry.
            _write_private_file(kv_path, header_valid_bytes)
        return SimpleNamespace(pid=42000 + spawn_count, poll=lambda: 2, wait=lambda timeout=None: 2)

    supervisor = EngineSupervisor(
        installer=_fake_installer(tmp_path),
        state_store=store,
        process_factory=fake_spawn,
        startup_timeout=1.0,
    )

    with pytest.raises(EngineUnavailableError) as exc_info:
        supervisor.ensure_running()

    assert exc_info.value.error_key == "models.engine.health_failed"
    assert spawn_count == 2


def test_supervisor_does_not_quarantine_or_retry_on_timeout_or_missing_kv_db(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_supervisor_os_process_hooks(monkeypatch)
    store = EngineStateStore(tmp_path / "state")
    store.audit_auth_permissions()
    kv_path = store.auth_dir / "kv.db"
    header_valid_bytes = _build_bbolt_bytes(4096, freelist_pgid=_BBOLT_PGID_NO_FREELIST)
    _write_private_file(kv_path, header_valid_bytes)

    # Case 1: readiness timeout (process stays alive, exit_code is None) -> do not quarantine or retry.
    timeout_spawns = 0

    def spawn_hang(_cmd: list[str], **_kwargs: object) -> SimpleNamespace:
        nonlocal timeout_spawns
        timeout_spawns += 1
        return SimpleNamespace(pid=43001, poll=lambda: None, wait=lambda timeout=None: 0)

    monkeypatch.setattr(EngineClient, "health", lambda self: False)
    supervisor = EngineSupervisor(
        installer=_fake_installer(tmp_path),
        state_store=store,
        process_factory=spawn_hang,
        startup_timeout=0.05,
    )

    with pytest.raises(EngineUnavailableError):
        supervisor.ensure_running()

    assert timeout_spawns == 1
    assert kv_path.read_bytes() == header_valid_bytes
    assert list(store.auth_dir.glob("kv.db.corrupt.*")) == []

    # Case 2: process exits immediately with no kv.db present -> do not retry.
    kv_path.unlink()
    missing_spawns = 0

    def spawn_exit(_cmd: list[str], **_kwargs: object) -> SimpleNamespace:
        nonlocal missing_spawns
        missing_spawns += 1
        return SimpleNamespace(pid=43002, poll=lambda: 2, wait=lambda timeout=None: 2)

    supervisor_no_kv = EngineSupervisor(
        installer=_fake_installer(tmp_path),
        state_store=store,
        process_factory=spawn_exit,
        startup_timeout=0.2,
    )

    with pytest.raises(EngineUnavailableError):
        supervisor_no_kv.ensure_running()

    assert missing_spawns == 1


@pytest.mark.skipif(os.name == "nt", reason="POSIX flock semantics")
def test_supervisor_does_not_loop_when_kv_db_is_locked(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import fcntl

    _stub_supervisor_os_process_hooks(monkeypatch)
    store = EngineStateStore(tmp_path / "state")
    store.audit_auth_permissions()
    kv_path = store.auth_dir / "kv.db"
    header_valid_bytes = _build_bbolt_bytes(4096, freelist_pgid=_BBOLT_PGID_NO_FREELIST)
    _write_private_file(kv_path, header_valid_bytes)

    spawns = 0

    def spawn_exit(_cmd: list[str], **_kwargs: object) -> SimpleNamespace:
        nonlocal spawns
        spawns += 1
        return SimpleNamespace(pid=44001, poll=lambda: 2, wait=lambda timeout=None: 2)

    fd = os.open(kv_path, os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        supervisor = EngineSupervisor(
            installer=_fake_installer(tmp_path),
            state_store=store,
            process_factory=spawn_exit,
            startup_timeout=0.2,
        )
        with pytest.raises(EngineUnavailableError):
            supervisor.ensure_running()
    finally:
        os.close(fd)

    assert spawns == 1
    assert kv_path.read_bytes() == header_valid_bytes
    assert list(store.auth_dir.glob("kv.db.corrupt.*")) == []


def test_supervisor_does_not_quarantine_or_retry_after_engine_answered_health(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_supervisor_os_process_hooks(monkeypatch)
    store = EngineStateStore(tmp_path / "state")
    store.audit_auth_permissions()
    kv_path = store.auth_dir / "kv.db"
    header_valid_bytes = _build_bbolt_bytes(4096, freelist_pgid=_BBOLT_PGID_NO_FREELIST)
    _write_private_file(kv_path, header_valid_bytes)

    spawns = 0
    exited = {"flag": False}

    def fake_spawn(_cmd: list[str], **_kwargs: object) -> SimpleNamespace:
        nonlocal spawns
        spawns += 1
        return SimpleNamespace(
            pid=45001,
            poll=lambda: 2 if exited["flag"] else None,
            wait=lambda timeout=None: 2,
        )

    def fail_grant_wait(_self: EngineSupervisor, _conn: object) -> bool:
        exited["flag"] = True
        return False

    monkeypatch.setattr(EngineClient, "health", lambda self: True)
    monkeypatch.setattr(EngineSupervisor, "_oauth_grants_listed_locked", fail_grant_wait)

    supervisor = EngineSupervisor(
        installer=_fake_installer(tmp_path),
        state_store=store,
        process_factory=fake_spawn,
        startup_timeout=0.5,
    )

    with pytest.raises(EngineUnavailableError):
        supervisor.ensure_running()

    assert spawns == 1
    assert kv_path.read_bytes() == header_valid_bytes
    assert list(store.auth_dir.glob("kv.db.corrupt.*")) == []


@pytest.mark.parametrize("exit_code", [1, 0, -9, -15])
def test_supervisor_does_not_quarantine_or_retry_on_non_panic_exit_codes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    exit_code: int,
) -> None:
    """Ordinary CLI/port/config errors (exit 1), clean exits (0), and signals must leave kv.db untouched."""
    _stub_supervisor_os_process_hooks(monkeypatch)
    store = EngineStateStore(tmp_path / "state")
    store.audit_auth_permissions()
    kv_path = store.auth_dir / "kv.db"
    header_valid_bytes = _build_bbolt_bytes(4096, freelist_pgid=_BBOLT_PGID_NO_FREELIST)
    _write_private_file(kv_path, header_valid_bytes)

    spawns = 0

    def fake_spawn(_cmd: list[str], **_kwargs: object) -> SimpleNamespace:
        nonlocal spawns
        spawns += 1
        return SimpleNamespace(pid=46001, poll=lambda: exit_code, wait=lambda timeout=None: exit_code)

    supervisor = EngineSupervisor(
        installer=_fake_installer(tmp_path),
        state_store=store,
        process_factory=fake_spawn,
        startup_timeout=0.5,
    )

    with pytest.raises(EngineUnavailableError) as exc_info:
        supervisor.ensure_running()

    assert exc_info.value.error_key == "models.engine.health_failed"
    assert spawns == 1
    assert kv_path.read_bytes() == header_valid_bytes
    assert list(store.auth_dir.glob("kv.db.corrupt.*")) == []
