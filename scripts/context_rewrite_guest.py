#!/usr/bin/env python3
"""Disposable Incus worktree only. See docs/plans/vibey-context-rewrite.md."""
from __future__ import annotations

import argparse
import asyncio
from contextlib import closing, nullcontext
from dataclasses import replace
import hashlib
import importlib.metadata
import json
import logging
import os
from pathlib import Path
import re
import runpy
import secrets
import socket
import subprocess
import sys
import tempfile
import types
from unittest.mock import AsyncMock, patch


HERE = Path(__file__).resolve()
METADATA = Path('/var/lib/avibe-regression/metadata.json')
SOCKET = Path('/dev/incus/sock')
ROUTES = {'claude': ('anthropic', 'anthropic'), 'gpt': ('openai_responses', 'openai'), 'gemini': ('google', 'google')}
CASES = ('delete-middle', 'edit-assistant', 'insert-first', 'adjacent', 'edit-result')
TOOL = 'fixture_lookup'
OLD = 'retired-4173'
PRIVATE = 'fixture-private'


class ProofFailure(RuntimeError):
    def __init__(self, code, *, stop_reason=None, answer_len=None, nonce_in_answer=None):
        super().__init__('proof failed')
        self.code = code
        self.stop_reason = stop_reason
        self.answer_len = answer_len
        self.nonce_in_answer = nonce_in_answer


def require(ok, code, **facts):
    if not ok:
        raise ProofFailure(code, **facts)


def failure_fields(error):
    # Only require's fixed site codes cross the output boundary, never exception text.
    code = error.code if isinstance(error, ProofFailure) else 'unexpected-error'
    fields = {'fail': code}
    if isinstance(error, ProofFailure):
        if error.stop_reason is not None:
            reasons = ('stop', 'length', 'tool_use', 'refusal', 'safety', 'aborted', 'error')
            fields['stop_reason'] = next((r for r in reasons if r == error.stop_reason), 'unknown')
        if error.answer_len is not None:
            fields.update(answer_len=error.answer_len, nonce_in_answer=error.nonce_in_answer)
    if code == 'seed-signature-missing':
        fields['hint'] = 'use --reasoning-effort high or a thinking-capable model'
    return fields


def guest_value(path):
    # Incus authenticates guest root. Elevate only the fixed, read-only socket
    # query, never the wheel or probe. No inherited proxy, curlrc, stdin or key.
    return subprocess.run(
        ['/usr/bin/sudo', '-n', '--', '/usr/bin/curl', '-q', '-fsS', '--noproxy', '*', '--max-time', '3',
         '--unix-socket', str(SOCKET), 'http://localhost/1.0/' + path],
        env={'PATH': '/usr/bin:/bin'}, stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=5, text=True,
    ).stdout.strip()


def guard(args):
    require(sys.platform == 'linux' and sys.flags.isolated and sys.flags.dont_write_bytecode
            and not sys.flags.optimize and os.geteuid() != 0, 'guest-runtime')
    require(HERE == Path('/opt/avibe/source/scripts/context_rewrite_guest.py'), 'guest-script-path')
    require(SOCKET.is_socket() and METADATA.is_file() and not METADATA.is_symlink(), 'guest-metadata')
    meta = json.loads(METADATA.read_bytes())
    slug = meta['slug']
    require(re.fullmatch(r'edit-proof-[a-z0-9-]{1,28}[a-z0-9]', slug), 'guest-slug')
    instance = 'avibe-wt-' + slug
    require(meta['schema_version'] == 1 and meta['target'] == 'worktree' and meta['dirty'] is False
            and meta['commit'] == args.commit and re.fullmatch('[0-9a-f]{40}', args.commit)
            and meta['project'] == 'avr-wt-' + slug and meta['instance'] == instance and socket.gethostname() == instance,
            'guest-identity')
    hostnames = [line for line in guest_value('meta-data').splitlines() if line.startswith('local-hostname:')]
    require(hostnames == ['local-hostname: ' + instance], 'guest-hostname')
    require(guest_value('config/user.avibe-regression.seed') == 'none', 'guest-seeded')
    require(args.owner.strip() and guest_value('config/user.avibe-regression.hold.owner') == args.owner, 'guest-hold-owner')
    require(guest_value('config/user.avibe-regression.hold.reason') == 'context-rewrite-proof', 'guest-hold-reason')
    require(guest_value('config/user.avibe-regression.hold.since'), 'guest-hold-missing')


