"""Standalone Save proof admission, egress and verdict for both release states."""
from __future__ import annotations

import ast
import json
from pathlib import Path
import re
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from core.handlers import context_rewrite as api, restore_points as points_api
from scripts import context_rewrite_guest as proof
from tests.agent_core.ai.test_hosted_pause_turn import _response, _text, _thinking
from tests.test_vibey_agent import engine  # noqa: F401


COMMIT = 'a' * 40
KEY = 'synthetic-key-12345'
ARGS = ['--owner', 'qa', '--commit', COMMIT, '--base-url', 'https://example.invalid/test',
        '--model', 'test', '--version', '1']


@pytest.mark.parametrize('flags,extra,fail', [
    (['-IB'], [], None), (['-IOB'], [], 'guest-runtime'), (['-B'], [], 'guest-runtime'),
    (['-IB'], ['--home', '/tmp'], 'invalid-arguments'), (['-IB'], ['--worker', KEY], 'invalid-arguments'),
    (['-IB'], ['--case', KEY], 'invalid-arguments'),
    (['-IB'], ['--version', '3.2.13rc8'], 'rc8-probe-required'),
    (['-IB'], ['--base-url', 'https://example.invalid/?token=' + KEY], 'invalid-base-url'),
])
def test_normal_instance_refuses_before_setup(tmp_path, flags, extra, fail):
    result = subprocess.run([sys.executable, *flags, str(proof.HERE), '--route', 'claude', *ARGS, *extra],
                            cwd=tmp_path, env={'AVIBE_HOME': str(tmp_path), 'CONTEXT_PROOF_TOKEN': KEY,
                                               'CONTEXT_EDIT_ENABLED': 'true', 'VIBE_DEPLOYMENT_ENV': 'regression'},
                            text=True, capture_output=True)
    assert result.returncode == 1 and not result.stderr and not list(tmp_path.iterdir())
    row = json.loads(result.stdout)
    if fail is None:  # An isolated non-root Linux interpreter reaches the script path check.
        assert row['fail'] in ('guest-runtime', 'guest-script-path')
        fail = row['fail']
    assert row == {'status': 'STOP', 'stage': 'arguments' if extra else 'guest', 'fail': fail}


def test_failure_codes_are_unique_content_free_literals():
    # Output allowlist: even guard and wire failures that are difficult to induce
    # must not interpolate a URL, key, provider payload or exception into STOP.
    codes = set()
    for node in ast.walk(ast.parse(proof.HERE.read_text())):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == 'require':
            arg = node.args[1]
            assert isinstance(arg, ast.Constant) and re.fullmatch('[a-z0-9]+(?:-[a-z0-9]+)+', arg.value)
            assert arg.value not in codes
            codes.add(arg.value)
    assert {'seed-signature-missing', 'answer-mismatch'} <= codes


@pytest.mark.parametrize('unsigned', [False, True])
def test_post_guard_noise_and_exception_cannot_reach_output(tmp_path, unsigned):
    # Exercise the actual fd boundary, including code which bypasses logging.
    # Fail before setup: no wheel, DB, guest command or transport is invoked.
    child = '''
import os, runpy, sys
main = runpy.run_path(sys.argv.pop(1))['main']
def noisy(args):
    secret = os.environ['CONTEXT_PROOF_TOKEN']
    print(secret, flush=True)
    os.write(2, secret.encode())
    if args.case:
        main.__globals__['require'](False, 'seed-signature-missing')
    raise RuntimeError(secret)
main.__globals__['guard'] = noisy
sys.exit(main())
'''
    extra = ['--case', 'edit-assistant'] if unsigned else []
    result = subprocess.run([sys.executable, '-IB', '-c', child, str(proof.HERE), '--route', 'gemini', *ARGS, *extra],
                            cwd=tmp_path, env={'CONTEXT_PROOF_TOKEN': KEY}, text=True, capture_output=True)
    assert result.returncode == 1 and not result.stderr and not list(tmp_path.iterdir())
    fields = {'fail': 'unexpected-error'}
    if unsigned:
        fields = {'fail': 'seed-signature-missing', 'hint': 'use --reasoning-effort high or a thinking-capable model'}
    lines = result.stdout.splitlines()
    if unsigned:
        assert lines.pop() == 'filtered cases=edit-assistant'
    assert len(lines) == 1 and json.loads(lines[0]) == {'status': 'STOP', 'stage': 'guest', **fields}


