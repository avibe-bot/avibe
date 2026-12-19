from __future__ import annotations

import hashlib
import json
import os
import shutil
import socket
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

from core import avault_verification
from storage.importer import ensure_sqlite_state
from tests.ui_server_test_helpers import _save_config, csrf_headers, remote_peer, remote_session_cookie
from vibe import api, avault_agent, cli, remote_access, ui_server
from vibe.authorization import http_authorization_policy


BASE_URL = "https://alex.avibe.bot"


class _FakeResidentPeer:
    """Minimal local AF_UNIX server responding only to ``{"type": "pubkey"}``."""

    def __init__(
        self,
        socket_path: Path,
        fingerprint: str | None = "fp_live_001",
        *,
        error: str | None = None,
    ) -> None:
        self.socket_path = socket_path
        self.fingerprint = fingerprint
        self.error = error
        self.requests: list[dict[str, Any]] = []
        self._ready = threading.Event()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def __enter__(self):
        self.socket_path.parent.mkdir(parents=True, exist_ok=True)
        self.socket_path.parent.chmod(0o700)
        self._thread.start()
        assert self._ready.wait(2.0)
        return self

    def __exit__(self, exc_type, exc, tb):
        self._stop.set()
        self._thread.join(2.0)
        self.socket_path.unlink(missing_ok=True)

    def _serve(self) -> None:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(str(self.socket_path))
            listener.listen(8)
            listener.settimeout(0.05)
            self._ready.set()
            while not self._stop.is_set():
                try:
                    conn, _ = listener.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                with conn:
                    raw_len = conn.recv(4)
                    if len(raw_len) < 4:
                        continue
                    length = int.from_bytes(raw_len, "big")
                    payload = json.loads(conn.recv(length).decode("utf-8"))
                    self.requests.append(payload)
                    if self.error is not None:
                        resp = {"ok": False, "error": self.error}
                    elif self.fingerprint is not None:
                        resp = {"ok": True, "result": {"public_key": "pk_ephemeral", "fingerprint": self.fingerprint}}
                    else:
                        resp = {"ok": False, "error": "malformed"}
                    body = json.dumps(resp).encode("utf-8")
                    conn.sendall(len(body).to_bytes(4, "big") + body)


def _make_short_home() -> Path:
    """Create a short-path temp AVIBE_HOME so AF_UNIX socket paths never exceed sun_path limits."""
    root = Path(tempfile.mkdtemp(prefix="avst-", dir="/tmp"))
    root.chmod(0o700)
    return root


def _seed_verified_binary(
    tmp_path: Path,
    monkeypatch,
    *,
    version: str = "0.1.18",
    payload: bytes = b"#!/bin/sh\necho avault-test\n",
    stage: bool = False,
) -> tuple[Path, avault_verification.VerifiedAvaultBinary, Path | None]:
    # The binary lives in pytest scratch space. Only the socket needs a short home.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    binary_path = bin_dir / "avault"
    binary_path.write_bytes(payload)
    binary_path.chmod(0o755)
    digest = hashlib.sha256(payload).hexdigest()
    target = avault_verification.avault_platform_target()[0] or "linux-arm64"
    table = avault_verification._DigestTable(
        releases={version: {target: (digest, len(payload))}},
        by_target_digest={target: {digest: (version, len(payload))}},
        by_target_sizes={target: frozenset({len(payload)})},
        versions=(version,),
    )
    monkeypatch.setattr(avault_verification, "_load_digest_table", lambda: table)
    avault_verification.clear_avault_verification_cache()
    monkeypatch.setattr(api, "_configured_avault_cli_path", lambda: str(binary_path))
    monkeypatch.setattr(api, "_configured_avault_cli_path_readonly", lambda: str(binary_path))
    monkeypatch.setattr(api, "_managed_avault_is_unverified", lambda: False)
    monkeypatch.setattr(api, "_avault_store_args", lambda: ["--store", "file"])
    monkeypatch.setattr(api, "_AVAULT_AGENT_MANAGER", None)

    verified = avault_verification.resolve_verified_avault_uncached(configured_path=str(binary_path))
    assert verified is not None
    staged_path: Path | None = None
    if stage:
        launch = avault_verification.prepare_verified_avault_launch(configured_path=str(binary_path))
        staged_path = Path(launch.exec_path)
    return binary_path, verified, staged_path


