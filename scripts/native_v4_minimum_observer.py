"""Scratch-only observer of four unmodified v3.2.8 fixture cases."""
import copy
from contextlib import asynccontextmanager, contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import sys

import pytest

ANTI = 'tests/e2e/test_model_hub_engine_contract.py::test_antigravity_source_refresh_right_after_engine_start'
CHAT = 'tests/e2e/test_model_hub_google_chat.py::test_chat_google_text_finish_reason_and_usage'
CASES = {ANTI: 'refresh', **{f'{CHAT}[{f}-{r}-{r}-True]': f for f, r in (
    ('MAX_TOKENS', 'length'), ('SAFETY', 'content_filter'), ('STOP', 'stop'))}}
ACTIVE = {}
ROWS = {}
ABSENT = object()


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def field(obj, key):
    return ('missing',) if key not in obj else ('null',) if obj[key] is None else ('value', obj[key])


def models(ids, excluded):
    ids = list(ids)
    members = sorted(set(ids))
    return {'members': digest(members), 'order': digest(ids), 'count': len(members),
            'excluded': excluded in members, 'target_present': 'gemini-3-flash' in members}


def refresh(payload, excluded):
    return {'result': payload['ok'], 'state': payload['source_state'][0]
            if payload['source_state'][0] in ('standby', 'ready', 'error', 'degraded') else 'other',
            'details': digest([field(payload, k) for k in ('error', 'source_state')]),
            'models': models(payload['models'], excluded) if 'models' in payload else None}


def frame_projection(frame):
    if frame is None:  # terminal SSE marker, not a JSON null frame
        return {'event': 'done'}
    choices = frame['choices']
    content = [field(c['delta'], 'content') for c in choices]
    finish = [{key: field(c, key) for key in ('finish_reason', 'native_finish_reason')} for c in choices]
    usage = field(frame, 'usage')
    safe_finish = {None, 'stop', 'length', 'content_filter', 'max_tokens', 'safety'}
    return {'event': 'frame', 'choice_indices': [c['index'] for c in choices],
            'content': [x[0] for x in content], 'content_value_digest': digest(content),
            'finish': [{key: (val[0], val[1] if val[1] in safe_finish else 'other') if len(val) == 2 else val
                        for key, val in item.items()} for item in finish], 'finish_digest': digest(finish),
            'usage': usage[0], 'usage_digest': digest(usage),
            'other_fields_digest': digest({**{k: v for k, v in frame.items()
                                            if k not in ('id', 'created', 'usage', 'choices')},
                                          'choices': [{k: ({dk: dv for dk, dv in v.items() if dk != 'content'}
                                                            if k == 'delta' else v) for k, v in c.items()
                                                       if k not in ('finish_reason', 'native_finish_reason')}
                                                      for c in choices]})}


def first_difference(a, b, prefix=()):
    if isinstance(a, dict) and isinstance(b, dict):
        for key in list(a) + [k for k in b if k not in a]:
            if path := first_difference(a.get(key, ABSENT), b.get(key, ABSENT), (*prefix, key)):
                return path
    elif isinstance(a, list) and isinstance(b, list):
        for idx in range(max(len(a), len(b))):
            if path := first_difference(a[idx] if idx < len(a) else ABSENT,
                                        b[idx] if idx < len(b) else ABSENT, (*prefix, idx)):
                return path
    elif a != b:
        return prefix or ('root',)
    return None