@pytest.mark.parametrize('bad', ['master', 'dirty', 'commit', 'instance', 'metadata', 'seeded', 'switching', 'hold',
                                 'non-guest', 'optimized', 'not-isolated', 'bytecode', 'root', 'slug', 'hold-reason'])
def test_live_guest_and_clean_runner_identity_are_both_required(tmp_path, monkeypatch, bad):
    args = proof.options(['--route', 'gpt', *ARGS])
    slug = 'edit-proof-qa'
    name = 'avibe-wt-' + slug
    meta = dict(slug=slug, instance=name, project='avr-wt-' + slug, target='worktree', schema_version=1,
                commit=COMMIT, dirty=False)
    values = {'meta-data': '#cloud-config\ninstance-id: id\nlocal-hostname: ' + name,
              'config/user.avibe-regression.seed': 'none', 'config/user.avibe-regression.hold.owner': 'qa',
              'config/user.avibe-regression.hold.reason': 'context-rewrite-proof',
              'config/user.avibe-regression.hold.since': '2026-12-01'}
    path = tmp_path / 'metadata.json'
    path.write_text(json.dumps(meta))
    monkeypatch.setattr(proof, 'HERE', Path('/opt/avibe/source/scripts/context_rewrite_guest.py'))
    monkeypatch.setattr(proof, 'METADATA', path)
    sock = Mock()
    sock.is_socket.return_value = True
    monkeypatch.setattr(proof, 'SOCKET', sock)
    flags = SimpleNamespace(isolated=1, optimize=0, dont_write_bytecode=1)
    monkeypatch.setattr(proof, 'sys', SimpleNamespace(platform='linux', flags=flags))
    monkeypatch.setattr(proof, 'os', SimpleNamespace(geteuid=lambda: 1000))
    monkeypatch.setattr(proof, 'socket', SimpleNamespace(gethostname=lambda: name))
    monkeypatch.setattr(proof, 'guest_value', values.__getitem__)
    proof.guard(args)  # A refusal must be caused by the broken condition, not a missing key or import.
    values['meta-data'] = 'instance-id: id\nlocal-hostname: ' + name
    proof.guard(args)
    if bad == 'not-isolated':
        flags.isolated = 0
    elif bad == 'bytecode':
        flags.dont_write_bytecode = 0
    elif bad == 'root':
        monkeypatch.setattr(proof.os, 'geteuid', lambda: 0)
    elif bad == 'slug':
        name = 'avibe-wt-normal'
        meta.update(slug='normal', instance=name, project='avr-wt-normal')
        values['meta-data'] = 'instance-id: id\nlocal-hostname: ' + name
    elif bad == 'hold-reason':
        values['config/user.avibe-regression.hold.reason'] = 'unrelated'
    elif bad == 'master':
        meta['target'] = 'master'
    elif bad == 'dirty':
        meta['dirty'] = True
    elif bad == 'commit':
        meta['commit'] = 'b' * 40
    elif bad == 'instance':
        meta['instance'] = 'avibe-master'
    elif bad == 'metadata':
        values['meta-data'] = values['meta-data'].replace(name, 'avibe-master')
    elif bad in ('seeded', 'switching'):
        values['config/user.avibe-regression.seed'] = 'regression' if bad == 'seeded' else 'switching'
    elif bad == 'hold':
        values['config/user.avibe-regression.hold.owner'] = 'other'
    elif bad == 'non-guest':
        sock.is_socket.return_value = False
    else:
        flags.optimize = 1
    path.write_text(json.dumps(meta))
    with pytest.raises(RuntimeError):
        proof.guard(args)