def _write_sidecar(socket_path: Path, binary_path: Path, *, fingerprint: str, store_args: list[str]) -> Path:
    identity = avault_agent._binary_identity(str(binary_path))
    assert identity is not None
    sidecar = socket_path.with_name(f"{socket_path.name}.binary.json")
    sidecar.parent.mkdir(parents=True, exist_ok=True)
    sidecar.parent.chmod(0o700)
    sidecar.write_text(
        json.dumps({**identity, "store_args": list(store_args), "fingerprint": fingerprint}),
        encoding="utf-8",
    )
    return sidecar


def test_vault_agent_status_no_resident_agent_is_strictly_readonly(monkeypatch, tmp_path):
    home = _make_short_home()
    try:
        monkeypatch.setenv("AVIBE_HOME", str(home))
        _binary, verified, _staged = _seed_verified_binary(tmp_path, monkeypatch, stage=False)

        popen_spy = Mock(side_effect=AssertionError("must never spawn a process"))
        stage_spy = Mock(side_effect=AssertionError("must never stage binaries on status read"))
        ensure_spy = Mock(side_effect=AssertionError("must never call ensure_running"))
        reset_spy = Mock(side_effect=AssertionError("must never reset resident agent"))
        monkeypatch.setattr(subprocess, "Popen", popen_spy)
        monkeypatch.setattr(avault_verification, "prepare_verified_avault_launch", stage_spy)
        monkeypatch.setattr(avault_agent.AvaultAgentManager, "ensure_running", ensure_spy)
        monkeypatch.setattr(avault_agent.AvaultAgentManager, "ensure_current_binary", ensure_spy)
        monkeypatch.setattr(api, "_reset_avault_agent_after_binary_change", reset_spy)

        status = api.get_vault_agent_status()

        assert status["ok"] is True
        assert status["supported"] is True
        assert status["status"] == "not_running"
        assert status["running"] is False
        assert status["pid"] is None
        assert status["binary_verified"] is True
        assert status["verified_version"] == "0.1.18"
        assert status["verified_sha256"] == verified.sha256
        assert status["socket_present"] is False
        assert status["sidecar_present"] is False
        assert status["sidecar_matches_verified_binary"] is None
        assert status["peer_matches_sidecar"] is None
        assert status["peer_matches_verified_binary"] is None
        assert status["matches_verified_binary"] is None
        # Must not create run/, socket, lockfile, or verified-avault staging dir.
        assert not (home / "run").exists()
        assert api._AVAULT_AGENT_MANAGER is None
    finally:
        shutil.rmtree(home, ignore_errors=True)


def test_vault_agent_status_matches_live_peer_and_staged_binary_across_restart(monkeypatch, tmp_path):
    home = _make_short_home()
    try:
        monkeypatch.setenv("AVIBE_HOME", str(home))
        _binary, verified, staged = _seed_verified_binary(tmp_path, monkeypatch, stage=True)
        assert staged is not None
        socket_path = home / "run" / "avault.sock"
        _write_sidecar(socket_path, staged, fingerprint="fp_upgrade_keep_pid", store_args=["--store", "file"])

        # Simulate a freshly restarted Avibe service (no in-memory _AVAULT_AGENT_MANAGER)
        # observing an existing resident peer that survived the upgrade.
        monkeypatch.setattr(api, "_AVAULT_AGENT_MANAGER", None)
        popen_spy = Mock(side_effect=AssertionError("must never spawn or replace"))
        monkeypatch.setattr(subprocess, "Popen", popen_spy)

        with _FakeResidentPeer(socket_path, fingerprint="fp_upgrade_keep_pid") as peer:
            status = api.get_vault_agent_status()

        assert status["ok"] is True
        assert status["status"] == "ready"
        assert status["running"] is True
        assert status["pid"] == os.getpid()
        assert status["binary_verified"] is True
        assert status["verified_version"] == "0.1.18"
        assert status["verified_sha256"] == verified.sha256
        assert status["socket_present"] is True
        assert status["sidecar_present"] is True
        assert status["sidecar_matches_verified_binary"] is True
        assert status["peer_matches_sidecar"] is True
        assert status["peer_matches_verified_binary"] is True
        assert status["matches_verified_binary"] is True
        assert peer.requests == [{"type": "pubkey"}]
    finally:
        shutil.rmtree(home, ignore_errors=True)


