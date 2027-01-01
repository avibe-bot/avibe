"""Closed-list download failure causes and automatic recovery after a full disk."""

from __future__ import annotations

import asyncio
import errno
import socket
import ssl
import urllib.error
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

from core.dependency_network import (
    DOWNLOAD_FAILURE_CAUSES,
    classify_download_failure_cause,
    dependency_error_details,
)
from core.handlers.model_hub.adapter import EngineEnsureResult, EngineHealth, EngineStatus
from core.handlers.model_hub.config_store import EngineUnavailableError as StoreEngineUnavailableError
from core.handlers.model_hub.config_store import ModelHubConfig
from core.handlers.model_hub.events import BoundedEventLog
from core.handlers.model_hub.oauth import OAuthFlowRegistry
from core.handlers.model_hub.provenance import BoundedProvenanceStore
from core.handlers.model_hub.revocations import CredentialRevocationJournal
from core.handlers.model_hub.service import ModelHubService
from core.handlers.model_hub.usage import BoundedUsageLedger
from tests.test_model_hub_api import FakeAdapter, MemoryStore
from vibe.model_hub_runtime.installer import EngineRuntimeManager
from vibe.model_hub_runtime.supervisor import EngineUnavailableError


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (socket.gaierror(8, "nodename nor servname"), "offline"),
        (TimeoutError("timed out"), "offline"),
        (ConnectionResetError("reset by peer"), "offline"),
        (OSError(errno.ENETUNREACH, "network unreachable"), "offline"),
        (OSError(errno.ENOSPC, "No space left on device"), "disk_full"),
        (ssl.SSLCertVerificationError(1, "cert verify failed"), "other"),
        (urllib.error.HTTPError("https://secret.example/pkg.tar.gz", 503, "Unavailable", {}, None), "other"),
        (PermissionError(errno.EACCES, "denied"), "other"),
    ],
)
def test_classify_download_failure_cause_maps_to_closed_list_only(exc, expected):
    details = dependency_error_details(exc, "https://secret.example/private/path.tar.gz?token=abc")
    cause = classify_download_failure_cause(details, os_errno=getattr(exc, "errno", None))
    assert cause == expected
    assert cause in DOWNLOAD_FAILURE_CAUSES
    # Never leaks a path, address, or error message text.
    assert "secret.example" not in cause
    assert "/" not in cause


class _StoreUnavailable(StoreEngineUnavailableError):
    def __init__(self, reason, cause=None):
        super().__init__("secret text")
        self.reason, self.download_failure_cause = reason, cause


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("raised", "data"),
    [
        # The Hub's own unavailable error carries any reason; its cause is kept as given.
        (_StoreUnavailable("engine_owner_busy", "offline"), {"reason": "engine_owner_busy", "download_failure_cause": "offline"}),
        (_StoreUnavailable("engine_owner_busy"), {"reason": "engine_owner_busy"}),
        # Any other error, the runtime's EngineUnavailableError too, names only a reason of ours.
        (EngineUnavailableError("secret text", reason="engine_owner_busy", download_failure_cause="offline"),
         {"download_failure_cause": "offline"}),
        (EngineUnavailableError("secret text", reason="model_hub_engine_archive_download_failed"),
         {"reason": "model_hub_engine_archive_download_failed"}),
        (OSError(errno.ENOSPC, "No space left on /secret"), {"download_failure_cause": "disk_full"}),
    ],
)
async def test_engine_down_names_only_its_reason_and_closed_list_cause(raised, data):
    from core.handlers.model_hub.config_store import ModelHubError
    from core.handlers.model_hub.service_usage_probe import ensure_runtime_dependency

    class _Adapter:
        async def ensure_installed(self, *, force=False, offline=False):
            raise raised

    with pytest.raises(ModelHubError) as caught:
        await ensure_runtime_dependency(_Adapter())

    assert (caught.value.code, caught.value.status, caught.value.data) == ("engine_down", 503, data)
    assert "secret" not in repr(caught.value.data)
    assert caught.value.__context__ is raised  # What tells a full disk later reads it there.


