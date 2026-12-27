"""Local Personal authorization answers and a gated OpenAI Chat upstream."""
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import secrets
import threading
import time

ROLES = {'owner': 'owner', 'manager': 'member'}
MODEL = 'mock-model'


class Fixture(ThreadingHTTPServer):
    def __init__(self):
        super().__init__(('127.0.0.1', 0), Handler)
        self.origin = f'http://127.0.0.1:{self.server_port}'
        self.instance = secrets.token_hex(12)
        self.revision = 41
        self.removed_at = set()
        self.grants = Counter()
        self.denials = Counter()
        self.gates = {}
        self.calls = Counter()
        threading.Thread(target=self.serve_forever, daemon=True).start()

    def claims(self, who):
        return dict(vibe_instance_id=self.instance, vibe_instance_role=ROLES[who],
                    vibe_instance_access_source='owner' if who == 'owner' else 'email',
                    vibe_instance_authorization_revision=self.revision)

    def register(self, *, hold):
        tag = secrets.token_hex(10)
        gate = self.gates[tag] = threading.Event()
        if not hold:
            gate.set()
        return tag


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send(self, payload, status=200, mime='application/json'):
        raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        try:
            self.send_response(status)
            self.send_header('Content-Type', mime)
            self.send_header('Content-Length', str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
        except OSError:
            pass  # An old engine's connection closes during restart.

    def do_GET(self):
        path = self.path.split('?')[0]
        if path.endswith('/authorization-revision'):
            return self.send(dict(authorization_revision=self.server.revision))
        if path.endswith('/models'):
            return self.send(dict(object='list', data=[dict(id=MODEL, object='model', owned_by='fixture')]))
        self.send({}, 404)

    def do_POST(self):
        src = self.server
        raw = self.rfile.read(int(self.headers.get('Content-Length', 0)))
        if self.path.endswith('/authorization-context'):
            body = json.loads(raw)
            who = body['sub']
            if who == 'manager' and src.revision in src.removed_at:
                src.denials[src.revision] += 1
                return self.send(dict(error='access_denied'), 403)
            claims = src.claims(who)
            src.grants[who, claims['vibe_instance_authorization_revision']] += 1
            return self.send(dict(**body, instance_kind='personal', **claims))
        if not self.path.endswith('/chat/completions'):
            return self.send({}, 404)
        body = json.loads(raw)
        # Only answer a marker actually seen in the latest matching user message, never a scheduled expectation.
        users = [json.dumps(m.get('content')) for m in body.get('messages', []) if m.get('role') == 'user']
        tag = next((t for content in reversed(users) for t in list(src.gates) if 'input-' + t in content), None)
        answer = 'probe'
        if tag:
            src.calls[tag] += 1
            if not src.gates[tag].wait(240):
                return self.send({}, 504)
            answer = 'reply-' + tag
        common = dict(id='chatcmpl-' + secrets.token_hex(8), created=int(time.time()), model=MODEL)
        usage = dict(prompt_tokens=10, completion_tokens=5, total_tokens=15)
        if not body.get('stream'):
            choice = dict(index=0, message=dict(role='assistant', content=answer), finish_reason='stop')
            return self.send(dict(**common, object='chat.completion', choices=[choice], usage=usage))
        common['object'] = 'chat.completion.chunk'
        frames = [dict(**common, choices=[dict(index=0, delta=delta, finish_reason=finish)]) for delta, finish in
                  [({'role': 'assistant'}, None), ({'content': answer}, None), ({}, 'stop')]]
        frames.append(dict(**common, choices=[], usage=usage))
        data = ''.join('data: ' + json.dumps(frame) + '\n\n' for frame in frames) + 'data: [DONE]\n\n'
        self.send(data.encode(), mime='text/event-stream')
