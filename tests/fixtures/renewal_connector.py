"""Loopback connector process. The test runs this as the Python script named tunnel."""
import hashlib
import http.client
import http.server
import json
import os
from pathlib import Path
import sys
from uuid import uuid4

if '--version' in sys.argv:
    print('cloudflared version 2026.10.3')
    sys.exit(0)

host, port = sys.argv[sys.argv.index('--metrics') + 1].rsplit(':', 1)
connector = str(uuid4())
count = 0
metrics_reads = 0
identity = hashlib.sha256(os.environ['TUNNEL_TOKEN'].encode()).hexdigest()


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        global count, metrics_reads
        state = Path(f'{port}.lines')
        if state.is_file() and state.read_text() == 'silent':
            return
        lines = int(state.read_text()) if state.is_file() else int(os.environ.get('TEST_CONNECTOR_LINES', 4))
        status = 200
        if self.path == '/ready':
            status = 200 if lines else 503
            body = json.dumps({'status': status, 'readyConnections': lines, 'connectorId': connector})
        elif self.path == '/metrics':
            body = f'cloudflared_tunnel_ha_connections {lines}\ncloudflared_tunnel_total_requests {count}\n'
            rtt = Path(f'{port}.rtt')
            if not rtt.is_file():
                rtt = Path('default.rtt')
            if rtt.is_file():
                metrics_reads += 1
                for index in range(lines):
                    body += (
                        f'cloudflared_tunnel_server_locations{{connection_id="{index}",edge_location="sin01"}} 1\n'
                        f'quic_client_smoothed_rtt{{conn_index="{index}"}} {rtt.read_text()}\n'
                        f'quic_client_receive_bytes{{conn_index="{index}"}} {metrics_reads * 100}\n'
                    )
        elif self.path.startswith('/origin/'):
            peer = http.client.HTTPConnection('127.0.0.1', int(self.path.rsplit('/', 1)[1]), timeout=5)
            peer.request('GET', '/api/session')
            response = peer.getresponse()
            body = json.dumps([response.status, response.read().decode()])
            peer.close()
        elif self.path == '/visit':
            count += 1
            body = 'ok'
        else:
            body = identity
        data = body.encode()
        self.send_response(status)
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *_):
        pass


if Path('default.rtt').is_file():
    with Path('connector-starts').open('a') as starts:
        print(os.getpid(), file=starts)
with http.server.HTTPServer((host, int(port)), Handler) as server:
    if '--two-origins' in sys.argv:
        # One request from each service. Bound the lifetime even if the second never starts.
        ready = Path(sys.argv[sys.argv.index('--two-origins') + 1])
        staged = ready.with_suffix('.next')
        staged.write_text(str(server.server_port))
        staged.replace(ready)
        server.timeout = 20
        for _ in range(2):
            server.handle_request()
    else:
        server.serve_forever()
