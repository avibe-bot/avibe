"""Loopback connector process. The test runs this as the Python script named tunnel."""
import hashlib
import http.client
import http.server
import json
import os
from pathlib import Path
import sys
from uuid import uuid4

host, port = sys.argv[sys.argv.index('--metrics') + 1].rsplit(':', 1)
connector = str(uuid4())
count = 0
identity = hashlib.sha256(os.environ['TUNNEL_TOKEN'].encode()).hexdigest()


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        global count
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


http.server.HTTPServer((host, int(port)), Handler).serve_forever()