def test_vault_agent_status_detects_sidecar_and_peer_mismatches_without_mutation(monkeypatch, tmp_path):
    home = _make_short_home()
    try:
        monkeypatch.setenv("AVIBE_HOME", str(home))
        _binary, _verified, staged = _seed_verified_binary(tmp_path, monkeypatch, version="0.1.18", stage=True)
        assert staged is not None
        socket_path = home / "run" / "avault.sock"

        # Case 1: Sidecar points to a different (older) binary on disk.
        older_bin = tmp_path / "bin" / "avault-old"
        older_bin.write_bytes(b"#!/bin/sh\necho old\n")
        older_bin.chmod(0o755)
        sidecar = _write_sidecar(socket_path, older_bin, fingerprint="fp_old", store_args=["--store", "file"])
        before_sidecar = sidecar.read_text(encoding="utf-8")

        with _FakeResidentPeer(socket_path, fingerprint="fp_old"):
            status_stale = api.get_vault_agent_status()

        assert status_stale["status"] == "mismatch"
        assert status_stale["running"] is True
        assert status_stale["pid"] == os.getpid()
        assert status_stale["sidecar_present"] is True
        assert status_stale["sidecar_matches_verified_binary"] is False
        assert status_stale["peer_matches_sidecar"] is True
        assert status_stale["peer_matches_verified_binary"] is False
        assert status_stale["matches_verified_binary"] is False
        assert sidecar.read_text(encoding="utf-8") == before_sidecar

        # Case 2: Sidecar matches current binary, but listening peer has a different fingerprint.
        _write_sidecar(socket_path, staged, fingerprint="fp_expected", store_args=["--store", "file"])
        with _FakeResidentPeer(socket_path, fingerprint="fp_other"):
            status_fp = api.get_vault_agent_status()

        assert status_fp["status"] == "mismatch"
        assert status_fp["running"] is True
        assert status_fp["sidecar_matches_verified_binary"] is True
        assert status_fp["peer_matches_sidecar"] is False
        assert status_fp["peer_matches_verified_binary"] is False
        assert status_fp["matches_verified_binary"] is False

        # Case 3: Untrusted symlink on avault.sock must fail closed without connecting.
        socket_path.unlink(missing_ok=True)
        decoy = home / "decoy.sock"
        socket_path.symlink_to(decoy)
        status_symlink = api.get_vault_agent_status()
        assert status_symlink["status"] == "untrusted_socket_path"
        assert status_symlink["running"] is False
        assert status_symlink["pid"] is None
        assert status_symlink["matches_verified_binary"] is False
        assert socket_path.is_symlink()
    finally:
        shutil.rmtree(home, ignore_errors=True)


