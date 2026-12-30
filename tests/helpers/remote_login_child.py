"""`vibe` as a scenario runs it, in processes of its own.

The parser, the claim, its journal, the publication and the waiting half are the real ones. Peers are
avibe.bot (the contract peer, told by files who has confirmed), the tunnel, and the start of the service.
"""
import ipaddress
import json
import os
from pathlib import Path
import sys
import time


def main(launcher: str) -> None:
    os.environ["AVIBE_REMOTE_LOGIN"] = "1"  # Awake in this process and in the waiting half it starts.
    from tests.test_pairing_recovery import _response
    from tests.test_personal_claims import Peer
    from vibe import cli, personal_claims, remote_access, runtime

    stage = Path(launcher).parent

    class Issuer(Peer):
        def request(self, method, path, body, headers):
            confirmed, asked = stage / "confirmed.json", json.loads(body)
            self.outcomes = []
            if path != "/api/v1/claims" and not asked.get("decline"):
                if confirmed.exists():
                    self.account = json.loads(confirmed.read_text())
                else:
                    self.outcomes = [(202, {"status": "pending"}, "1")]
            super().request(method, path, body, headers)
            with (stage / "asked.jsonl").open("a") as log:
                log.write(json.dumps({"path": path, "decline": "decline" in asked, "accepted": asked.get("accepted_subject")}) + "\n")

    peer = Issuer()

    def wait(flow, _delay, **_how):
        time.sleep(0.05)
        flow._check_time()

    def start(**_how):
        (stage / "started").touch()
        return 0

    personal_claims._Flow._wait = wait
    remote_access._validated_backend_connection = peer.connection
    remote_access._validated_backend_proxy_url = lambda _url: None
    remote_access._resolve_pairing_backend_addresses = lambda _host, _port: (ipaddress.ip_address("93.184.216.34"),)
    remote_access._json_request = lambda _url, _payload, **_how: _response()
    remote_access._report_runtime_status_async = lambda *_a, **_k: None
    remote_access.start = lambda _config=None: {"ok": True, "running": True}
    remote_access._is_cloudflared_pid = lambda _pid: True
    runtime.verified_service_running = runtime.ui_pid_file_points_to_running_ui = lambda: (stage / "started").exists()
    cli._start_from_cli = start
    cli._generation_downgrade_blocks = lambda _command: False
    sys.argv[0] = launcher
    cli.main()