def argument_parser():
    parser = argparse.ArgumentParser(prog='context_rewrite_guest.py', description=__doc__, allow_abbrev=False)
    parser.add_argument('--route', choices=ROUTES, required=True)
    for name in ('model', 'base-url', 'version', 'commit', 'owner'):
        parser.add_argument('--' + name, required=True)
    parser.add_argument('--reasoning-effort', choices=('low', 'medium', 'high'), default='low')
    parser.add_argument('--case', choices=CASES, action='append')
    parser.add_argument('--simulate-flip', action='store_true')
    return parser


def options(argv):
    try:
        args = argument_parser().parse_args(argv)
    except SystemExit:
        raise ProofFailure('invalid-arguments') from None
    require(re.fullmatch(r'https://[a-zA-Z0-9.-]+(?::[0-9]{1,5})?(?:/[a-zA-Z0-9._~-]+)*/?', args.base_url), 'invalid-base-url')
    # The published rc8 wheel requires the pre-retirement probe at f8732333.
    # install_fixture also requires an exact match with the installed wheel.
    require(args.version != '3.2.13rc8', 'rc8-probe-required')
    require(re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]*', args.model), 'invalid-model')
    args.cases = tuple(case for case in CASES if not args.case or case in args.case)
    return args


def install_fixture(home, version):
    probe = runpy.run_path(str(HERE.with_name('sqlite_predecessor_contract.py')))
    env = probe['_probe_env'](home)
    os.environ.clear()
    os.environ.update(env, PATH='/usr/local/bin:/usr/bin:/bin')
    os.chdir(home)
    tempfile.tempdir = None
    require(sys.prefix != sys.base_prefix and importlib.metadata.version('avibe-os') == version, 'wheel-version')
    import storage
    from config import paths
    from config.v2_config import V2Config
    from storage.db import create_sqlite_engine
    from vibe import service_main

    # Select only test fixtures from the runner's synced checkout, never product code.
    from core.handlers import context_rewrite as api
    from modules.agents.vibey import context_save
    for module in (storage, service_main, paths, api, context_save):
        require(Path(module.__file__).resolve().is_relative_to(Path(sys.prefix).resolve()), 'wheel-module-path')
    package = types.ModuleType('tests')
    package.__path__ = [str(HERE.parents[1] / 'tests')]
    sys.modules['tests'] = package
    sys.modules['main'] = service_main
    db = paths.get_sqlite_state_path().resolve()
    require(db == home / 'state/vibe.sqlite' and not db.exists(), 'fixture-db-path')
    paths.ensure_data_dirs()
    V2Config.default().save()
    probe['_prepare_fixture_registry'](home, db)
    return create_sqlite_engine(db)


def capture(engine, sid):
    from storage.context_versions import capture as current

    with engine.connect() as conn:
        conn.exec_driver_sql('BEGIN')
        return current(conn, sid)


async def controller_for(engine, home, store, model):
    from core.bots import BotService
    from core.session_turns import SessionTurnManager
    from storage import context_rewrite, restore_points
    from tests.test_vibey_agent import _Harness, _SCOPES, upsert_scope, NOW

    bot = BotService(store).ensure_main_bot()
    with engine.begin() as conn:
        _SCOPES['avibe'] = upsert_scope(conn, platform='avibe', scope_type='project', native_id='probe', now=NOW)
        context_rewrite.set_enabled(conn, True)
        restore_points.set_enabled(conn, True)
    # Local assembly only. No service, gateway or agent tools on the network path.
    h = _Harness(engine, home, 'avibe', [])
    controller = h.controller
    controller.vibe_agent_store = store
    controller.resolve_vibe_agent_for_context = lambda *a, **kw: replace(bot.agent, model=model)
    controller.model_hub_runtime.describe_vibey_request = AsyncMock(return_value=await controller._resolve('vibey', model))
    controller.agent_service.agents = {'vibey': h.agent}
    turns = SessionTurnManager(controller)
    turns._engine = engine
    turns._resume_post_terminal = AsyncMock()
    controller.session_turns = turns
    return turns