def test_managed_runtime_failure_exposes_closed_list_cause_without_leaking_paths(tmp_path: Path):
    manager = EngineRuntimeManager(runtime_dir=tmp_path / "runtime")

    with patch("core.managed_runtime.fetch_to_path", side_effect=OSError(errno.ENOSPC, "No space left on /var/secret")):
        result = manager.ensure()
        status = manager.status()

    assert result["ok"] is False
    assert result["reason"] == "model_hub_engine_archive_download_failed"
    assert result["download_failure_cause"] == "disk_full"
    assert status["download_failure_cause"] == "disk_full"
    assert result["download_failure_cause"] in DOWNLOAD_FAILURE_CAUSES

    with patch("core.managed_runtime.fetch_to_path", side_effect=ssl.SSLCertVerificationError(1, "bad cert")):
        tls_result = manager.ensure()
        tls_status = manager.status()

    assert tls_result["ok"] is False
    assert tls_result["reason"] == "model_hub_engine_archive_download_failed"
    assert tls_result["download_failure_cause"] == "other"
    assert tls_status["download_failure_cause"] == "other"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure_reason",
    [
        "model_hub_engine_archive_download_failed",
        "model_hub_engine_archive_extract_failed",
    ],
)
async def test_full_disk_recovers_by_itself_without_a_press_once_room_is_freed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_reason: str,
):
    """When disk space runs out during download or unpack, the service reports disk_full and
    keeps retrying automatically on its own timer; once room is freed, the engine installs and
    starts without any user press.
    """
    monkeypatch.setattr("core.handlers.model_hub.service_usage_probe._FETCH_WAITS_S", (0.02, 0.02))

    class _DiskFullThenRoomAdapter(FakeAdapter):
        def __init__(self):
            super().__init__()
            self.disk_full = True
            self.installed = False
            self.ensure_attempts = 0

        async def status(self):
            if self.installed:
                return await super().status()
            return EngineStatus(
                health=EngineHealth.NOT_INSTALLED,
                installed_version=None,
                verified=False,
                listen_host="127.0.0.1",
                listen_port=None,
                last_check_iso="2026-07-23T03:40:00+00:00",
                error_reason=failure_reason if self.ensure_attempts > 0 else None,
                download_failure_cause="disk_full" if self.ensure_attempts > 0 else None,
            )

        async def ensure_installed(self, *, force=False, offline=False):
            self.ensure_attempts += 1
            if self.disk_full:
                raise EngineUnavailableError(
                    "models.engine.install_failed",
                    reason=failure_reason,
                    os_errno=errno.ENOSPC,
                    download_failure_cause="disk_full",
                )
            self.installed = True
            return EngineEnsureResult(status=await super().status(), changed=True)

        async def start(self):
            assert self.installed
            return await super().status()

    store = MemoryStore()
    config = ModelHubConfig()
    config.enabled = True
    store.save(config)
    adapter = _DiskFullThenRoomAdapter()
    service = ModelHubService(
        store=store,
        adapter=adapter,
        events=BoundedEventLog(tmp_path / "events.json"),
        provenance=BoundedProvenanceStore(tmp_path / "provenance.json"),
        usage=BoundedUsageLedger(
            tmp_path / "usage.json",
            now=lambda: datetime(2026, 7, 23, 3, 0, tzinfo=timezone.utc),
        ),
        native_oauth_adapter=adapter,
        oauth_flows=OAuthFlowRegistry(
            tmp_path / "oauth_flows.json",
            now=lambda: datetime(2026, 7, 23, 3, 0, tzinfo=timezone.utc),
        ),
        revocations=CredentialRevocationJournal(tmp_path / "revocations.json"),
        now=lambda: datetime(2026, 7, 23, 3, 0, tzinfo=timezone.utc),
        migration_home=tmp_path / "native-home",
    )

    try:
        # 1. Start runtime recovery while disk is full: first attempt fails with ENOSPC,
        #    exposes closed-list download_failure_cause == "disk_full", and arms retry timer.
        await service.recover_runtime_intent()
        for _ in range(50):
            if adapter.ensure_attempts >= 1 and service._runtime_resume_timer is not None:
                break
            await asyncio.sleep(0.01)

        assert adapter.ensure_attempts >= 1
        assert service._runtime_resume_timer is not None
        failed_payload = await service.runtime_status()
        assert failed_payload["status"]["health"] == "down"
        assert failed_payload["status"]["download_failure_cause"] == "disk_full"

        # 2. Free disk space — do NOT press Retry or call any start/install method!
        adapter.disk_full = False
        for _ in range(100):
            if adapter.installed and service._engine_was_ready:
                break
            await asyncio.sleep(0.02)

        assert adapter.installed is True
        assert adapter.ensure_attempts >= 2
        recovered_payload = await service.runtime_status()
        assert recovered_payload["status"]["health"] == "ok"
        assert recovered_payload["status"]["download_failure_cause"] is None
    finally:
        await service.stop()