@pytest.fixture(autouse=True)
def observe(request, monkeypatch):
    name = CASES[request.node.nodeid]
    module = request.node.module
    state = ACTIVE[name] = {'events': [], 'negatives': {}}
    events = state['events']
    if name == 'refresh':
        excluded = module._ANTIGRAVITY_NOT_ENTITLED
        real_request = module.EngineClient.management_request
        real_refresh = module._refresh
        real_upstream = module._antigravity_upstream
        real_narrow_count = 0

        @contextmanager
        def upstream(*args, **kwargs):
            seen = []
            try:
                with real_upstream(*args, **kwargs) as (url, seen):
                    yield url, seen
            finally:
                state['peer_calls'] = ['entitlement_probe' if e['path'].startswith('/v1internal:fetchAvailableModels')
                                       else 'other' for e in seen]
                state['polls'] = real_narrow_count

        async def refresh_source(*args, **kwargs):
            result = await real_refresh(*args, **kwargs)
            events.append({'event': 'refresh', **refresh(result, excluded)})
            return result

        def management(client, method, path, *args, **kwargs):
            nonlocal real_narrow_count
            result = real_request(client, method, path, *args, **kwargs)
            if method == 'GET' and path == '/auth-files/models':
                narrow = sys._getframe(1).f_code.co_name == 'narrowed'
                real_narrow_count += int(narrow)
                ids = [m['id'] for m in result.get('models') or []]
                value = {'event': 'narrow_poll' if narrow else 'refresh_listing', **models(ids, excluded)}
                # Poll repetitions and listing order are not entitlement transitions.
                if not narrow or not events or any(events[-1].get(k) != v for k, v in value.items() if k != 'order'):
                    events.append(value)
                if 'changed-list' not in state['negatives']:
                    changed = {'event': value['event'], **models([*ids[:-1], 'synthetic-changed-list-entry'], excluded)}
                    state['negatives']['changed-list'] = first_difference(value, changed) == ('members',)
            return result

        monkeypatch.setattr(module, '_antigravity_upstream', upstream)
        monkeypatch.setattr(module, '_refresh', refresh_source)
        monkeypatch.setattr(module.EngineClient, 'management_request', management)
        return

    real_server = module._server
    real_read = module.aiohttp.ClientResponse.read

    @asynccontextmanager
    async def server(handler):
        async def peer(request):
            response = await handler(request)
            events.append({'event': 'upstream', 'request_digest': digest([request.method, request.path,
                                                                          await request.json()]),
                           'response_digest': digest(response.body.hex()), 'status': response.status})
            return response
        async with real_server(peer) as address:
            yield address

    async def read(response):
        raw = await real_read(response)
        if response.url.path.endswith('/v1/chat/completions') and not state.get('chat_seen'):
            state['chat_seen'] = True
            served = response.headers.get(module.SERVED_HOP_HEADER)
            events.append({'event': 'headers', 'status': response.status,
                           'content_type_sse': response.content_type == 'text/event-stream',
                           'served_hop_digest': digest(json.loads(served)) if served else None})
            for line in raw.splitlines():
                if not line.startswith(b'data:'):
                    continue
                data = line[5:].strip()
                frame = None if data == b'[DONE]' else json.loads(data)
                value = frame_projection(frame)
                if frame is not None:
                    value['usage_matches_fixture'] = frame.get('usage') == module.CHAT_USAGE
                    value['content_matches_fixture'] = [c['delta'].get('content') == 'Fixture answer: 上海'
                                                        for c in frame['choices']]
                events.append(value)
                if frame is not None and any(isinstance(c['delta'].get('content'), str) for c in frame['choices']):
                    mutated = copy.deepcopy(frame)
                    index = next(i for i, c in enumerate(mutated['choices']) if isinstance(c['delta'].get('content'), str))
                    mutated['choices'][index]['delta'].pop('content')
                    state['negatives']['dropped-content'] = first_difference(frame_projection(frame), frame_projection(mutated)) == ('content', index)
            if events[-1]['event'] == 'frame':
                # If the stream supplied no content at all, keep that observable; do not manufacture a successful control.
                state['terminal_marker'] = 'absent'
            else:
                state['terminal_marker'] = events[-1]['event']
        return raw

    monkeypatch.setattr(module, '_server', server)
    monkeypatch.setattr(module.aiohttp.ClientResponse, 'read', read)


def pytest_collection_modifyitems(items):
    assert len(items) == 4 and {x.nodeid for x in items} == set(CASES), 'unexpected diagnostic selection'


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    result = yield
    rep = result.get_result()
    if call.when != 'call':
        assert rep.passed, 'diagnostic setup/cleanup did not pass'
        return
    name = CASES[item.nodeid]
    report = {'outcome': rep.outcome}
    if call.excinfo:
        exc = call.excinfo.value
        trace = exc.__traceback__
        fixture_lines = []
        while trace:
            if trace.tb_frame.f_globals is vars(item.module):
                fixture_lines.append([trace.tb_frame.f_code.co_name, trace.tb_lineno])
            trace = trace.tb_next
        symptom = ('narrowing_timeout' if type(exc) is AssertionError and
                   exc.args == ('engine never reached: entitlement narrowing applied',) else
                   'missing_terminal_content' if type(exc) is KeyError and exc.args == ('content',) else 'other')
        representation = rep.longreprtext
        normalized = re.sub(r'0x[0-9a-fA-F]+', '<address>', representation)
        normalized = re.sub(r"/[^\s'\"]*/(?:base|candidate)/e2e-tmp[^\s'\"]*", '<scratch>', normalized)
        normalized = re.sub(r"('after_seconds':\s*)[0-9.]+", r'\1<time>', normalized)
        report.update(symptom=symptom, fixture_lines=fixture_lines,
                      repr_digest=digest(representation), display_normalized_digest=digest(normalized))
    ROWS[name] = report


