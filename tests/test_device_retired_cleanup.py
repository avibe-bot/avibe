"""Post-fence cleanup must survive process loss without touching the next generation."""
import asyncio
import json
from types import SimpleNamespace

from config import paths
from core.scheduled_tasks import ScheduledTaskService
from storage import device_pool_erase as pool
from storage.device_channel_registry import settings_writer
from storage.device_detach import Detachment
from tests.test_instance_device_registry import install  # noqa: F401


def test_new_scheduler_retries_witnessed_cleanup_without_staging(install, monkeypatch, tmp_path):
    from storage.importer import repair_sqlite_state

    repair_sqlite_state(primary_platform=install.platform, include_counts=False)
    parent = paths.get_state_dir().resolve()
    assert parent.is_relative_to(tmp_path.resolve())
    live = parent / 'mobile'
    live.mkdir(exist_ok=True)
    (live / 'previous').write_bytes(b'old generation')
    item = Detachment.capture(parent)
    item.detach(parent)
    key = pool.RETIRED + item.token
    with settings_writer() as reg:
        pool._set(reg, key, item.to_record())
    live.mkdir()
    (live / 'new').write_bytes(b'new generation')
    outsider = parent / ('.device-retired-' + '0' * 32)
    outsider.mkdir()
    (outsider / 'keep').touch()

    def service_tick():
        service = ScheduledTaskService.__new__(ScheduledTaskService)
        service.controller = SimpleNamespace()
        service._run_runtime_sync = asyncio.to_thread
        asyncio.run(service._retry_retired_device_cleanup())

    with monkeypatch.context() as denied:
        def unavailable(*_):
            raise PermissionError('fixture: denied retired removal')
        denied.setattr(Detachment, 'purge', unavailable)
        service_tick()
    with settings_writer() as reg:
        assert pool._get(reg, key) == json.loads(json.dumps(item.to_record()))
    service_tick()
    service_tick()
    with settings_writer() as reg:
        assert pool._get(reg, key) is None
    assert not (parent / ('.device-retired-' + item.token)).exists()
    assert (live / 'new').read_bytes() == b'new generation'
    assert (outsider / 'keep').is_file()