@pytest.mark.parametrize("lifecycle_enabled", [True, False])
def test_unpack_enospc_persists_download_failure_cause_across_status_polls(
    tmp_path: Path,
    lifecycle_enabled: bool,
):
    if lifecycle_enabled:
        manager = EngineRuntimeManager(runtime_dir=tmp_path / "runtime")
    else:
        bundled = EngineRuntimeManager(runtime_dir=tmp_path / "seed").bundled_manifest_bytes()
        manifest_path = tmp_path / "manifest.json"
        manifest_path.write_bytes(bundled)
        manager = EngineRuntimeManager(runtime_dir=tmp_path / "runtime", manifest_path=manifest_path)

    fake_archive = tmp_path / "cached.tar.gz"
    fake_archive.write_bytes(b"archive")

    with (
        patch.object(EngineRuntimeManager, "_resolve_manifest_archive", return_value=fake_archive),
        patch("core.managed_runtime.stage_archive", side_effect=OSError(errno.ENOSPC, "No space left during extract")),
    ):
        result = manager.ensure()
        first_status = manager.status()
        second_status = manager.status()

    assert result["ok"] is False
    assert result["download_failure_cause"] == "disk_full"
    assert first_status["download_failure_cause"] == "disk_full"
    assert second_status["download_failure_cause"] == "disk_full"


def test_zero_byte_disk_mkdir_and_mkdtemp_expose_disk_full_cause(tmp_path: Path):
    manager = EngineRuntimeManager(runtime_dir=tmp_path / "runtime")

    with patch.object(Path, "mkdir", side_effect=OSError(errno.ENOSPC, "No space left for mkdir")):
        mkdir_result = manager.ensure()
        mkdir_status = manager.status()

    assert mkdir_result["ok"] is False
    assert mkdir_result["download_failure_cause"] == "disk_full"
    assert mkdir_status["download_failure_cause"] == "disk_full"

    fake_archive = tmp_path / "cached.tar.gz"
    fake_archive.write_bytes(b"archive")
    with (
        patch.object(EngineRuntimeManager, "_resolve_manifest_archive", return_value=fake_archive),
        patch("core.managed_runtime.tempfile.mkdtemp", side_effect=OSError(errno.ENOSPC, "No space left for mkdtemp")),
    ):
        mkdtemp_result = manager.ensure()
        mkdtemp_status = manager.status()

    assert mkdtemp_result["ok"] is False
    assert mkdtemp_result["download_failure_cause"] == "disk_full"
    assert mkdtemp_status["download_failure_cause"] == "disk_full"


@pytest.mark.asyncio
async def test_ensure_runtime_dependency_classifies_raw_enospc_fallback(tmp_path: Path):
    from config.v2_config import ModelHubConfig
    from core.handlers.model_hub.config_store import ModelHubError
    from core.handlers.model_hub.events import BoundedEventLog
    from core.handlers.model_hub.oauth import OAuthFlowRegistry
    from core.handlers.model_hub.provenance import BoundedProvenanceStore
    from core.handlers.model_hub.revocations import CredentialRevocationJournal
    from core.handlers.model_hub.service import ModelHubService
    from core.handlers.model_hub.usage import BoundedUsageLedger

    class _RawEnospcAdapter(FakeAdapter):
        async def ensure_installed(self, *, force=False, offline=False):
            raise OSError(errno.ENOSPC, "No space left on device")

    store = MemoryStore()
    config = ModelHubConfig()
    config.enabled = True
    store.save(config)
    adapter = _RawEnospcAdapter()
    service = ModelHubService(
        store=store,
        adapter=adapter,
        events=BoundedEventLog(tmp_path / "events.json"),
        provenance=BoundedProvenanceStore(tmp_path / "provenance.json"),
        usage=BoundedUsageLedger(
            tmp_path / "usage.json",
            now=lambda: datetime(2026, 7, 23, 3, 0, tzinfo=timezone.utc),
        ),
        native_oauth_adapter=adapter,
        oauth_flows=OAuthFlowRegistry(
            tmp_path / "oauth_flows.json",
            now=lambda: datetime(2026, 7, 23, 3, 0, tzinfo=timezone.utc),
        ),
        revocations=CredentialRevocationJournal(tmp_path / "revocations.json"),
        now=lambda: datetime(2026, 7, 23, 3, 0, tzinfo=timezone.utc),
        migration_home=tmp_path / "native-home",
    )

    with pytest.raises(ModelHubError) as exc_info:
        await service._ensure_runtime_dependency()

    assert exc_info.value.code == "engine_down"
    assert exc_info.value.data == {"download_failure_cause": "disk_full"}