@pytest.fixture(autouse=True)
def return_enabled(monkeypatch):
    # Exercise the combined release even before the independent Return flip lands.
    monkeypatch.setattr(points_api, 'RESTORE_POINT_RETURN_ENABLED', True)


def stream(route, code):
    if route == 'claude':
        frames = _text(code) if code else [
            {'type': 'content_block_start', 'content_block': {'type': 'tool_use', 'id': 'tool_1', 'name': 'fixture_lookup', 'input': {}}},
            {'type': 'content_block_delta', 'delta': {'type': 'input_json_delta', 'partial_json': '{}'}},
        ]
        return _response(_thinking(), frames, stop_reason='end_turn' if code else 'tool_use', input_tokens=10, output_tokens=5)
    if route == 'gpt':
        item = ({'type': 'message', 'role': 'assistant', 'content': [{'type': 'output_text', 'text': code}]} if code else
                {'type': 'function_call', 'id': 'fc_a', 'name': 'fixture_lookup', 'call_id': 'call_a', 'arguments': '{}'})
        events = ([{'type': 'response.output_item.added', 'output_index': 0, 'item': {'type': 'message', 'id': 'msg_test'}},
                   {'type': 'response.output_text.delta', 'output_index': 0, 'delta': code},
                   {'type': 'response.output_item.done', 'output_index': 0, 'item': item}] if code else [
            {'type': 'response.output_item.added', 'output_index': 0, 'item': {**item, 'arguments': ''}},
            {'type': 'response.function_call_arguments.delta', 'output_index': 0, 'delta': '{}'},
            {'type': 'response.output_item.done', 'output_index': 0, 'item': item},
        ])
        for event in events:
            event['output_index'] = 1
        reasoning = {'type': 'reasoning', 'id': 'rs_test', 'encrypted_content': 'encrypted-proof'}
        events.insert(0, {'type': 'response.output_item.done', 'output_index': 0, 'item': reasoning})
        events.append({'type': 'response.completed', 'response': {'status': 'completed', 'output': [reasoning, item]}})
        return ''.join('data: ' + json.dumps(event) + '\n\n' for event in events)
    else:
        part = {'text': code} if code else {'functionCall': {'name': 'fixture_lookup', 'args': {}}}
        part['thoughtSignature'] = 'dGVzdA=='
        event = {'candidates': [{'content': {'parts': [part]}, 'finishReason': 'STOP'}]}
    return 'data: ' + json.dumps(event) + '\n\n'


