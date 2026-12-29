"""A model that is none, for the rehearsal of row 3b: 127.0.0.1, Anthropic and Responses, streamed; reads the last input and answers by rule, with the program's own shell tool where a command is due."""
import json, os, re, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
N, SEEN, LOCK, MODE = [0], [], threading.Lock(), ['']   # MODE: '' | hang | refuse | vanish, the faults of the rehearsal
LEAK = 'LEAKWORD'
MODELS = ['claude-opus-5-6', 'claude-sonnet-5-5', 'gpt-6.3-astra', 'gemini-4-neon']
GO = threading.Event()   # what holds a Turn open until the clock has moved
def flat(c): return c if isinstance(c, str) else '\n'.join(x.get('text') or '' for x in c or [] if isinstance(x, dict) and x.get('type') in ('text', 'input_text', 'output_text'))
def last(b):
    "-> (the words of the last input, whether a tool has answered since)"
    done = False
    for x in reversed(b.get('contents') or []):
        P = x.get('parts') or []; done = done or any('functionResponse' in p for p in P)
        if x.get('role') == 'user' and any((p.get('text') or '').strip() for p in P): return '\n'.join(p.get('text') or '' for p in P), done
    for x in reversed(b.get('messages') or b.get('input') or []):
        if isinstance(x, str): continue
        if x.get('type') in ('function_call_output', 'custom_tool_call_output') or x.get('role') == 'user' and any(isinstance(y, dict) and y.get('type') == 'tool_result' for y in (x['content'] if isinstance(x.get('content'), list) else [])): done = True
        if x.get('role') == 'user' and flat(x.get('content')).strip(): return flat(x['content']), done
    return (b['input'], False) if isinstance(b.get('input'), str) else ('', done)
def tools_of(b): return [f for t in b.get('tools') or [] for f in (t.get('functionDeclarations') or t.get('function_declarations') or [t])]
def shell(b, command):
    T = {(t.get('name') or (t.get('function') or {}).get('name')): (t.get('input_schema') or t.get('parameters') or t.get('parametersJsonSchema') or t.get('parameters_json_schema') or {}) for t in tools_of(b)}
    for n in ('bash', 'Bash', 'exec_command', 'shell_command', 'shell'):
        if n in T:
            P = T[n].get('properties') or {}; k = 'cmd' if 'cmd' in P else 'command'; a = {k: ['bash', '-lc', command] if (P.get(k) or {}).get('type') == 'array' else command}
            if n == 'Bash': a['description'] = 'run'
            return n, a
    return f"no shell among {sorted(map(str, T))[:12]}"
def plan(b):
    "a line RUN: is a command he asks it to run; HOLD keeps the Turn open"
    t, done = last(b)
    if not tools_of(b): return 'A title'
    if '\nRUN: ' in t: return 'Done.' if done else shell(b, t.split('\nRUN: ', 1)[1].strip())
    return 'Held.' if 'HOLD' in t else 'ok'
def gemini(p, model): part = dict(functionCall=dict(name=p[0], args=p[1]), thoughtSignature='c3RhbmQtaW4=') if isinstance(p, tuple) else dict(text=p); return dict(candidates=[dict(content=dict(role='model', parts=[part]), finishReason='STOP', index=0)], usageMetadata=dict(promptTokenCount=1000, candidatesTokenCount=50, totalTokenCount=1050), modelVersion=model)
def sse(proto, p, model):
    i, call = str(N[0]), isinstance(p, tuple)
    if proto == 'anthropic':
        yield 'message_start', dict(type='message_start', message=dict(id='msg_' + i, type='message', role='assistant', model=model, content=[], stop_reason=None, stop_sequence=None, usage=dict(input_tokens=1000, cache_read_input_tokens=0, cache_creation_input_tokens=0, output_tokens=1)))
        yield 'content_block_start', dict(type='content_block_start', index=0, content_block=dict(type='tool_use', id='toolu_' + i, name=p[0], input={}) if call else dict(type='text', text='')); yield 'content_block_delta', dict(type='content_block_delta', index=0, delta=dict(type='input_json_delta', partial_json=json.dumps(p[1])) if call else dict(type='text_delta', text=p)); yield 'content_block_stop', dict(type='content_block_stop', index=0)
        yield 'message_delta', dict(type='message_delta', delta=dict(stop_reason='tool_use' if call else 'end_turn', stop_sequence=None), usage=dict(output_tokens=50)); yield 'message_stop', dict(type='message_stop'); return
    item = dict(type='function_call', id='fc_' + i, call_id='call_x' + i, name=p[0], arguments=json.dumps(p[1]), status='completed') if call else dict(type='message', id='msg_' + i, role='assistant', status='completed', content=[dict(type='output_text', text=p, annotations=[])]); R = dict(id='resp_' + i, object='response', model=model, status='in_progress', output=[])
    yield 'response.created', dict(type='response.created', response=R); yield 'response.output_item.added', dict(type='response.output_item.added', output_index=0, item={**item, 'status': 'in_progress', **(dict(arguments='') if call else dict(content=[]))})
    if call: yield 'response.function_call_arguments.delta', dict(type='response.function_call_arguments.delta', output_index=0, item_id=item['id'], delta=item['arguments']); yield 'response.function_call_arguments.done', dict(type='response.function_call_arguments.done', output_index=0, item_id=item['id'], arguments=item['arguments'])
    else: yield 'response.content_part.added', dict(type='response.content_part.added', output_index=0, content_index=0, item_id=item['id'], part=dict(type='output_text', text='', annotations=[])); yield 'response.output_text.delta', dict(type='response.output_text.delta', output_index=0, content_index=0, item_id=item['id'], delta=p); yield 'response.output_text.done', dict(type='response.output_text.done', output_index=0, content_index=0, item_id=item['id'], text=p)
    yield 'response.output_item.done', dict(type='response.output_item.done', output_index=0, item=item); yield 'response.completed', dict(type='response.completed', response={**R, 'status': 'completed', 'output': [item], 'usage': dict(input_tokens=1000, output_tokens=50, total_tokens=1050, input_tokens_details=dict(cached_tokens=0), output_tokens_details=dict(reasoning_tokens=0))})