def test_vault_agent_status_http_route_is_local_or_owner_only_and_not_on_status(tmp_path, monkeypatch):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    config = _save_config(tmp_path, paired=True, instance_kind="organization")
    ensure_sqlite_state()

    fake_status = {
        "ok": True,
        "supported": True,
        "status": "not_running",
        "running": False,
        "pid": None,
        "binary_verified": True,
        "managed_binary_unverified": False,
        "verified_version": "0.1.18",
        "verified_sha256": "a" * 64,
        "verified_path": "/usr/local/bin/avault",
        "socket_present": False,
        "sidecar_present": False,
        "sidecar_matches_verified_binary": None,
        "peer_matches_sidecar": None,
        "peer_matches_verified_binary": None,
        "matches_verified_binary": None,
    }
    status_spy = Mock(return_value=fake_status)
    monkeypatch.setattr(api, "get_vault_agent_status", status_spy)

    # Policy check.
    assert http_authorization_policy("GET", "/api/vault/agent/status").minimum_role == "owner"

    # 1. Local caller (owner context): 200 + Cache-Control: no-store.
    local_client = ui_server.app.test_client()
    local_resp = local_client.get("/api/vault/agent/status")
    assert local_resp.status_code == 200
    assert local_resp.headers.get("Cache-Control") == "no-store"
    assert local_resp.get_json() == fake_status

    # /status must NOT expose resident helper / process facts or call get_vault_agent_status.
    status_spy.reset_mock()
    public_status = local_client.get("/status")
    assert public_status.status_code == 200
    public_body = public_status.get_json() or {}
    assert "vault_agent" not in public_body
    assert "avault" not in public_body
    assert status_spy.call_count == 0

    def _remote_get(role: str | None):
        client = ui_server.app.test_client()
        if role is not None:
            client.set_cookie(
                remote_access.SESSION_COOKIE_NAME,
                remote_session_cookie(
                    config,
                    f"{role}@example.com",
                    role,
                    role=role,
                    access_source="owner" if role == "owner" else "organization_group",
                    organization_id="org-1",
                    organization_member_id=f"membership-{role}",
                    organization_role="owner" if role == "owner" else "member",
                    group_ids=[],
                ),
                domain="alex.avibe.bot",
            )
        return client.get("/api/vault/agent/status", base_url=BASE_URL, environ_base=remote_peer())

    # 2. Signed-in remote Owner: 200.
    owner_resp = _remote_get("owner")
    assert owner_resp.status_code == 200
    assert owner_resp.get_json() == fake_status

    # 3. Signed-in remote Member & Viewer: 403 forbidden.
    assert _remote_get("member").status_code == 403
    assert _remote_get("viewer").status_code == 403

    # 4. Unauthenticated remote caller: 401/403.
    assert _remote_get(None).status_code in {401, 403}


@pytest.mark.parametrize("language", ["en", "zh"])
def test_doctor_vault_agent_section_reports_same_facts_without_spawning(monkeypatch, tmp_path, language):
    home = _make_short_home()
    try:
        monkeypatch.setenv("AVIBE_HOME", str(home))
        _binary, verified, staged = _seed_verified_binary(tmp_path, monkeypatch, stage=True)
        assert staged is not None
        socket_path = home / "run" / "avault.sock"
        _write_sidecar(socket_path, staged, fingerprint="fp_doc_001", store_args=["--store", "file"])

        popen_spy = Mock(side_effect=AssertionError("doctor must never spawn avault agent"))
        monkeypatch.setattr(subprocess, "Popen", popen_spy)

        # Case 1: Live matching peer.
        with _FakeResidentPeer(socket_path, fingerprint="fp_doc_001"):
            items = cli._vault_agent_doctor_items(language=language)

        codes = [item["code"] for item in items]
        assert codes == ["vault.agent.binary.verified", "vault.agent.ready"]
        assert items[0]["status"] == "pass"
        assert verified.sha256 in items[0]["message"]
        assert "0.1.18" in items[0]["message"]
        assert items[1]["status"] == "pass"
        assert str(os.getpid()) in items[1]["message"]
        assert items[1]["matches_verified_binary"] is True
        assert items[1]["sidecar_matches_verified_binary"] is True
        assert items[1]["peer_matches_verified_binary"] is True

        # Case 2: No resident agent running -> pass, says not running, leaves state untouched.
        socket_path.unlink(missing_ok=True)
        items_idle = cli._vault_agent_doctor_items(language=language)
        assert [item["code"] for item in items_idle] == ["vault.agent.binary.verified", "vault.agent.not_running"]
        assert items_idle[1]["status"] == "pass"
        assert items_idle[1]["running"] is False
        assert items_idle[1].get("pid") is None
    finally:
        shutil.rmtree(home, ignore_errors=True)