@pytest.mark.parametrize('simulate', [False, True])
@pytest.mark.parametrize('route', ['claude', 'gpt', 'gemini'])
async def test_actual_adapter_post_and_answer_for_each_saved_case(engine, tmp_path, monkeypatch, route, simulate):
    # Fake only HTTP: a preview instead of a POST, wrong wire, lost tool signature,
    # damaged point, or missing answer must not qualify as a completed matrix.
    if simulate:
        monkeypatch.setattr(api, 'CONTEXT_EDIT_ENABLED', False)
    extra = ['--simulate-flip'] if simulate else []
    args = proof.options(['--route', route, *ARGS, *extra, '--reasoning-effort', 'high'])
    args.model = {'claude': 'claude-opus-4-6', 'gpt': 'gpt-5', 'gemini': 'gemini-3-pro'}[route]
    posts, results, errors = [], [], []

    def reply(wire):
        posts.append(wire)
        match = re.search(rb'Code: ([0-9a-f]{12})', wire.content)
        code = match[1].decode() if match else None
        if not code and b'Compute 137' in wire.content:
            code = '12560'
        if not code and b'Call fixture_lookup' not in wire.content:
            errors.append('missing code')
        if match and route == 'claude':
            code = 'Here is the answer: ' + code + '.'
        return httpx.Response(200, text=stream(route, code))

    monkeypatch.setattr(proof, 'guard', lambda _: None)
    monkeypatch.setattr(httpx.AsyncClient, '_init_transport', lambda *a, **kw: httpx.MockTransport(reply))
    await proof.matrix(args, engine, tmp_path, KEY, lambda **row: results.append(row), lambda *args: None)
    assert not errors and len(posts) == 7
    assert [row['case'] for row in results] == ['delete-middle', 'edit-assistant', 'insert-first', 'adjacent', 'edit-result']
    assert all(row['status'] == 'ANSWER' and row['route'] == route for row in results)
    assert KEY not in json.dumps(results) and api.CONTEXT_EDIT_ENABLED is (not simulate)
    assert b'fixture-private' not in posts[2].content and b'retired-4173' not in posts[0].content
    signature = {'claude': b'signed-by-opus', 'gpt': b'encrypted-proof', 'gemini': b'dGVzdA=='}[route]
    effort = {'claude': b'"thinking"', 'gpt': b'reasoning.encrypted_content', 'gemini': b'thinkingConfig'}[route]
    assert all(effort in p.content for p in posts)
    assert all(signature in p.content for p in (posts[2], posts[-1]))
    old = json.dumps('What is the last code in the conversation? Reply with only the code, no punctuation.').encode()
    labeled = json.dumps('What is the last "Code:" value in the conversation? Reply with only the code').encode()
    assert [i for i, p in enumerate(posts) if labeled in p.content] == [2]
    assert [i for i, p in enumerate(posts) if old in p.content] == [0, 3, 4]
    # The tool case has no trailing question; the instruction precedes the call.
    tool = b'Call fixture_lookup once with no arguments. After its result, reply with only the code, no punctuation.'
    assert all(tool in p.content for p in posts[5:])


@pytest.mark.parametrize('failure,expected', [
    ('damage', 'integrity-point-count'), ('empty', 'answer-mismatch'), ('wrong', 'answer-mismatch'),
    ('refused', 'provider-http-error'), ('unreachable', 'provider-network-error'),
    ('unsigned', 'seed-signature-missing'), ('private', 'wire-forbidden-content'), ('truncated', 'seed-not-final'),
])
async def test_first_failure_stops_before_next_case(engine, tmp_path, monkeypatch, failure, expected):
    args = proof.options(['--route', 'gemini', *ARGS])
    if failure in ('unsigned', 'truncated'):
        args = proof.options(['--route', 'gemini', *ARGS, '--case', 'edit-assistant', '--case', 'adjacent'])
    if failure == 'private':
        monkeypatch.setattr(proof, 'PRIVATE', 'Follow the fixture instructions')
    posts, results, stages = [], [], []

    def reply(wire):
        posts.append(wire)
        if failure == 'unreachable':
            raise httpx.ConnectError('unreachable')
        body = stream('gemini', 'incorrect')
        if failure in ('unsigned', 'truncated'):
            body = 'data: {"candidates":[{"content":{"parts":[{"text":"12560"}]},"finishReason":"STOP"}]}\n\n'
            if failure == 'truncated':
                body = body.replace('STOP', 'MAX_TOKENS')
        if failure == 'empty':
            body = 'data: {"candidates":[{"content":{"parts":[]},"finishReason":"STOP"}]}\n\n'
        return httpx.Response(403, text=KEY) if failure == 'refused' else httpx.Response(200, text=body)

    def phase(stage, *args):
        stages.append(stage)
        if stage == 'integrity' and failure == 'damage':
            with engine.begin() as conn:
                conn.exec_driver_sql('DELETE FROM restore_points')

    monkeypatch.setattr(proof, 'guard', lambda _: None)
    monkeypatch.setattr(httpx.AsyncClient, '_init_transport', lambda *a, **kw: httpx.MockTransport(reply))
    with pytest.raises(proof.ProofFailure) as caught:
        await proof.matrix(args, engine, tmp_path, KEY, lambda **row: results.append(row), phase)
    fields = {'fail': expected}
    if failure == 'unsigned':
        fields['hint'] = 'use --reasoning-effort high or a thinking-capable model'
        fields['stop_reason'] = 'stop'
    if failure == 'truncated':
        fields['stop_reason'] = 'length'
    if failure in ('empty', 'wrong'):
        fields.update(stop_reason='stop', answer_len=0 if failure == 'empty' else 9, nonce_in_answer=False)
    assert proof.failure_fields(caught.value) == fields
    assert not results and api.CONTEXT_EDIT_ENABLED is True
    assert stages[-1] == {'damage': 'integrity', 'unsigned': 'seed', 'truncated': 'seed'}.get(failure, 'answer')
    assert len(posts) == (0 if failure in ('damage', 'private') else 1)