def signed_payloads(messages, protocol):
    from core.agent_core.messages import ThinkingBlock, ToolCallBlock

    for message in messages:
        for block in message.content:
            if isinstance(block, (ThinkingBlock, ToolCallBlock)) and block.signature:
                if protocol == 'openai_responses':
                    yield json.loads(block.signature)['encrypted_content']
                else:
                    yield block.signature


async def send(client, endpoint, effort, messages, tools, code=None):
    from core.agent_core.ai.provider import Done, ModelRequest, ProviderError, MalformedToolCall
    from core.agent_core.ai.registry import create_adapter
    from core.agent_core.cancel import CancelToken
    from core.agent_core.messages import TextBlock, ThinkingBlock, message_to_dict

    require(endpoint.token, 'endpoint-token-missing')
    request = ModelRequest(endpoint, 'Follow the fixture instructions exactly.', tuple(messages), tools, 4096,
                           cache='none', reasoning_effort=effort, successful_wires=[])
    sent = []

    def check_wire(wire):
        # Check the actual bytes at the last boundary before sending. No retries,
        # redirects, alternate destinations or follow-up tool requests.
        require(not sent and wire.method == 'POST' and str(wire.url).startswith(endpoint.base_url.rstrip('/') + '/'),
                'wire-destination-or-repeat')
        body = wire.content
        require(endpoint.token.encode() not in body and PRIVATE.encode() not in body and OLD.encode() not in body,
                'wire-forbidden-content')
        if code:
            require(body.count(code.encode()) == 1, 'wire-code-count')
            for signature in signed_payloads(messages, endpoint.protocol):
                require(signature and json.dumps(signature, ensure_ascii=False).encode() in body, 'wire-signature-missing')
            if tools:
                call, result = {'anthropic': (b'"tool_use"', b'"tool_result"'),
                                'openai_responses': (b'"function_call"', b'"function_call_output"'),
                                'google': (b'"functionCall"', b'"functionResponse"')}[endpoint.protocol]
                require(0 <= body.find(call) < body.find(result) < body.find(code.encode()), 'wire-tool-order')
        sent.append(hashlib.sha256(body).hexdigest())

    # Adapters turn HTTP hook exceptions into ProviderError. Retain the original
    # site so a blocked request never looks like a provider failure.
    blocked = None

    async def inspect(wire):
        nonlocal blocked
        if blocked is not None:
            raise blocked
        try:
            check_wire(wire)
        except ProofFailure as error:
            blocked = error
            raise

    adapter = create_adapter(endpoint.protocol, client=client, gateway=False)

    async def read_stream():
        done = None
        async for event in adapter.stream(request, CancelToken()):
            require(done is None, 'stream-after-done')
            require(not isinstance(event, MalformedToolCall), 'stream-malformed-tool')
            if isinstance(event, ProviderError):
                require(event.status is None, 'provider-http-error')
                require(event.kind != 'network', 'provider-network-error')
                raise ProofFailure('provider-stream-error')
            if isinstance(event, Done):
                done = event.message
        return done

    client.event_hooks['request'].append(inspect)
    try:
        done = await asyncio.wait_for(read_stream(), timeout=120)
    finally:
        client.event_hooks['request'].remove(inspect)
        if blocked is not None:
            raise blocked from None
    require(done and len(sent) == len(request.successful_wires) == 1 and not done.error_message, 'stream-incomplete',
            stop_reason=done.stop_reason if done else None)
    require(endpoint.token not in json.dumps(message_to_dict(done), ensure_ascii=False), 'response-forbidden-content',
            stop_reason=done.stop_reason)
    if code:
        # Count all visible characters, including whitespace. Thinking is never evidence.
        answer = ''.join(b.text for b in done.content if isinstance(b, TextBlock))
        facts = dict(stop_reason=done.stop_reason, answer_len=len(answer), nonce_in_answer=code in answer)
        require(done.stop_reason == 'stop' and all(isinstance(b, (TextBlock, ThinkingBlock)) for b in done.content),
                'answer-not-final', **facts)
        require(code in answer, 'answer-mismatch', **facts)
        require(OLD not in answer, 'answer-retired-marker', **facts)
        require(len(answer) <= 512, 'answer-too-long', **facts)
    return done, sent[0]