def test_vault_agent_status_stale_socket_and_unverified_binary_not_mutated(monkeypatch):
    home = _make_short_home()
    try:
        monkeypatch.setenv("AVIBE_HOME", str(home))
        # Create an unverified binary and a stale (unconnected) Unix socket file.
        bin_dir = home / "bin"
        bin_dir.mkdir(parents=True, exist_ok=True)
        bad_bin = bin_dir / "avault"
        bad_bin.write_bytes(b"#!/bin/sh\necho untrusted\n")
        bad_bin.chmod(0o755)
        monkeypatch.setattr(api, "_configured_avault_cli_path", lambda: str(bad_bin))
        monkeypatch.setattr(api, "_configured_avault_cli_path_readonly", lambda: str(bad_bin))
        monkeypatch.setattr(api, "_managed_avault_is_unverified", lambda: True)
        monkeypatch.setattr(api, "_AVAULT_AGENT_MANAGER", None)
        monkeypatch.setattr(avault_verification, "resolve_verified_avault_uncached", lambda **kw: None)

        socket_path = home / "run" / "avault.sock"
        socket_path.parent.mkdir(parents=True, exist_ok=True)
        socket_path.parent.chmod(0o700)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.bind(str(socket_path))
        assert socket_path.exists()

        status = api.get_vault_agent_status()
        assert status["status"] == "binary_unverified"
        assert status["running"] is False
        assert status["pid"] is None
        assert status["binary_verified"] is False
        assert status["managed_binary_unverified"] is True
        assert status["socket_present"] is True
        # Stale socket must NOT be unlinked by a read-only status probe.
        assert socket_path.exists()
    finally:
        shutil.rmtree(home, ignore_errors=True)


def test_vault_agent_status_busy_pubkey_reports_probe_failed_not_mismatch(monkeypatch, tmp_path):
    home = _make_short_home()
    try:
        monkeypatch.setenv("AVIBE_HOME", str(home))
        _binary, _verified, staged = _seed_verified_binary(tmp_path, monkeypatch, stage=True)
        assert staged is not None
        socket_path = home / "run" / "avault.sock"
        _write_sidecar(socket_path, staged, fingerprint="fp_busy_ok", store_args=["--store", "file"])

        with _FakeResidentPeer(socket_path, error="agent is busy"):
            status = api.get_vault_agent_status()
            doctor_items = cli._vault_agent_doctor_items(language="en")

        assert status["status"] == "probe_failed"
        assert status["running"] is True
        assert status["pid"] == os.getpid()
        assert status["sidecar_matches_verified_binary"] is True
        assert status["peer_matches_sidecar"] is None
        assert status["peer_matches_verified_binary"] is None
        assert status["matches_verified_binary"] is None
        assert [item["code"] for item in doctor_items] == ["vault.agent.binary.verified", "vault.agent.peer_probe_failed"]
        assert doctor_items[1]["status"] == "warn"
    finally:
        shutil.rmtree(home, ignore_errors=True)