def pytest_sessionfinish(session, exitstatus):
    assert exitstatus in (0, 1) and set(ROWS) == set(ACTIVE) == set(CASES.values()), 'incomplete observation'
    from importlib.metadata import version

    import core
    import vibe
    assert version('avibe-os') == '3.2.8'
    assert all(Path(m.__file__).resolve().is_relative_to(Path(sys.prefix).resolve()) for m in (core, vibe))
    for case, state in ACTIVE.items():
        assert state['events'], 'no observable events'
        if case == 'refresh':
            assert any(e['event'] == 'refresh' for e in state['events']), 'refresh was not observed'
        else:
            assert any(e['event'] == 'frame' for e in state['events']), 'no observed Chat frame'
    Path(os.environ['DIAG_ROWS']).write_text(json.dumps({'observations': ACTIVE, 'outcomes': ROWS}))


def public_shape(value):
    if isinstance(value, dict):
        return {k: public_shape(v) for k, v in value.items()
                if 'digest' not in k and k not in ('members', 'order', 'details')}
    if isinstance(value, list):
        return [public_shape(v) for v in value]
    return value


def semantic_shape(value):
    if isinstance(value, dict):
        return {k: semantic_shape(v) for k, v in value.items() if k != 'order'}
    if isinstance(value, list):
        return [semantic_shape(v) for v in value]
    return value


def summarize(base, candidate):
    observations = {}
    controls = {}
    for case in CASES.values():
        traces = [side['observations'][case] for side in (base, candidate)]
        outcomes = [dict(side['outcomes'][case]) for side in (base, candidate)]
        equivalence = {}
        for key in ('repr_digest', 'display_normalized_digest'):
            values = [outcome.pop(key, None) for outcome in outcomes]
            equivalence[key + '_equal'] = None if None in values else values[0] == values[1]
        events = [trace['events'] for trace in traces]
        first = first_difference(*events)
        # Separate differences in a management response's raw ordering from model membership and narrowing.
        semantic_first = first_difference(*semantic_shape(events))
        peers = [trace.get('peer_calls') for trace in traces]
        terminal = [trace.get('terminal_marker') for trace in traces]
        safe = public_shape(events)
        observations[case] = {'first_event_difference': first, 'first_contract_difference': semantic_first,
                              'peer_calls': peers, 'polls': [t.get('polls') for t in traces], 'terminal': terminal,
                              'baseline': safe[0], 'candidate': None if semantic_first is None else safe[1],
                              'outcomes': outcomes, **equivalence}
        controls[case] = [trace['negatives'] for trace in traces]
    changed = all(c.get('changed-list') for c in controls['refresh'])
    dropped = all(any(c.get('dropped-content') for case in ('MAX_TOKENS', 'STOP') for c in [controls[case][side]])
                  for side in (0, 1))
    missing_null = first_difference(frame_projection({'choices': [{'index': 0, 'delta': {}}]}),
                                    frame_projection({'choices': [{'index': 0, 'delta': {'content': None}}]})) == ('content', 0)
    return {'cases': observations, 'controls': controls,
            'negatives_rejected': {'changed-list': changed, 'dropped-content': dropped, 'missing-vs-null': missing_null}}


if __name__ == '__main__':
    base, candidate = [json.loads(Path(p).read_text()) for p in sys.argv[1:3]]
    report = summarize(base, candidate)
    Path(sys.argv[3]).write_text(json.dumps(report, indent=2) + '\n')
    assert all(report['negatives_rejected'].values()), 'negative coverage incomplete; see redacted artifact'