async def seed(case, client, endpoint, effort, code):
    from core.agent_core.messages import (
        AssistantMessage, Origin, TextBlock, ThinkingBlock, ToolCallBlock, ToolResultMessage, UserMessage, text,
    )
    from core.agent_core.tools.base import ToolSpec

    def user(value):
        return UserMessage((text(value),))

    def reply(value, *thinking):
        return AssistantMessage((*thinking, text(value)), origin, 'stop')

    origin = Origin(endpoint.provider, endpoint.protocol, endpoint.model_id)
    value = 'Code: ' + code
    old = 'Code: ' + OLD
    start = user('Remember the code for this test.')
    ack = reply('Noted.')
    question = user('What is the last code in the conversation? Reply with only the code, no punctuation.')
    tools = ()
    if case == 'delete-middle':
        original = [user(value), reply(old), user('Keep the code on file.'), ack]
        expected = [original[0], *original[2:]]
        edit = ('delete', 1, None)
    elif case == 'edit-assistant':
        question = user('What is the last "Code:" value in the conversation? Reply with only the code')
        # Keep a real signed reply alongside the one whose reasoning Save must drop.
        task = user('Compute 137 times 83 plus 29 times 41. Reply with just the integer, no separators.')
        kept, _ = await send(client, endpoint, effort, [task], ())
        require(kept.stop_reason == 'stop', 'seed-not-final', stop_reason=kept.stop_reason)
        require(any(signed_payloads([kept], endpoint.protocol)), 'seed-signature-missing', stop_reason=kept.stop_reason)
        require(any(isinstance(block, TextBlock) and block.text.strip() for block in kept.content), 'seed-text-missing',
                stop_reason=kept.stop_reason)
        original = [task, kept, start, reply(old, ThinkingBlock(PRIVATE, PRIVATE + '-signature'))]
        expected = [task, kept, start, reply(value)]
        edit = ('replace', 3, value)
    elif case == 'insert-first':
        original = [start, ack]
        expected = [user(value), start, ack]
        edit = ('insert', 0, value)
    elif case == 'adjacent':
        original = [start, ack, user('Keep it on file.'), reply('OK.')]
        inserted = replace(reply(value), origin=Origin('context-edit', 'anthropic', 'context-edit'))
        expected = [start, ack, inserted, *original[2:]]
        edit = ('insert', 2, value)
    else:
        require(case == 'edit-result', 'seed-unknown-case')
        tools = (ToolSpec(TOOL, 'Return the fixture code.', {'type': 'object', 'properties': {}}),)
        start = user('Call fixture_lookup once with no arguments. After its result, reply with only the code, no punctuation.')
        owner, _ = await send(client, endpoint, effort, [start], tools)
        calls = [block for block in owner.content if isinstance(block, ToolCallBlock)]
        require(len(calls) == 1, 'seed-tool-count', stop_reason=owner.stop_reason)
        call = calls[0]
        require(owner.stop_reason == 'tool_use' and call.name == TOOL and not call.arguments, 'seed-tool-mismatch',
                stop_reason=owner.stop_reason)
        # Never execute a model action. Replay its real call and signatures with a canned result.
        result = ToolResultMessage(call.id, call.name, (text(old),))
        original = [start, owner, result]
        expected = [start, owner, replace(result, content=(text(value),))]
        edit = ('replace', 1, value)
    return original, expected, edit, tools, ([] if tools else [question])