def test_vault_agent_status_does_not_trigger_config_recovery_on_malformed_config(monkeypatch):
    home = _make_short_home()
    try:
        monkeypatch.setenv("AVIBE_HOME", str(home))
        cfg_dir = home / "config"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        cfg_path = cfg_dir / "config.json"
        malformed = "{not valid json"
        cfg_path.write_text(malformed, encoding="utf-8")
        monkeypatch.setattr(api, "_AVAULT_AGENT_MANAGER", None)
        monkeypatch.setattr(api, "_managed_avault_is_unverified", lambda: False)
        monkeypatch.setattr(avault_verification, "resolve_verified_avault_uncached", lambda **kw: None)

        # 1. Direct helper call.
        status = api.get_vault_agent_status()
        assert status["ok"] is True
        assert status["status"] == "binary_missing"
        assert cfg_path.read_text(encoding="utf-8") == malformed
        assert sorted(p.name for p in cfg_dir.iterdir()) == ["config.json"]

        # 2. Real direct-loopback HTTP GET /api/vault/agent/status.
        client = ui_server.app.test_client()
        local_resp = client.get("/api/vault/agent/status")
        assert local_resp.status_code == 200
        assert local_resp.get_json()["status"] == "binary_missing"
        assert cfg_path.read_text(encoding="utf-8") == malformed
        assert sorted(p.name for p in cfg_dir.iterdir()) == ["config.json"]

        # 3. Real non-loopback HTTP GET /api/vault/agent/status fails closed without recovery writes.
        remote_resp = client.get(
            "/api/vault/agent/status",
            base_url=BASE_URL,
            environ_base=remote_peer(),
        )
        assert remote_resp.status_code == 503
        assert cfg_path.read_text(encoding="utf-8") == malformed
        assert sorted(p.name for p in cfg_dir.iterdir()) == ["config.json"]
    finally:
        shutil.rmtree(home, ignore_errors=True)


def test_find_existing_staged_avault_identity_respects_primary_root_precedence(monkeypatch, tmp_path):
    home = _make_short_home()
    fallback_parent = _make_short_home()
    symlink_holder = _make_short_home()
    try:
        monkeypatch.setenv("AVIBE_HOME", str(home))
        _binary, verified, _staged = _seed_verified_binary(tmp_path, monkeypatch, stage=False)
        fallback_root = fallback_parent / "fallback-stage"
        fallback_root.mkdir(mode=0o700)
        fallback_root.chmod(0o700)
        gen_dir = fallback_root / f"{verified.version}-{verified.sha256[:16]}"
        gen_dir.mkdir(mode=0o700)
        gen_dir.chmod(0o700)
        gen_bin = gen_dir / avault_verification.avault_binary_name_for_target(verified.target)
        gen_bin.write_bytes(Path(verified.resolved_path).read_bytes())
        gen_bin.chmod(0o500)
        monkeypatch.setattr(
            avault_verification,
            "_os_staging_fallback_candidates",
            lambda: [(fallback_root, fallback_parent)],
        )

        # Case 1: Primary root (home/run/verified-avault) is absent but creatable ->
        # must stop at primary without creating it and must NOT match the fallback copy.
        assert avault_verification.find_existing_staged_avault_identity(verified) is None
        assert not (home / "run").exists()

        # Case 2: Primary root exists as owned 0755 (repairable by _select_staging_root) ->
        # must stop at primary without chmodding it and must NOT match the fallback copy.
        primary_root = home / "run" / "verified-avault"
        primary_root.mkdir(parents=True, mode=0o755)
        primary_root.chmod(0o755)
        assert avault_verification.find_existing_staged_avault_identity(verified) is None
        assert (primary_root.stat().st_mode & 0o777) == 0o755

        # Case 3: Owned 0700 primary rejected by Darwin ACL -> NOT repairable;
        # must fall through to the valid fallback root.
        primary_root.chmod(0o700)
        primary_ino = primary_root.stat().st_ino
        real_acl = avault_verification._darwin_fd_acl_is_trusted

        def _reject_primary_acl(fd, uid, *, reject_inheritable_mutation=False):
            if os.fstat(fd).st_ino == primary_ino:
                return False
            return real_acl(fd, uid, reject_inheritable_mutation=reject_inheritable_mutation)

        monkeypatch.setattr(avault_verification, "_darwin_fd_acl_is_trusted", _reject_primary_acl)
        monkeypatch.setattr(
            avault_verification,
            "_validate_private_dir_strict",
            lambda path, *, reject_inheritable_mutation=False: path.lstat().st_ino != primary_ino,
        )
        matched_fallback = avault_verification.find_existing_staged_avault_identity(verified)
        assert matched_fallback == avault_agent._binary_identity(str(gen_bin))

        # Case 4: Positive fallback match through a symlinked OS-owned anchor
        # (matching macOS /var -> /private/var) when primary is noexec.
        monkeypatch.undo()
        monkeypatch.setenv("AVIBE_HOME", str(home))
        _binary, verified, _staged = _seed_verified_binary(tmp_path, monkeypatch, stage=False)
        anchor_alias = symlink_holder / "var_alias"
        anchor_alias.symlink_to(fallback_parent)
        monkeypatch.setattr(
            avault_verification,
            "_os_staging_fallback_candidates",
            lambda: [(anchor_alias / "fallback-stage", anchor_alias)],
        )
        real_noexec = avault_verification._path_is_noexec
        monkeypatch.setattr(
            avault_verification,
            "_path_is_noexec",
            lambda path: True if str(path).startswith(str(home.resolve())) else real_noexec(path),
        )
        aliased_identity = avault_verification.find_existing_staged_avault_identity(verified)
        expected_sidecar_identity = avault_agent._binary_identity(str(gen_bin))
        assert aliased_identity == expected_sidecar_identity

        socket_path = home / "run" / "avault.sock"
        _write_sidecar(socket_path, gen_bin, fingerprint="fp_fallback_ok", store_args=["--store", "file"])
        with _FakeResidentPeer(socket_path, fingerprint="fp_fallback_ok"):
            status = api.get_vault_agent_status()
        assert status["status"] == "ready"
        assert status["sidecar_matches_verified_binary"] is True
        assert status["peer_matches_verified_binary"] is True
        assert status["matches_verified_binary"] is True
    finally:
        shutil.rmtree(home, ignore_errors=True)
        shutil.rmtree(fallback_parent, ignore_errors=True)
        shutil.rmtree(symlink_holder, ignore_errors=True)


