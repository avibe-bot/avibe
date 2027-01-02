"""One generation of the loopback listener for test_connector_caller_across_service_restart."""
from contextlib import closing
import http.client
import http.server
import json
import os
from pathlib import Path
import sys
import time

import psutil

from config import paths
from config.v2_config import V2Config
from vibe import local_caller, remote_access, runtime


def _start_connector(ready: Path) -> None:
    config = V2Config.default()
    config.remote_access.vibe_cloud.tunnel_token = 'fixture'
    script = Path(__file__).with_name('renewal_connector.py')
    command = [sys.executable, '-I', str(script), '--metrics', '127.0.0.1:0', '--two-origins', str(ready)]

    def publish(pid, policy):
        deadline = time.monotonic() + 10
        while not ready.exists():
            if time.monotonic() >= deadline:
                raise TimeoutError('Connector did not publish its port')
            time.sleep(0.02)
        url = f'http://127.0.0.1:{ready.read_text()}'
        return remote_access._write_state(pid, config, sys.executable, url, requested_protocol='auto')

    remote_access._spawn_connector(config, 'auto', command, publish=publish)


def observe(first: bool) -> None:
    # One process stands for both roles in each generation. Neither is the pytest process.
    paths.get_runtime_dir().mkdir(parents=True, exist_ok=True)
    for record in (paths.get_runtime_pid_path(), paths.get_runtime_ui_pid_path()):
        runtime._write_runtime_pid(record, os.getpid())
    ready = paths.get_runtime_dir() / 'connector.port'
    if first:
        _start_connector(ready)
    pid = remote_access._read_pid()
    assert pid and remote_access._state_connector('active')['pid'] == pid
    process = psutil.Process(pid)
    assert (process.ppid() == os.getpid()) == first

    class Origin(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            ends = self.client_address, self.connection.getsockname()
            assert local_caller._at_the_other_end(*ends) == pid
            self.server.caller = local_caller.local_caller(*ends)
            assert self.server.caller.name == process.name()
            self.send_response(204)
            self.end_headers()

    with http.server.HTTPServer(('127.0.0.1', 0), Origin) as origin:
        origin.timeout = 10
        with closing(http.client.HTTPConnection('127.0.0.1', int(ready.read_text()), timeout=10)) as connector:
            connector.request('GET', f'/origin/{origin.server_port}')
            origin.handle_request()
            response = connector.getresponse()
            assert json.loads(response.read()) == [204, '']
        print(json.dumps([os.getpid(), [pid, process.create_time()], origin.caller]))


if __name__ == '__main__':
    home, generation = sys.argv[1:]
    if paths.get_vibe_remote_dir() != Path(home):
        raise RuntimeError('Expected the temporary connector home')
    observe(generation == 'first')
