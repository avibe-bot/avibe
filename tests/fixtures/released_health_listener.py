"""Serve two credential-free in-memory probes with the *same* archived UI process."""
import json
import os
from pathlib import Path
import sys


def main(tree, generation):
    home = Path.cwd()
    assert home == Path.home() and Path(os.environ['AVIBE_HOME']) == home / 'instance'
    sys.path.insert(0, str(tree))

    def isolate(event, args):
        if event in {'socket.bind', 'socket.connect', 'socket.getaddrinfo', 'subprocess.Popen', 'os.system'}:
            raise PermissionError('external effects disabled in listener probe')

    sys.addaudithook(isolate)
    if generation == 'switched':
        from core import device_channel_release
        device_channel_release.SHIPS_V1 = True  # build-time registration happens on import
    from tests.test_instance_address import ControlPlane, NEW, OLD, RELEASE
    from tests.test_remote_access_vibe_cloud import _config
    from vibe import instance_address, remote_access, runtime, ui_server

    assert Path(ui_server.__file__).resolve().is_relative_to(tree)
    assert runtime.get_service_lock_path().resolve().is_relative_to(home.resolve())
    config = _config()
    cloud = config.remote_access.vibe_cloud
    cloud.public_url = f'https://{NEW}'
    cloud.redirect_uri = f'https://{NEW}/auth/callback'
    cloud.instance_kind = 'personal'
    cloud.instance_secret = 'synthetic-test-only'
    cloud.backend_url = 'https://issuer.invalid'
    config.save()
    plane = ControlPlane(cloud.instance_id, NEW)
    plane.cleanup[OLD] = RELEASE
    remote_access._device_json_request = plane
    assert instance_address.refresh_state(force=True) and instance_address.cleanup_ready(OLD)

    client = ui_server.app.test_client()

    def probe():
        return [os.getpid(), *(client.put('/api/mobile/device/v1/manifest', base_url=f'https://{host}').status_code
                               for host in (NEW, OLD))]

    if generation == 'switched':
        assert runtime.read_service_instance_lock_record()['pid'] == os.getppid()
        (home / 'replacement.json').write_text(json.dumps(probe()))
        return
    assert generation == 'released'
    before = probe()
    assert before[1:] == [401, 401]
    (home / 'serving').touch()
    assert input() == 'probe'
    record = runtime.read_service_instance_lock_record()
    assert record['phase'] == 'starting' and record['pid'] == os.getppid()
    (home / 'observed.json').write_text(json.dumps([before, probe()]))


if __name__ == '__main__':
    main(Path(sys.argv[1]), sys.argv[2])