def test_doctor_http_filters_vault_agent_group_for_members_live_and_cached(tmp_path, monkeypatch):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    config = _save_config(tmp_path, paired=True, instance_kind="organization")
    ensure_sqlite_state()

    fake_report = {
        "mode": "fast",
        "groups": [
            {"name": "Runtime", "items": [{"status": "pass", "message": "ok", "code": "runtime.ok"}]},
            {
                "name": "Vault Resident Helper",
                "items": [
                    {
                        "status": "pass",
                        "message": "Verified avault binary: 0.1.18 (sha256 " + "b" * 64 + ")",
                        "code": "vault.agent.binary.verified",
                        "verified_sha256": "b" * 64,
                    },
                    {
                        "status": "warn",
                        "message": "Resident avault helper PID 42424 is listening",
                        "code": "vault.agent.sidecar_mismatch",
                        "pid": 42424,
                    },
                ],
            },
        ],
        "summary": {"pass": 2, "warn": 1, "fail": 0},
        "ok": True,
    }

    def _fake_doctor(*, deep=False, language="en"):
        from config import paths

        doctor_path = paths.get_runtime_doctor_path()
        doctor_path.parent.mkdir(parents=True, exist_ok=True)
        doctor_path.write_text(json.dumps(fake_report), encoding="utf-8")
        return fake_report

    monkeypatch.setattr(cli, "_doctor", _fake_doctor)

    def _connect(role: str):
        client = ui_server.app.test_client()
        client.set_cookie(
            remote_access.SESSION_COOKIE_NAME,
            remote_session_cookie(
                config,
                f"{role}@example.com",
                role,
                role=role,
                access_source="owner" if role == "owner" else "organization_group",
                organization_id="org-1",
                organization_member_id=f"membership-{role}",
                organization_role="owner" if role == "owner" else "member",
                group_ids=[],
            ),
            domain="alex.avibe.bot",
        )
        headers = csrf_headers(client, base_url=BASE_URL)
        return client, headers

    owner_client, owner_headers = _connect("owner")
    member_client, member_headers = _connect("member")

    # 1. Owner POST sees Vault Resident Helper group and persists full report.
    owner_post = owner_client.post(
        "/api/doctor", json={}, headers=owner_headers, base_url=BASE_URL, environ_base=remote_peer()
    )
    assert owner_post.status_code == 200
    assert any(g["name"] == "Vault Resident Helper" for g in owner_post.get_json()["groups"])

    # 2. Member GET reading the cached Owner report MUST NOT see Vault Resident Helper or PID/digest.
    member_get = member_client.get("/api/doctor", base_url=BASE_URL, environ_base=remote_peer())
    assert member_get.status_code == 200
    member_get_body = member_get.get_json()
    assert [g["name"] for g in member_get_body["groups"]] == ["Runtime"]
    assert member_get_body["summary"] == {"pass": 1, "warn": 0, "fail": 0}
    assert member_get_body["ok"] is True
    assert "42424" not in json.dumps(member_get_body)
    assert ("b" * 64) not in json.dumps(member_get_body)

    # 3. Member POST live response MUST also omit Vault Resident Helper and recompute summary.
    member_post = member_client.post(
        "/api/doctor", json={}, headers=member_headers, base_url=BASE_URL, environ_base=remote_peer()
    )
    assert member_post.status_code == 200
    member_post_body = member_post.get_json()
    assert [g["name"] for g in member_post_body["groups"]] == ["Runtime"]
    assert member_post_body["summary"] == {"pass": 1, "warn": 0, "fail": 0}
    assert "42424" not in json.dumps(member_post_body)

    # 4. Owner GET still sees full cached report.
    owner_get = owner_client.get("/api/doctor", base_url=BASE_URL, environ_base=remote_peer())
    assert owner_get.status_code == 200
    assert any(g["name"] == "Vault Resident Helper" for g in owner_get.get_json()["groups"])


