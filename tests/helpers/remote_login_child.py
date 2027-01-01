"""`vibe` as a scenario runs it, in processes of its own.

The parser, the claim, its journal, the publication and the waiting half are the real ones. Peers are
avibe.bot (the contract peer, told by files who has confirmed, what he chose and which answer gets lost),
the tunnel, and the start of the service.
"""
import ipaddress
import json
from pathlib import Path
import sys
import time


def main(launcher: str) -> None:
    from tests.test_pairing_recovery import _response
    from tests.test_personal_claims import Peer
    from vibe import cli, local_caller, personal_claims, remote_access, runtime

    # Whoever runs the scenario plays the person, and may be an Agent. The marks of one (its environment) still count.
    local_caller.an_agent_runs_this = lambda: False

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
            if (stage / "organization").exists() and self.result[1].get("status") in ("granted", "redeemed"):
                # He chose an organisation: named in every answer, and fulfilled by an ordinary pairing key.
                self.result[1]["organization"] = {"name": (stage / "organization").read_text()}
                if "pairing" in self.result[1]:
                    self.result[1]["pairing"]["plain"] = True
            if (stage / "replaces").exists() and self.result[1].get("status") in ("granted", "redeemed"):
                self.result[1]["replaces"] = {"computer": (stage / "replaces").read_text()}
                if "pairing" in self.result[1]:
                    self.result[1]["pairing"]["plain"] = True
            with (stage / "asked.jsonl").open("a") as log:
                log.write(json.dumps({"path": path, "installation": asked.get("installation_id"), "decline": "decline" in asked, "accepted": asked.get("accepted_subject")}) + "\n")

    peer = Issuer()

    def wait(flow, _delay, **_how):
        time.sleep(0.05)
        flow._check_time()

    def redeem(_url, payload, **_how):
        with (stage / "paired.jsonl").open("a") as log:
            log.write(json.dumps(sorted(payload)) + "\n")
        if (stage / "lose-answer").exists():
            (stage / "lose-answer").unlink()
            raise TimeoutError("taken by avibe.bot, never answered")
        return _response()

    def start(**_how):
        (stage / "started").touch()
        return 0

    personal_claims._Flow._wait = wait
    remote_access._validated_backend_connection = peer.connection
    remote_access._validated_backend_proxy_url = lambda _url: None
    remote_access._resolve_pairing_backend_addresses = lambda _host, _port: (ipaddress.ip_address("93.184.216.34"),)
    remote_access._json_request = redeem
    remote_access._report_runtime_status_async = lambda *_a, **_k: None
    remote_access.start = lambda _config=None: {"ok": True, "running": True}
    remote_access.stop = lambda *_a: {"ok": True}
    remote_access._stop_direct_lifecycle_before_pairing_discard = lambda _config: None
    remote_access._is_cloudflared_pid = lambda _pid: True
    remote_access.connector_connects = lambda **_how: True
    remote_access.address_opens = lambda **_how: True
    remote_access.avibe_state = lambda **_how: "running" if (stage / "started").exists() else "not_running"
    runtime.verified_service_running = runtime.ui_pid_file_points_to_running_ui = lambda: (stage / "started").exists()
    cli._start_from_cli = start
    cli._generation_downgrade_blocks = lambda _command: False
    sys.argv[0] = launcher
    cli.main()
