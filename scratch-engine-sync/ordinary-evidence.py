"""Redact ordinary-turn captures and record blocking leaf-level differences."""
import hashlib
import json
import re
import sys
from pathlib import Path
from xml.etree import ElementTree as ET


def digest(obj):
    return hashlib.sha256(json.dumps(obj, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def evidence(junit, rows, status):
    testcases = ET.parse(junit).getroot().iter('testcase') if junit.is_file() else ()
    cases = {}
    for case in testcases:
        name = case.attrib['name']
        fault = next((child for child in case if child.tag in {'failure', 'error', 'skipped'}), None)
        state = fault.tag if fault is not None else 'pass'
        item = {'result': state}
        if fault is not None:
            summary = (fault.attrib.get('message') or '').split(':', 1)[0].split('\n', 1)[0]
            item['failure_class'] = summary if summary.replace(' ', '').isidentifier() else None
            # Only explicitly authored fixture paths, not host/process paths or assertion operands.
            lines = [line.split(':', 2)[:2] for line in (fault.text or '').splitlines()
                     if line.startswith(('tests/e2e/test_sync_grouping_', 'tests/e2e/sync_grouping_tls_peer.py:',
                                         'tests/e2e/test_independent_'))]
            item['fixture_locations'] = [':'.join(pair) for pair in lines if len(pair) == 2 and pair[1].strip().isdigit()]
        cases[name] = item
    captured = {}
    for file in sorted(rows.glob('*.json')):
        data = json.loads(file.read_bytes())
        assert file.stem == data['route'] and data['schema'] == 1
        captured[data['route']] = {'sha256': digest(data), 'turns': [
            {'status': item['status'], 'outcome': item['outcome'], 'upstream_requests': len(item['requests']),
             'stream': item['content_type'] == 'text/event-stream'} for item in data['turns']
        ]}
    transport = {}
    for file in sorted((rows.parent / 'diag').glob('oauth-*.json')):
        if file.stem != 'oauth-anthropic':
            continue
        diag = json.loads(file.read_bytes())
        transport[file.stem] = {
            'proxy': [p for p in diag['proxy'] if p in {'api.anthropic.com:443', 'rejected'}],
            'peer_stages': [s for s in diag['peer_stages'] if s in {'headers', 'read', 'return', 'flushed'}],
            'gateway_stages': [s for s in diag.get('gateway_stages', []) if s in {
                f'{n}:{stage}' for n in (1, 2, 3) for stage in ('post', 'body', 'settled', 'headers:200', 'headers:400',
                                                               'headers:500', 'headers:502', 'headers:504')
            }],
            'inference_requests': int(diag['inference_requests']), 'control_requests': int(diag['control_requests']),
        }
        python_symbol = re.compile(r'^(?:vibe|core|aiohttp|modules\.agents|tests\.e2e)(?:\.\w+){2,}$')
        if diag.get('python_symbols'):
            transport[file.stem]['python_stack_symbols'] = [
                [s for s in frame if isinstance(s, str) and python_symbol.fullmatch(s)]
                for frame in diag['python_symbols']
            ]
        if diag.get('failure_trace'):
            transport[file.stem]['failure_trace'] = [
                {'kind': row.get('kind') if row.get('kind') in {
                    'success', 'http_error', 'network_error', 'timeout', 'protocol_error', 'invalid_response',
                } else 'other', 'http_status': row.get('http_status') if type(row.get('http_status')) is int else None,
                 'code_sha256': digest(row['code']) if row.get('code') else None,
                 'markers': [s for s in row.get('detail_markers', []) if s in {
                     'connection reset', 'unexpected eof', 'context canceled', 'invalid', 'json', 'sse', 'timeout',
                     'gzip', 'tool', 'tls',
                 }]}
                if 'kind' in row else
                {'recovery_reason': row['recovery_reason'] if row.get('recovery_reason') in {
                    'server_error', 'network', 'rate_limited', 'quota_exhausted',
                } else 'other', 'delay_seconds': int(row['delay_seconds'])}
                for row in diag['failure_trace']
            ]
        stack = file.with_suffix('.private-stack')
        if stack.is_file():
            # Export only allowlisted Go function symbols, not arguments or full goroutine traces.
            allowed = re.compile(r'^((?:github\.com/router-for-me/CLIProxyAPI/v8/[\w./-]+|'
                                 r'github\.com/gin-gonic/gin|net(?:/http)?|crypto/tls|internal/poll|runtime|sync)\.'
                                 r'(?:\(\*?\w+\)\.)?[\w.-]+)\(')
            dump = stack.read_text(errors='replace')
            threads = re.split(r'(?m)^goroutine \d+ ', dump)[1:]
            transport[file.stem]['stack_received'] = 'SIGQUIT' in dump
            transport[file.stem]['goroutine_count'] = len(threads)
            stacks = []
            for thread in threads:
                frames = [match[1] for line in thread.splitlines() if (match := allowed.match(line))]
                if any(x.startswith('github.com/router-for-me/CLIProxyAPI/v8/') for x in frames):
                    top = any('/internal/api/' in x or '/internal/runtime/executor/' in x for x in frames)
                    stacks.append((not top, frames[:20]))
            transport[file.stem]['engine_stack_symbols'] = [frames for _, frames in sorted(stacks)[:24]]
    return {'pytest_exit': status, 'cases': cases, 'captured': captured, 'transport': transport}


ABSENT = object()


def difference(left, right, p=''):
    if left is ABSENT or right is ABSENT or type(left) is not type(right):
        yield p, 'missing/type changed', left, right
    elif isinstance(left, dict):
        for k in sorted(left.keys() | right.keys()):
            yield from difference(left.get(k, ABSENT), right.get(k, ABSENT), f'{p}/{k}')
    elif isinstance(left, list):
        for i in range(max(len(left), len(right))):
            yield from difference(left[i] if i < len(left) else ABSENT, right[i] if i < len(right) else ABSENT, f'{p}/{i}')
    elif left != right:
        yield p, 'value changed', left, right


def qualified_pair(left, right):
    return left['pytest_exit'] == right['pytest_exit'] == 0 and len(left['cases']) == len(right['cases']) == 27 and \
        set(left['cases']) == set(right['cases']) and all(x['result'] == 'pass' for side in (left, right)
                                                        for x in side['cases'].values()) and \
        len(left['captured']) == len(right['captured']) == 25 and set(left['captured']) == set(right['captured'])


def compare(base, new, output):
    base_report, new_report = (json.loads((folder.parent.parent / 'evidence' / f'{folder.parent.name}-ordinary.json')
                                         .read_bytes()) for folder in (base, new))
    diffs = {}
    # Equality is typed and explicit across missing, null and values. No -4 ledger is imported.
    for name in sorted({f.name for folder in (base, new) for f in folder.glob('*.json')}):
        one, two = (json.loads((folder / name).read_bytes()) if (folder / name).is_file() else ABSENT
                    for folder in (base, new))
        changed = [{
            'path': p or '/', 'reason': reason,
            'baseline': 'missing' if a is ABSENT else ('null' if a is None else digest(a)),
            'candidate': 'missing' if b is ABSENT else ('null' if b is None else digest(b)),
        } for p, reason, a, b in difference(one, two)]
        if changed:
            diffs[name.removesuffix('.json')] = changed
    accepted = qualified_pair(base_report, new_report) and not diffs
    result = {'complete_match': accepted, 'differences': diffs,
              'ordinary_matrix_complete': qualified_pair(base_report, new_report)}
    output.write_text(json.dumps(result, indent=2, sort_keys=True) + '\n')
    return int(not accepted)


if __name__ == '__main__':
    if sys.argv[1] == 'compare':
        raise SystemExit(compare(*map(Path, sys.argv[2:])))
    junit, rows, output = map(Path, sys.argv[1:4])
    output.write_text(json.dumps(evidence(junit, rows, int(sys.argv[4])), indent=2, sort_keys=True) + '\n')