async def exercise(args, engine, turns, client, endpoint, case, phase):
    from core.agent_core.harness.projection import context_view
    from core.agent_core.messages import UserMessage, ToolResultMessage
    from core.handlers import context_rewrite as api
    from storage import messages_service, restore_points
    from storage.agent_transcript import SQLiteTranscriptStore
    from tests.test_vibey_agent import _SCOPES, _insert_session

    sid = 'ses_proof' + str(CASES.index(case))
    code = secrets.token_hex(6)
    original, expected, (op, index, value), tools, tail = await seed(case, client, endpoint, args.reasoning_effort, code)
    phase('fixture')
    with engine.begin() as conn:
        _insert_session(conn, sid, _SCOPES['avibe'])
        conn.exec_driver_sql('UPDATE agent_sessions SET workdir=? WHERE id=?', (str(Path(engine.url.database).parent.parent), sid))
    transcript = SQLiteTranscriptStore(engine)
    for msg in original:
        if isinstance(msg, UserMessage):
            with engine.begin() as conn:
                mid = messages_service.append(conn, session_id=sid, scope_id=_SCOPES['avibe'], platform='avibe',
                                              author='user', message_type='user', text=msg.content[0].text)['id']
            await transcript.consume_input(sid, mid, msg)
        elif isinstance(msg, ToolResultMessage):
            await transcript.append_tool_result(sid, msg, details={})
        else:
            await transcript.append_response(sid, msg, final=msg.stop_reason == 'stop')
    require(list(context_view(await transcript.load(sid)).messages) == original, 'fixture-history-mismatch')
    before = capture(engine, sid)
    ledger = runpy.run_path(str(HERE.with_name('restore_point_guest.py')))['ledger']
    db = Path(engine.url.database)
    records = ledger(db)

    async def invoke(action, **payload):
        return await api.handle(turns, {'session_id': sid, 'caller': {'kind': 'local'}, 'language': 'en',
                                        'action': action, 'payload': payload})

    phase('preview')
    page = await invoke('list', limit=100)
    require(page['ok'] and page['restore_points_enabled'] and page['save_enabled'] is (not args.simulate_flip),
            'preview-list-or-gate')
    base = page['base_head']
    key = [b['id'] for b in page['blocks'] if b['kind'] != 'system'][index]
    detail = await invoke('detail', id=key, base_head=base)
    require(detail['ok'] and PRIVATE not in json.dumps([page, detail]), 'preview-detail')
    if op == 'insert':
        change = dict(op=op, before=key, role='user' if index == 0 else 'assistant', text=value)
    elif op == 'replace':
        part, = [i for i, p in enumerate(detail['parts']) if p.get('text') == 'Code: ' + OLD and p['editable']]
        change = dict(op=op, id=key, part=part, text=value)
    else:
        change = dict(op=op, id=key)
    payload = dict(changes=[change], base_head=base)
    preview = await invoke('preview-edit', **payload)
    require(preview['ok'], 'preview-rejected')
    warnings = {item['code'] for item in preview['warnings']}
    if case == 'edit-assistant':
        require('assistant_reasoning_dropped' in warnings, 'preview-reasoning-warning-missing')
    if op == 'insert':
        require('adjacent_role' in warnings, 'preview-adjacent-warning-missing')
    phase('save')
    guard(args)
    scope = nullcontext()
    if args.simulate_flip:
        require(api.CONTEXT_EDIT_ENABLED is False and (await invoke('save', **payload))['code'] == 'feature_off',
                'save-not-dormant')
        scope = patch.object(api, 'CONTEXT_EDIT_ENABLED', True)
    with scope:
        saved = await invoke('save', **payload)
    require(saved['ok'] and saved['context_edited'] and api.CONTEXT_EDIT_ENABLED is (not args.simulate_flip),
            'save-or-gate-failed')
    phase('integrity')
    active = capture(engine, sid)
    require(before.id != active.id == saved['version_id'] and (await invoke('list'))['base_head'] == saved['base_head'],
            'integrity-head-mismatch')
    with engine.connect() as conn:
        points = restore_points.points(conn, sid)
        require(len(points) == 1, 'integrity-point-count')
        point = points[0]
        require(point['kind'] == 'auto_before_edit' and point['id'] == saved['saved_point_id'] and point['version_id'] == before.id,
                'integrity-point-mismatch')
        require(conn.exec_driver_sql('SELECT version_id FROM context_roots WHERE session_id=?', (sid,)).scalar_one_or_none() == active.id,
                'integrity-root-mismatch')
        for version in (before, active):
            require(conn.exec_driver_sql('SELECT body FROM context_versions WHERE id=?', (version.id,)).scalar_one_or_none()
                    == version.body, 'integrity-version-mismatch')
        require(not messages_service.find_in_session(conn, session_id=sid, query=OLD)['total'], 'integrity-search-leak')
    loaded = await SQLiteTranscriptStore(engine).load_for_run(sid)
    history = list(context_view(loaded.entries).messages)
    require(history == expected, 'integrity-history-mismatch')
    current = ledger(db)
    for table in ('messages', 'agent_events', 'context_versions', 'context_roots', 'restore_points'):
        require(all(current[table].get(k) == record for k, record in records[table].items()), 'integrity-ledger-changed')
    phase('answer')
    guard(args)
    _, digest = await send(client, endpoint, args.reasoning_effort, history + tail, tools, code)
    require(ledger(db) == current, 'answer-ledger-changed')
    return digest


