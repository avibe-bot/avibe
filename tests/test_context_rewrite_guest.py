"""The dormant Save tests don't cover the standalone proof's admission, egress or verdict."""
from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from core.handlers import context_rewrite as api
from scripts import context_rewrite_guest as proof
from tests.agent_core.ai.test_hosted_pause_turn import _response, _text, _thinking
from tests.test_vibey_agent import engine  # noqa: F401


COMMIT = 'a' * 40
KEY = 'synthetic-key-12345'
ARGS = ['--owner', 'qa', '--commit', COMMIT, '--base-url', 'https://example.invalid/test',
        '--model', 'test', '--version', '1', '--simulate-flip']


@pytest.mark.parametrize('flags,extra,stage', [
    (['-IB'], [], 'guest'), (['-IOB'], [], 'guest'), (['-B'], [], 'guest'),
    (['-IB'], ['--home', '/tmp'], 'arguments'), (['-IB'], ['--worker', KEY], 'arguments'),
    (['-IB'], ['--version', '3.2.13rc8'], 'arguments'),  # Only the pinned pre-retirement probe may run against rc8.
    (['-IB'], ['--base-url', 'https://example.invalid/?token=' + KEY], 'arguments'),
])
def test_normal_instance_refuses_before_setup(tmp_path, flags, extra, stage):
    result = subprocess.run([sys.executable, *flags, str(proof.HERE), '--route', 'claude', *ARGS, *extra],
                            cwd=tmp_path, env={'AVIBE_HOME': str(tmp_path), 'CONTEXT_PROOF_TOKEN': KEY,
                                               'CONTEXT_EDIT_ENABLED': 'true', 'VIBE_DEPLOYMENT_ENV': 'regression'},
                            text=True, capture_output=True)
    assert result.returncode == 1 and not result.stderr and not list(tmp_path.iterdir())
    assert json.loads(result.stdout) == {'status': 'STOP', 'stage': stage}


def test_post_guard_noise_and_exception_cannot_reach_output(tmp_path):
    # Exercise the actual fd boundary, including code which bypasses logging.
    # Fail before setup: no wheel, DB, guest command or transport is invoked.
    child = '''
import os, runpy, sys
main = runpy.run_path(sys.argv.pop(1))['main']
def noisy(_):
    secret = os.environ['CONTEXT_PROOF_TOKEN']
    print(secret, flush=True)
    os.write(2, secret.encode())
    raise RuntimeError(secret)
main.__globals__['guard'] = noisy
sys.exit(main())
'''
    result = subprocess.run([sys.executable, '-IB', '-c', child, str(proof.HERE), '--route', 'gemini', *ARGS],
                            cwd=tmp_path, env={'CONTEXT_PROOF_TOKEN': KEY}, text=True, capture_output=True)
    assert result.returncode == 1 and not result.stderr and not list(tmp_path.iterdir())
    assert json.loads(result.stdout) == {'status': 'STOP', 'stage': 'guest'}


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


@pytest.mark.parametrize('route', ['claude', 'gpt', 'gemini'])
async def test_actual_adapter_post_and_answer_for_each_saved_case(engine, tmp_path, monkeypatch, route):
    # Fake only HTTP: a preview instead of a POST, wrong wire, lost tool signature,
    # damaged point, or missing answer must not qualify as a completed matrix.
    args = proof.options(['--route', route, *ARGS, '--reasoning-effort', 'high'])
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
        return httpx.Response(200, text=stream(route, code))

    monkeypatch.setattr(proof, 'guard', lambda _: None)
    monkeypatch.setattr(httpx.AsyncClient, '_init_transport', lambda *a, **kw: httpx.MockTransport(reply))
    await proof.matrix(args, engine, tmp_path, KEY, lambda **row: results.append(row), lambda *args: None)
    assert not errors and len(posts) == 7
    assert [row['case'] for row in results] == ['delete-middle', 'edit-assistant', 'insert-first', 'adjacent', 'edit-result']
    assert all(row['status'] == 'ANSWER' and row['route'] == route for row in results)
    assert KEY not in json.dumps(results) and api.CONTEXT_EDIT_ENABLED is False
    assert b'fixture-private' not in posts[2].content and b'retired-4173' not in posts[0].content
    signature = {'claude': b'signed-by-opus', 'gpt': b'encrypted-proof', 'gemini': b'dGVzdA=='}[route]
    effort = {'claude': b'"thinking"', 'gpt': b'reasoning.encrypted_content', 'gemini': b'thinkingConfig'}[route]
    assert all(effort in p.content for p in posts)
    assert all(signature in p.content for p in (posts[2], posts[-1]))


@pytest.mark.parametrize('failure', ['damage', 'empty', 'wrong', 'refused', 'unreachable'])
async def test_first_failure_stops_before_next_case(engine, tmp_path, monkeypatch, failure):
    args = proof.options(['--route', 'gemini', *ARGS])
    posts, results, stages = [], [], []

    def reply(wire):
        posts.append(wire)
        if failure == 'unreachable':
            raise httpx.ConnectError('unreachable')
        body = stream('gemini', 'incorrect')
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
    with pytest.raises(RuntimeError, match='proof failed'):
        await proof.matrix(args, engine, tmp_path, KEY, lambda **row: results.append(row), phase)
    assert not results and api.CONTEXT_EDIT_ENABLED is False
    assert stages[-1] == ('integrity' if failure == 'damage' else 'answer')
    assert len(posts) == (0 if failure == 'damage' else 1)
