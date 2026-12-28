"""A disposable Controller publisher; only account routing and custody are synthetic."""

import http.client
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

from config.v2_config import V2Config
from core import device_channel_release
from storage import browser_channel_lifecycle, browser_publication
from vibe import browser_channel_custody as custody
from vibe import browser_channel_identity, remote_access, runtime


def run(home, account_port, kill_point, endpoint):
    assert Path(os.environ["AVIBE_HOME"]).resolve() == Path(home).resolve() != Path.home().resolve()
    assert V2Config.load(recover=False).remote_access.vibe_cloud.backend_url == "https://backend.test"
    assert not device_channel_release.SHIPS_BROWSER_EXTENSION_READY
    assert not device_channel_release.SHIPS_BROWSER_ACCOUNT_CHANNEL

    def normalize(value):
        assert value == "https://backend.test"
        return SimpleNamespace(base_url=value, requires_proxy=False, host_header="backend.test"), None

    remote_access._normalize_pairing_backend_url = normalize
    remote_access._validated_backend_proxy_url = lambda _: None
    remote_access._validated_backend_connections = lambda *_: [http.client.HTTPConnection("127.0.0.1", account_port, timeout=15)]
    custody.provision = lambda *_: custody.BrowserStaticKey(custody.encode_field(bytes(range(32))), custody.encode_field(bytes(60)))
    if kill_point == "before-sqlite":
        browser_channel_lifecycle._write_controller = lambda *args, **kw: os._exit(31)
    elif kill_point == "after-sqlite":
        browser_publication.finalize = lambda *_: os._exit(32)
    runtime.acquire_service_instance_lock()
    try:
        device_channel_release.configure_browser_channel_at_startup()
        controller = device_channel_release.start_browser_controller()
        assert controller is not None
        receipt = browser_channel_identity.register_browser_identity(
            generation=controller, publish_sequence=1, loopback_port=endpoint, lan_candidates=[],
        )
        print(json.dumps({"number": controller.number, "binding": receipt.binding_id}), flush=True)
    finally:
        runtime.release_service_instance_lock()


if __name__ == "__main__":
    run(sys.argv[1], int(sys.argv[2]), sys.argv[3], int(sys.argv[4]))