def test_vault_agent_status_rejects_anonymous_public_proxy_synthetic_owner(tmp_path, monkeypatch):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    config = _save_config(tmp_path, paired=True, instance_kind="personal")
    config.ui.trusted_public_origins = ["https://panel.example.com"]
    config.save()
    monkeypatch.setenv(ui_server.TRUSTED_PROXY_IPS_ENV, "192.0.2.10")
    monkeypatch.delenv(ui_server.TRUSTED_PUBLIC_ORIGINS_ENV, raising=False)
    ensure_sqlite_state()

    # An unauthenticated declared public-origin proxy request receives a synthetic
    # non-remote Owner context in general Workbench access, but is NOT direct loopback
    # and MUST be denied on /api/vault/agent/status and stripped from /api/doctor.
    client = ui_server.app.test_client()
    proxy_headers = {
        "X-Forwarded-Host": "panel.example.com",
        "X-Forwarded-Proto": "https",
        "X-Forwarded-For": "203.0.113.10",
    }
    resp = client.get(
        "/api/vault/agent/status",
        base_url="http://127.0.0.1:5123",
        headers=proxy_headers,
        environ_base={"REMOTE_ADDR": "192.0.2.10"},
    )
    assert resp.status_code == 403
    assert resp.get_json()["error"] == "instance_access_forbidden"

    from config import paths

    doctor_path = paths.get_runtime_doctor_path()
    doctor_path.parent.mkdir(parents=True, exist_ok=True)
    doctor_path.write_text(
        json.dumps(
            {
                "mode": "fast",
                "groups": [
                    {"name": "Runtime", "items": [{"status": "pass", "message": "ok", "code": "runtime.ok"}]},
                    {
                        "name": "Vault Resident Helper",
                        "items": [{"status": "pass", "message": "PID 9999", "code": "vault.agent.ready", "pid": 9999}],
                    },
                ],
                "summary": {"pass": 2, "warn": 0, "fail": 0},
                "ok": True,
            }
        ),
        encoding="utf-8",
    )
    doc_resp = client.get(
        "/api/doctor",
        base_url="http://127.0.0.1:5123",
        headers=proxy_headers,
        environ_base={"REMOTE_ADDR": "192.0.2.10"},
    )
    assert doc_resp.status_code == 200
    assert [g["name"] for g in doc_resp.get_json()["groups"]] == ["Runtime"]
    assert "9999" not in json.dumps(doc_resp.get_json())