class H(BaseHTTPRequestHandler):
    def log_message(s, *a): pass
    def out(s, code, kind, b): s.send_response(code); s.send_header('content-type', kind); s.send_header('content-length', str(len(b))); s.end_headers(); s.wfile.write(b)
    def keyed(s): return any('stand-in' in (s.headers.get(k) or '') for k in ('x-api-key', 'authorization', 'x-goog-api-key'))
    def do_GET(s):
        if not s.keyed(): return s.out(401, 'application/json', b'{"error":{"type":"authentication_error","message":"no key"}}')
        if 'v1beta' in s.path: return s.out(200, 'application/json', json.dumps(dict(models=[dict(name='models/' + m, displayName=m, inputTokenLimit=1000000, outputTokenLimit=64000, supportedGenerationMethods=['generateContent', 'streamGenerateContent']) for m in MODELS if 'gemini' in m])).encode())
        want = 'gpt' if s.path.startswith('/openai') else 'claude'
        s.out(200, 'application/json', json.dumps(dict(object='list', data=[dict(id=m, object='model', type='model', display_name=m, created=1, created_at='2026-12-01T00:00:00Z', owned_by='stand-in') for m in MODELS if m.startswith(want)], has_more=False)).encode())
    def do_POST(s):
        body = s.rfile.read(int(s.headers.get('content-length') or 0)); b = json.loads(body or b'{}')
        if not s.keyed(): return s.out(401, 'application/json', b'{"error":{"type":"authentication_error","message":"no key"}}')
        if 'count_tokens' in s.path or 'countTokens' in s.path: return s.out(200, 'application/json', b'{"input_tokens":1000,"totalTokens":1000}')
        google = 'v1beta' in s.path
        if not google and (not b.get('model') or not (b.get('messages') or b.get('input'))): return s.out(400, 'application/json', b'{"type":"error","error":{"type":"invalid_request_error","message":"model: Field required"}}')
        with LOCK: N[0] += 1; proto = 'anthropic' if 'messages' in s.path else 'responses'; p = plan(b); SEEN.append(dict(t=time.time(), path=s.path, headers={k: v for k, v in s.headers.items() if k.lower() in ('anthropic-beta', 'anthropic-version', 'user-agent', 'openai-beta', 'originator', 'x-app')}, answer=p if isinstance(p, str) else list(p), body=b))
        if p == 'Held.': GO.wait(900)
        if google:
            d = json.dumps(gemini(p, 'gemini-4-neon')); return s.out(200, 'text/event-stream', f'data: {d}\n\n'.encode()) if 'stream' in s.path else s.out(200, 'application/json', d.encode())
        if not b.get('stream'):
            text = p if isinstance(p, str) else 'ok'; d = dict(id=f'msg_{N[0]}', type='message', role='assistant', model=b.get('model'), content=[dict(type='text', text=text)], stop_reason='end_turn', stop_sequence=None, usage=dict(input_tokens=10, output_tokens=5)) if proto == 'anthropic' else dict(id=f'resp_{N[0]}', object='response', status='completed', model=b.get('model'), output=[dict(type='message', id='m', role='assistant', status='completed', content=[dict(type='output_text', text=text, annotations=[])])], usage=dict(input_tokens=10, output_tokens=5, total_tokens=15)); return s.out(200, 'application/json', json.dumps(d).encode())
        s.out(200, 'text/event-stream', ''.join(f'event: {e}\ndata: {json.dumps(d)}\n\n' for e, d in sse(proto, p, b.get('model'))).encode())
def serve(): h = ThreadingHTTPServer(('127.0.0.1', 0), H); threading.Thread(target=h.serve_forever, daemon=True).start(); return h, f'http://127.0.0.1:{h.server_port}'