@pytest.mark.parametrize('reason,prefix,fail', [
    ('end_turn', 'Extra: ', None), ('end_turn', 'x' * 500, None),
    ('end_turn', ' ' * 501, 'answer-too-long'), ('end_turn', 'retired-4173: ', 'answer-retired-marker'),
    ('max_tokens', 'Extra: ', 'answer-not-final'),
])
async def test_claude_selected_edit_assistant_nonce_in_longer_answer(engine, tmp_path, monkeypatch, reason, prefix, fail):
    args = proof.options(['--route', 'claude', *ARGS, '--case', 'edit-assistant', '--reasoning-effort', 'high'])
    args.model = 'claude-opus-4-6'
    posts, results = [], []

    def reply(wire):
        posts.append(wire)
        if len(posts) == 1:
            return httpx.Response(200, text=stream('claude', '12560'))
        nonce = re.search(rb'Code: ([0-9a-f]{12})', wire.content)[1].decode()
        reply = _response(_thinking(), _text(prefix + nonce), stop_reason=reason, input_tokens=10, output_tokens=5)
        return httpx.Response(200, text=reply)

    monkeypatch.setattr(proof, 'guard', lambda _: None)
    monkeypatch.setattr(httpx.AsyncClient, '_init_transport', lambda *a, **kw: httpx.MockTransport(reply))
    run = proof.matrix(args, engine, tmp_path, KEY, lambda **row: results.append(row), lambda *args: None)
    if fail:
        with pytest.raises(proof.ProofFailure) as caught:
            await run
        assert not results
        assert proof.failure_fields(caught.value) == dict(fail=fail, answer_len=len(prefix) + 12, nonce_in_answer=True,
                                                         stop_reason='length' if reason == 'max_tokens' else 'stop')
    else:
        await run
        row, = results
        assert re.fullmatch('[0-9a-f]{64}', row.pop('wire_sha256'))
        assert row == {'route': 'claude', 'case': 'edit-assistant', 'status': 'ANSWER'}
    assert len(posts) == 2
    assert proof.failure_fields(proof.ProofFailure('answer-mismatch', stop_reason=KEY))['stop_reason'] == 'unknown'


async def test_selected_cases_run_once_without_unselected_seed_posts(engine, tmp_path, monkeypatch):
    args = proof.options(['--route', 'gemini', *ARGS, '--case', 'adjacent', '--case', 'insert-first', '--case', 'adjacent'])
    posts, results = [], []

    def reply(wire):
        posts.append(wire)
        match = re.search(rb'Code: ([0-9a-f]{12})', wire.content)
        return httpx.Response(200, text=stream('gemini', match[1].decode()))

    monkeypatch.setattr(proof, 'guard', lambda _: None)
    monkeypatch.setattr(httpx.AsyncClient, '_init_transport', lambda *a, **kw: httpx.MockTransport(reply))
    await proof.matrix(args, engine, tmp_path, KEY, lambda **row: results.append(row), lambda *args: None)
    assert len(posts) == 2 and [r['case'] for r in results] == ['insert-first', 'adjacent']
    assert all(r['status'] == 'ANSWER' for r in results)
