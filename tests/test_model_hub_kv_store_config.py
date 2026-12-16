from __future__ import annotations

import os
import re
import stat
import struct
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import yaml

from core import private_fs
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
_BBOLT_META_FLAG = 0x04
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
        3,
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


def _build_bbolt_bytes(
    page_size: int,
    *,
    meta0: bytes | None = None,
    meta1: bytes | None = None,
    total_pages: int = 4,
) -> bytes:
    page0 = meta0 if meta0 is not None else _pack_meta_page(pgid=0, page_size=page_size, total_pgid=total_pages, txid=2)
    page1 = meta1 if meta1 is not None else _pack_meta_page(pgid=1, page_size=page_size, total_pgid=total_pages, txid=1)
    body = bytearray(page_size * total_pages)
    body[0 : len(page0)] = page0
    if total_pages >= 2:
        body[page_size : page_size + len(page1)] = page1
    return bytes(body)


def _write_private_file(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    private_fs.make_private_file(path)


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
@pytest.mark.parametrize("mode", ["both_valid", "only_meta0_valid", "only_meta1_valid", "no_freelist_sync"])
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
    else:
        # bbolt writes pgidNoFreelist (0xFFFFFFFFFFFFFFFF) when NoFreelistSync=true (periodic mode).
        raw = _build_bbolt_bytes(
            page_size,
            meta0=_pack_meta_page(pgid=0, page_size=page_size, freelist_pgid=0xFFFFFFFFFFFFFFFF, total_pgid=4, txid=5),
            meta1=_pack_meta_page(pgid=1, page_size=page_size, freelist_pgid=0xFFFFFFFFFFFFFFFF, total_pgid=4, txid=4),
        )
    _write_private_file(kv_path, raw)

    assert store.quarantine_corrupt_kv_store() is None
    assert kv_path.read_bytes() == raw
    assert list(store.auth_dir.glob("kv.db.corrupt.*")) == []


def test_quarantine_skips_missing_and_empty_kv_db(tmp_path: Path) -> None:
    store = EngineStateStore(tmp_path / "state")
    assert store.quarantine_corrupt_kv_store() is None

    store.audit_auth_permissions()
    kv_path = store.auth_dir / "kv.db"
    _write_private_file(kv_path, b"")

    assert store.quarantine_corrupt_kv_store() is None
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


def test_quarantine_prunes_oldest_regular_backups_only(tmp_path: Path) -> None:
    store = EngineStateStore(tmp_path / "state")
    store.audit_auth_permissions()

    oldest = store.auth_dir / "kv.db.corrupt.20260101T000000Z-11111111"
    newer = store.auth_dir / "kv.db.corrupt.20260102T000000Z-22222222"
    oauth_path = store.auth_dir / "codex-user.json"
    _write_private_file(oldest, b"old-1")
    _write_private_file(newer, b"old-2")
    _write_private_file(oauth_path, b'{"type":"codex"}\n')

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
    regular_backups = [
        entry
        for entry in store.auth_dir.glob("kv.db.corrupt.*")
        if stat.S_ISREG(entry.lstat().st_mode)
    ]
    assert {entry.name for entry in regular_backups} == {newer.name, backup.name}
    if created_symlink:
        assert symlink_backup.is_symlink()
        assert symlink_target.read_bytes() == b"keep-target"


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
    assert kv_path.is_symlink()
    assert target.read_bytes() == b"corrupt-looking-outside-file"
    assert list(store.auth_dir.glob("kv.db.corrupt.*")) == []

    kv_path.unlink()
    kv_path.mkdir(mode=0o700)
    assert store.quarantine_corrupt_kv_store() is None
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

    binary = tmp_path / "cli-proxy-api"
    binary.write_bytes(b"fake-binary")
    installer = MagicMock()
    installer.status.return_value = {
        "installed": True,
        "version": "8.1.20",
        "path": str(binary),
        "install_dir": str(tmp_path / "install-8.1.20"),
    }

    observed_before_spawn: dict[str, object] = {}

    def fake_spawn(cmd: list[str], **kwargs: object) -> object:
        observed_before_spawn["kv_exists"] = kv_path.exists()
        observed_before_spawn["backups"] = [p.name for p in store.auth_dir.glob("kv.db.corrupt.*")]
        observed_before_spawn["config_text"] = Path(cmd[cmd.index("-config") + 1]).read_text(encoding="utf-8")
        raise OSError("stop-before-real-spawn")

    supervisor = EngineSupervisor(
        installer=installer,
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