async def matrix(args, engine, home, key, report, phase):
    import httpx
    from core.agent_core.ai.provider import ModelEndpoint
    from core.handlers import context_rewrite as api
    from tests.test_vibey_agent import _agent_store

    require(api.CONTEXT_EDIT_ENABLED is (not args.simulate_flip), 'setup-gate-mismatch')
    protocol, provider = ROUTES[args.route]
    endpoint = ModelEndpoint(protocol, args.base_url, args.model, key, provider=provider)
    with closing(_agent_store(engine)) as store:
        turns = await controller_for(engine, home, store, args.model)
        async with httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=90) as client:
            for case in args.cases:
                phase('seed', case)
                guard(args)
                digest = await exercise(args, engine, turns, client, endpoint, case, phase)
                report(route=args.route, case=case, status='ANSWER', wire_sha256=digest)


def main():
    if sys.argv[1:] in (['--help'], ['-h']):
        argument_parser().print_help()
        return 0
    # The output channel carries fixed verdicts, case names, digests and a test fixture path.
    # Silence argparse (including unknown argument values), imports, logs, native
    # writes, exceptions and interpreter shutdown before reading any input.
    out = os.fdopen(os.dup(1), 'w')
    with open(os.devnull, 'w') as sink:
        os.dup2(sink.fileno(), 1)
        os.dup2(sink.fileno(), 2)
    logging.disable(sys.maxsize)
    state = {}
    filtered = ()

    def report(**row):
        print(json.dumps(row), file=out, flush=True)

    def phase(stage, case=None):
        state['stage'] = stage
        if case:
            state['case'] = case

    try:
        phase('arguments')
        args = options(sys.argv[1:])
        if args.case:
            filtered = args.cases
        phase('guest')
        guard(args)
        phase('credential')
        key = os.environ.pop('CONTEXT_PROOF_TOKEN', '')
        require(re.fullmatch('[!-~]{12,4096}', key) and key not in ' '.join(sys.argv), 'credential-invalid')
        phase('installation')
        os.umask(0o077)
        home = Path(tempfile.mkdtemp(prefix='edit-proof-', dir='/tmp'))
        report(fixture=str(home), route=args.route, simulated=args.simulate_flip)
        engine = install_fixture(home, args.version)
        try:
            phase('setup')
            asyncio.run(matrix(args, engine, home, key, report, phase))
        finally:
            engine.dispose()
        return 0
    except BaseException as error:
        report(status='STOP', **state, **failure_fields(error))
        return 1
    finally:
        if filtered:
            print('filtered cases=' + ','.join(filtered), file=out, flush=True)


if __name__ == '__main__':
    sys.exit(main())
