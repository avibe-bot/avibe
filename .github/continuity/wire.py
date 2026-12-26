"""Local Anthropic stand-in and independent per-request journal, continuous over the swap."""
import json
import re
import secrets
import threading
import time
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from model_route import MODEL, SOURCE

ROOT = Path(__file__).resolve().parent
BOT = {'J1': 'juniper', 'K1': 'kestrel', 'K2': 'kestrel', 'E1': 'elm'}
TICKET = re.compile(r'\bticket (J1|K1|K2|E1): inventory please')
TOKEN = re.compile(r'ROW-(?:J1|K1)-[0-9a-f]{20}')
WIRE = []
LOCK = threading.Lock()


def flat(x):
    if isinstance(x, str):
        return x
    return '\n'.join(map(flat, x.values() if isinstance(x, dict) else x if isinstance(x, list) else []))


def decide(request, received):
    history, fresh, payloads, new_payloads = [], [], [], []
    results, handoffs, commands = [], {}, {}
    for m in request['messages']:
        if m['role'] == 'assistant':
            fresh, new_payloads = [], []
        content = m['content']
        for b in ([dict(type='text', text=content)] if isinstance(content, str) else content):
            if m['role'] == 'assistant':
                if b['type'] == 'tool_use':
                    commands[b['id']] = b.get('input', {}).get('command', '')
                continue
            text = flat(b)
            call = None
            if b['type'] == 'tool_result':
                call = b['tool_use_id']
                if not b.get('is_error'):
                    results.append(call)
                    if h := re.search(r'vibe watch show ([a-zA-Z0-9_-]+)', text):
                        handoffs[call] = h[1]
            elif b['type'] == 'text':
                history.extend(TICKET.findall(text))
                fresh.extend(TICKET.findall(text))
            for token in TOKEN.findall(text):
                payloads.append((token, call))
                new_payloads.append((token, call))
    call_id = 'toolu_' + secrets.token_hex(10)
    event = dict(at=received, copies=Counter(history), new=fresh, results=results, handoffs=handoffs,
                 payloads=payloads, fresh_payloads=new_payloads, commands=commands, call=call_id, action=None,
                 k2_any='ticket K2:' in json.dumps(request))
    WIRE.append(event)
    command = None
    if any(t.get('name') == 'bash' for t in request.get('tools', [])):
        for k in fresh:
            if k in ('E1', 'J1', 'K1'):
                event['action'] = 'launch-' + k
                command = 'sleep 300' if k == 'E1' else f'/usr/bin/python3 -IB {ROOT}/job.py {k}'
                break
        if not command:
            for k, tail in ([('K2', '')] if 'K2' in fresh else []) + [(s[4:6], ' ' + s[-10:]) for s, _ in new_payloads]:
                event['action'] = k
                command = f"vibe send {BOT[k]} <<'MSG_END'\nreceipt {k}{tail}\nMSG_END"
                break
    print('request', round(received, 3), 'new', fresh, 'action', event['action'], 'handoffs', list(handoffs.values()),
          'new outputs', [(s[4:6], 'call' if c else 'watch') for s, c in new_payloads], flush=True)
    # Journal duplicate attempts but never execute a second workload or send a second receipt intentionally.
    if command and any(w['action'] == event['action'] for w in WIRE[:-1]):
        command = None
    return call_id, command


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        received = time.monotonic()
        request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        with LOCK:
            call, command = decide(request, received)
        block = dict(type='tool_use', id=call, name='bash', input={}) if command else dict(type='text', text='')
        delta = dict(type='input_json_delta', partial_json=json.dumps(dict(command=command))) if command else dict(type='text_delta', text='.')
        events = [
            dict(type='message_start', message=dict(id='msg_' + secrets.token_hex(8), type='message', role='assistant',
                 model=MODEL, content=[], stop_reason=None, stop_sequence=None, usage=dict(input_tokens=900, output_tokens=1))),
            dict(type='content_block_start', index=0, content_block=block),
            dict(type='content_block_delta', index=0, delta=delta),
            dict(type='content_block_stop', index=0),
            dict(type='message_delta', delta=dict(stop_reason='tool_use' if command else 'end_turn', stop_sequence=None), usage=dict(output_tokens=20)),
            dict(type='message_stop'),
        ]
        body = ''.join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('x-avibe-served-hop', json.dumps(dict(provider='custom', api='anthropic', model=MODEL, source=SOURCE)))
        self.end_headers()
        self.wfile.write(body)


def start():
    server = ThreadingHTTPServer(('127.0.0.1', 18601), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server
