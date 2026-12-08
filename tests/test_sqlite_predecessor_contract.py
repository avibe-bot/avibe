"""Controls for the guard; no source fixture certifies a published binary."""
from __future__ import annotations

import json
from pathlib import Path
import runpy
import sqlite3
from types import SimpleNamespace

import pytest

from scripts import sqlite_predecessor_contract as contract

pytestmark = pytest.mark.no_sqlite_template


def _release(tag, at, **values):
    return {'tag_name': tag, 'published_at': at, 'draft': False, **values}


def test_selects_immediately_previous_publication_including_same_graph_rcs(monkeypatch):
    releases = [
        _release('v9.0.0', '2026-10-01T00:00:00Z'),
        _release('gh-v3.2.5rc19', '2026-11-08T01:00:00Z'),
        _release('gh-v3.2.5rc20', '2026-11-08T02:00:00Z'),
        {**_release('gh-v3.2.5rc21', '2026-11-08T03:00:00Z'), 'draft': True},
        _release('model-hub-engine-v8.0.63-1', '2026-11-10T04:24:07Z'),
        _release('git-runtime-v2.55.0-1', '2026-11-10T05:00:00Z'),
    ]
    monkeypatch.setattr(contract, '_run', lambda *args: json.dumps([releases[:2], releases[2:]]))
    assert contract.previous_release('test/repo')['tag_name'] == 'gh-v3.2.5rc20'
    assert contract.previous_release('test/repo', release_tag='gh-v3.2.5rc25')['tag_name'] == 'gh-v3.2.5rc20'
    assert contract.previous_release('test/repo', release_tag='gh-v3.2.5rc20')['tag_name'] == 'gh-v3.2.5rc19'
    with pytest.raises(RuntimeError, match='No published predecessor'):
        contract.previous_release('test/repo', release_tag='v9.0.0')


@pytest.mark.parametrize('target', ['v3.2.13', 'gh-v3.2.13rc1'])
def test_exact_predecessor_never_uses_a_preview_or_draft(monkeypatch, target):
    stable = _release('v3.2.12', '2026-12-08T00:00:00Z', prerelease=False)
    releases = [_release('gh-v3.2.12rc8', '2026-12-07T00:00:00Z', prerelease=True),
                _release('gh-v3.2.13rc2', '2026-12-10T00:00:00Z', prerelease=True)]
    monkeypatch.setattr(contract, '_run', lambda *args: json.dumps([releases]))
    for unsuitable in (None, {**stable, 'draft': True}, {**stable, 'prerelease': True}):
        if unsuitable is not None:
            releases.append(unsuitable)
        with pytest.raises(RuntimeError, match='Required stable predecessor v3.2.12'):
            contract.previous_release('test/repo', release_tag=target)
    releases.append(stable)
    assert contract.previous_release('test/repo', release_tag=target) == stable


def test_probe_environment_has_no_caller_credentials_routing_or_real_home(tmp_path, monkeypatch):
    for key in ('GH_TOKEN', 'AVIBE_SESSION_ID', 'PYTHONPATH'):
        monkeypatch.setenv(key, 'not-inherited')
    env = contract._probe_env(tmp_path)
    assert not {'GH_TOKEN', 'AVIBE_SESSION_ID', 'PYTHONPATH'}.intersection(env)
    for key in ('HOME', 'AVIBE_HOME', 'XDG_CONFIG_HOME', 'XDG_DATA_HOME', 'XDG_STATE_HOME', 'XDG_CACHE_HOME', 'TMPDIR'):
        assert Path(env[key]).is_relative_to(tmp_path)
        assert Path(env[key]).is_dir()


def test_activation_fills_literals_independently_or_changes_none(tmp_path, monkeypatch):
    names = ('VERIFIED_PREDECESSOR_EPOCH', 'VERIFIED_COMPACT_WRITER_EPOCH', 'VERIFIED_PRE_CUT_NO_COPY_EPOCH')
    path = tmp_path / 'storage' / 'compatibility.py'
    path.parent.mkdir()
    lines = [f'{name}: int | None = 3\n' for name in names]
    path.write_text(''.join(lines) + 'other = 7\n')
    monkeypatch.setattr(contract, 'ROOT', tmp_path)
    for proofs in ((4, None, 3), (None, 3, None), (None, None, 3), (None, None, None)):
        contract.activate_build(contract.BuildCapabilities(*proofs))
        loaded = runpy.run_path(str(path))
        assert tuple(loaded[name] for name in names) == proofs and loaded['other'] == 7
    for index, line in enumerate(lines):
        for copies in (0, 2):
            malformed = ''.join(lines[:index] + [line] * copies + lines[index + 1:])
            path.write_text(malformed)
            with pytest.raises(RuntimeError, match=f'Missing/ambiguous.*{names[index]}'):
                contract.activate_build(contract.BuildCapabilities(None, None))
            assert path.read_text() == malformed


def test_projection_contract_ignores_presentation_copy_but_not_identity_or_outcome():
    step = {'id': 'tool:response:call', 'name': 'read', 'arguments': {'path': '/work/a'}, 'status': 'completed', 'text': 'read'}
    group = {'id': step['id'], 'steps': 1, 'status': 'done', 'rows': [{**step, 'kind': 'tool_call'}]}
    before = contract._projection_facts([step], {'groups': [group]}, [group], [], [])
    assert contract._projection_facts([{**step, 'text': 'Read'}], {'groups': [group]}, [group], [], []) == before
    assert contract._projection_facts([{**step, 'status': 'unknown'}], {'groups': [group]}, [group], [], []) != before
    assert contract._projection_facts([], {'groups': [group]}, [group], [], []) != before


def test_held_epoch3_fixture_cannot_certify_an_older_parent(tmp_path, monkeypatch):
    from alembic.script import ScriptDirectory
    from storage import importer, migrations
    from storage.device_migration_target import device_boundary

    assert importer.run_migrations is migrations.run_migrations
    db = tmp_path / 'state/vibe.sqlite'
    graph = ScriptDirectory.from_config(migrations.alembic_config(db))
    parent = device_boundary(graph).down_revision
    old = graph.get_revision(parent).down_revision
    migrations.run_migrations(db, revision=old)
    contract._require_position(db, old, 3)
    monkeypatch.setattr(migrations, 'run_migrations', lambda *args, **kwargs: None)
    with pytest.raises(RuntimeError, match=f'Expected fixture at {parent} epoch 3'):
        contract._probe('epoch3-prepare', tmp_path)


def test_refusal_control_cannot_activate_a_build():
    with pytest.raises(SystemExit, match='2'):
        contract.main(['--require-refusal', '--activate'])


@pytest.mark.parametrize('failure', ['head', 'pre-cut', 'compact-claim', 'trace-interrupted'])
def test_release_cannot_stamp_with_missing_proof(tmp_path, monkeypatch, failure):
    from storage import compatibility

    path = tmp_path / 'storage/compatibility.py'
    path.parent.mkdir()
    original = 'VERIFIED_PREDECESSOR_EPOCH: int | None = None\n'
    path.write_text(original)
    monkeypatch.setattr(contract, 'ROOT', tmp_path)
    monkeypatch.setattr(compatibility, 'VERIFIED_COMPACT_WRITER_EPOCH', 3 if failure == 'compact-claim' else None)
    wheel = _release('v3.2.12', '2026-12-08T00:00:00Z', prerelease=False, assets=[{'id': 1}])
    monkeypatch.setattr(contract, 'previous_release', lambda *_args, **_kw: wheel)
    monkeypatch.setattr(contract, '_stable_release', lambda *_args: wheel)
    monkeypatch.setattr(contract, '_published_wheel', lambda *_args: (tmp_path / 'wheel', wheel['assets'][0]))
    monkeypatch.setattr(contract, '_install_wheel', lambda *_args: tmp_path / 'bin/python')
    monkeypatch.setattr(contract, '_build_candidate', lambda *_args: tmp_path / 'candidate/bin/python')
    monkeypatch.setattr(contract, '_verify_pre_cut', lambda *_args: None if failure == 'pre-cut' else 3)

    def verify(*_args, **_kw):
        if failure == 'trace-interrupted':
            contract._require_copy_free_trace('123 clone(child_stack=NULL, flags=SIGCHLD) = 124\n123 +++ exited with 0 +++\n')
        return contract.BuildCapabilities(None if failure == 'head' else 4, None)

    monkeypatch.setattr(contract, 'verify_predecessor', verify)
    reason = {'head': 'Missing exact stable', 'pre-cut': 'Missing independent pre-cut',
              'compact-claim': 'enables compact writes', 'trace-interrupted': 'missing or incomplete'}
    with pytest.raises(RuntimeError, match=reason[failure]):
        contract.main(['--release-tag', 'v3.2.13', '--activate'])
    assert path.read_text() == original


def test_disabling_compact_writes_is_not_a_passing_head_refusal(tmp_path, monkeypatch):
    python = tmp_path / 'venv/bin/python'
    identity = {'version': 'fixture', 'storage': str(python.parent.parent / 'storage'), 'supported_epochs': [3]}
    monkeypatch.setattr(contract, 'run_probe', lambda *_args: identity)
    monkeypatch.setattr(contract, '_verify_migration', lambda *_args: 3)
    with pytest.raises(RuntimeError, match='unexpectedly admitted'):
        contract.verify_predecessor(python, tmp_path, expected_version='fixture', require_refusal=True)


def test_wrong_previous_binary_is_rejected_before_any_store_write(tmp_path, monkeypatch):
    monkeypatch.setattr(contract, 'run_probe', lambda *args: {'version': 'wrong', 'storage': str(tmp_path / 'storage.py')})
    with pytest.raises(RuntimeError, match='wrong predecessor'):
        contract.verify_predecessor(tmp_path / 'venv/bin/python', tmp_path, expected_version='3.2.5rc18')
    assert not (tmp_path / 'state').exists()


@pytest.mark.parametrize('failure', [None, 'unrelated', 'success', 'bytes', 'wal', 'pairing', 'state-sibling', 'empty-backup'])
def test_requires_actual_refusal_payload_and_unchanged_bytes(tmp_path, monkeypatch, failure):
    db = tmp_path / 'state/vibe.sqlite'
    db.parent.mkdir()
    db.write_bytes(b'main')
    config = tmp_path / 'config/config.json'
    config.parent.mkdir()
    config.write_bytes(b'pairing')
    payload = {'schema_version': 1, 'ok': False, 'kind': 'error', 'code': 'service_update_pending', 'execution': 'not_executed'}

    def command(args, **kwargs):
        assert args[1:] == ['task', 'list', '--global']
        if failure == 'bytes':
            db.write_bytes(b'changed main')
        if failure == 'wal':
            db.with_name('vibe.sqlite-wal').write_bytes(b'sidecar')
        if failure == 'pairing':
            config.write_bytes(b'changed pairing')
        if failure == 'state-sibling':
            db.with_name('side.sqlite3').write_bytes(b'new file')
        if failure == 'empty-backup':
            (db.parent / 'backups' / 'empty').mkdir(parents=True)
        if failure == 'unrelated':
            payload['code'] = 'service_unavailable'
        return SimpleNamespace(returncode=0 if failure == 'success' else 1, stdout='', stderr=json.dumps(payload))

    monkeypatch.setattr(contract.subprocess, 'run', command)
    if failure:
        with pytest.raises(RuntimeError, match='did not refuse|changed protected bytes'):
            contract._ordinary_command(tmp_path / 'bin/python', tmp_path, required=True)
    else:
        assert contract._ordinary_command(tmp_path / 'bin/python', tmp_path, required=True)


def test_detects_a_transient_backup_even_after_unlink():
    end = '\n123 +++ exited with 0 +++\n'
    contract._require_copy_free_trace('123 mkdir("/home/state/backups", 0700) = 0\n'
                                     '123 openat(AT_FDCWD, "/home/state/backups", O_RDONLY|O_DIRECTORY) = 5' + end)
    trace = ('123 openat(3</home/state/backups/avibe-sqlite-migration-t>, "vibe.sqlite.tmp", O_CREAT|O_RDWR, 0600) = 4\n'
             '123 unlinkat(3</home/state/backups/avibe-sqlite-migration-t>, "vibe.sqlite.tmp", 0) = 0')
    with pytest.raises(contract.DatabaseCopyObserved, match='attempted a database copy'):
        contract._require_copy_free_trace(trace + end)


@pytest.mark.parametrize('path', ['/state/vibe.sqlite.replaced', '/state/vibe.sqlite.restoring', '/tmp/shadow.sqlite3',
                                  '/state/mobile/.pair-abcdef/main.sqlite3', '/state/mobile/baseline-abcdef/main.sqlite3'])
def test_detects_renamed_or_split_syscall_copy(path):
    trace = ('12 clone(child_stack=NULL, flags=SIGCHLD) = 13\n'
             f'13 openat2(AT_FDCWD, "{path}", {{flags=O_CREAT <unfinished ...>\n'
             '12 openat(AT_FDCWD, "/safe", O_RDONLY) = 6\n'
             '13 <... openat2 resumed>|O_RDWR, mode=0600}, 24) = 3\n'
             f'13 unlink("{path}") = 0\n'
             '13 +++ exited with 0 +++\n'
             '12 +++ exited with 0 +++\n')
    with pytest.raises(contract.DatabaseCopyObserved):
        contract._require_copy_free_trace(trace, owner=12)


@pytest.mark.parametrize('trace', ['', '123 +++ killed by SIGKILL +++',
    '123 openat(AT_FDCWD, "vibe.sqlite", O_RDONLY <unfinished ...>',
    '123 clone(child_stack=NULL, flags=SIGCHLD) = 124\n123 +++ exited with 0 +++',
    '123 openat(AT_FDCWD, "trunc"..., O_RDONLY) = 1\n123 +++ exited with 0 +++'])
def test_interrupted_observation_is_not_no_copy(trace):
    with pytest.raises(RuntimeError, match='missing or incomplete|missing or truncated'):
        contract._require_copy_free_trace(trace)


@pytest.mark.parametrize('failure', [None, 'overwrite-main', 'overwrite-private', 'replace-main', 'replace-private',
                                    'unexplained-file', 'missing-journal-delete', 'extra-private', 'missing-private',
                                    'mkdir-wrong-pid', 'mkdir-service-pid', 'mkdir-wrong-error',
                                    'mkdir-after-publication', 'mkdir-outside', 'mkdir-backup', 'mkdir-wrong-target'])
def test_only_closed_projection_lifecycles_are_admitted(tmp_path, failure):
    stage = tmp_path / 'state/mobile/.pair-test'
    final = stage.with_name('baseline-test')
    role = 'private' if failure in ('overwrite-private', 'replace-private') else 'main'
    publisher = 123 if failure == 'mkdir-service-pid' else 124

    def pwrite(path, length=16, offset=0):
        return f'{publisher} pwrite64(3<{path}>, ""..., {length}, {offset}) = {length}\n'

    def create(path, size=16):
        return f'{publisher} openat(AT_FDCWD, "{path}", O_RDWR|O_CREAT|O_EXCL, 0600) = 3\n' + pwrite(path, size)

    trace = '' if publisher == 123 else '123 clone(child_stack=NULL, flags=SIGCHLD) = 124\n'
    trace += f'{publisher} mkdir("{stage}", 0700) = 0\n'
    existing = f'{publisher} mkdirat(AT_FDCWD<{tmp_path}>, "{stage}", 0700) = -1 EEXIST (File exists)\n'
    if failure == 'mkdir-wrong-pid':
        trace += existing.replace('124 ', '123 ', 1)
    elif failure == 'mkdir-wrong-error':
        trace += existing.replace('EEXIST (File exists)', 'EACCES (Permission denied)')
    elif failure != 'mkdir-after-publication':
        trace += existing
    if failure in ('mkdir-outside', 'mkdir-backup', 'mkdir-wrong-target'):
        directory, target = {
            'mkdir-outside': (tmp_path / 'elsewhere', stage.name),
            'mkdir-backup': (tmp_path / 'state/backups', 'other'),
            'mkdir-wrong-target': (stage, 'other'),
        }[failure]
        trace += f'{publisher} mkdirat(4<{directory}>, "{target}", 0700) = -1 EEXIST (File exists)\n'
    trace += create(stage / 'main.sqlite3')
    if failure != 'missing-private':
        trace += create(stage / 'private.sqlite3')
    journal = stage / 'main.sqlite3-journal'
    trace += create(journal)
    if failure != 'missing-journal-delete':
        trace += f'{publisher} unlink("{journal}") = 0\n'
    if failure and failure.startswith('overwrite-'):
        trace += pwrite(stage / (role + '.sqlite3'))
    if failure and failure.startswith('replace-'):
        trace += f'{publisher} unlink("{stage}/{role}.sqlite3") = 0\n'
        trace += create(stage / (role + '.sqlite3'))
    if failure == 'unexplained-file':
        trace += create(stage / 'other')
    trace += create(stage / 'manifest', 8)
    trace += f'{publisher} renameat2(AT_FDCWD, "{stage}", AT_FDCWD, "{final}", RENAME_NOREPLACE) = 0\n'
    if failure == 'mkdir-after-publication':
        trace += existing
    if publisher != 123:
        trace += f'{publisher} +++ exited with 0 +++\n'
    trace += '123 +++ exited with 0 +++\n'
    roles = ('main',) if failure == 'extra-private' else ('main', 'private')
    projection = {'stage': str(stage), 'published': str(final), 'manifest_bytes': 8,
                  'images': {r: {'bytes': 16} for r in roles}}
    if failure:
        with pytest.raises(contract.DatabaseCopyObserved):
            contract._require_copy_free_trace(trace, owner=123, home=tmp_path, projection=projection)
    else:
        contract._require_copy_free_trace(trace, owner=123, home=tmp_path, projection=projection)


@pytest.mark.parametrize('role,table', [('main', 'messages'), ('private', 'health_days')])
@pytest.mark.parametrize('also_has_projection', [False, True])
def test_planted_full_store_table_is_not_a_projection(tmp_path, role, table, also_has_projection):
    from scripts.sqlite_cut_release_probe import verify_projection_image
    from storage import device_evidence_slice as fmt

    directory = tmp_path / '.pair-test'
    directory.mkdir()
    image = directory / (role + '.sqlite3')
    sections = {section.name: fmt.Stream().receipt() for section in fmt.SCHEMAS[role]}
    if also_has_projection:
        with sqlite3.connect(image) as db:
            for spec in fmt.SCHEMAS[role]:
                for ddl in fmt._ddl(spec):
                    db.execute(ddl)
        verify_projection_image(image, role, sections)
    with sqlite3.connect(image) as db:
        db.execute(f'CREATE TABLE {table}(id INTEGER PRIMARY KEY, body TEXT)')
        db.execute(f'INSERT INTO {table}(body) VALUES (?)', ('unrelated full store contents',))
    with pytest.raises(ValueError, match='invalid device evidence'):
        verify_projection_image(image, role, sections)


def test_observer_failure_summary_is_closed(tmp_path):
    stage = tmp_path / 'state/mobile/.pair-sensitive-token'
    call = f'mkdirat(AT_FDCWD<{tmp_path}>, "{stage}", 0700) = -1 EACCES (sensitive payload)'
    output = contract._trace_failure_summary('987654', 'mkdirat', call, owner='123', home=tmp_path, stage=stage)
    assert json.loads(output) == {
        'syscall': 'mkdirat', 'operation': 'mkdir', 'pid_role': 'child', 'return_code': '-1 EACCES',
        'paths': [{'role': 'stage-dir', 'shape': 'state/mobile/<stage>'}],
    }
    assert str(tmp_path) not in output and 'sensitive' not in output and '987654' not in output


def test_observer_argv_does_not_qualify_as_a_service(tmp_path, monkeypatch):
    from vibe.device_cutover_processes import _tokens

    trace = tmp_path / 'trace'
    pid_path = tmp_path / 'service.pid'
    python = tmp_path / 'candidate/bin/python'
    python.parent.mkdir(parents=True)
    # Exercise only the test launcher, not the live Mac service.
    python.write_text('#!/bin/sh\n[ "$(cat \"$PROOF_PID\")" = "$$" ] || exit 1\nprintf "%s\\n" "$@"\n')
    python.chmod(0o700)
    monkeypatch.setattr(contract, '_trace_command', lambda path: ['strace', '-o', str(path)])
    command = contract._candidate_service_command(python, tmp_path, trace, pid_path)
    assert not list(_tokens(command))
    result = contract.subprocess.run(command[3:], capture_output=True, text=True, check=True,
                                     env={'PROOF_PID': str(pid_path)}, timeout=5)
    assert result.stdout.splitlines() == ['-IB', '-m', 'vibe.service_main']
    assert list(_tokens([str(python), *result.stdout.splitlines()]))


def test_absent_or_denied_trace_cannot_qualify(tmp_path, monkeypatch):
    monkeypatch.setattr(contract.shutil, 'which', lambda _name: None)
    with pytest.raises(RuntimeError, match='requires Linux with strace'):
        contract._verify_trace_observer(tmp_path)
    monkeypatch.setattr(contract, '_trace_command', lambda trace: ['strace'])

    def deny(*args, **kwargs):
        raise PermissionError('ptrace not permitted')

    monkeypatch.setattr(contract, '_run', deny)
    with pytest.raises(PermissionError, match='ptrace not permitted'):
        contract._verify_trace_observer(tmp_path)


def _source_control(monkeypatch, home, loss, *, supported=True, deferred=False):
    from storage import compatibility, importer, migrations
    from storage.db import dispose_cached_sqlite_engines

    candidate = contract.ROOT / 'bin/python'
    predecessor = home / 'fallback/bin/python'
    writer = home / 'historic-compact/bin/python'
    identity = {'version': 'source-control', 'storage': str(predecessor.parent.parent / 'storage/__init__.py'),
                'supported_epochs': [1, 2, 3, 4] if supported else [1, 2, 3]}
    used = []

    def source_probe(python, action, root, *, current=False):
        historical = python == writer
        fallback = python == predecessor
        used.append((python, action))
        if action == 'identity' and fallback:
            return identity
        if action == 'seed-phone':
            return {**identity, 'version': 'historical-control', 'storage': str(writer.parent.parent / 'storage/__init__.py')}
        if action == 'projection-sources':
            return {'version': contract._probe('identity', root)['version'], 'storage': str(contract.ROOT / 'storage/__init__.py'),
                    'sections': {'fixture': True}, 'bytes': {'main': 32 * 1024 * 1024 if root.name.endswith('-bulk') else 1}}
        if action == 'seed-bulk-history':
            return {'version': 'historical-control', 'storage': str(writer.parent.parent / 'storage/__init__.py'), 'new_messages': 1024}
        if not historical and action in ('epoch3-seed', 'projection-seed'):
            pytest.fail('only the historical writer can write compact data on the held parent')
        if fallback and action == 'epoch3-read' and loss == 'bad-output':
            return {**identity, 'verdict': 'unknown'}
        with monkeypatch.context() as env:
            for key, value in contract._probe_env(root).items():
                env.setenv(key, value)
            env.setattr(compatibility, 'VERIFIED_COMPACT_WRITER_EPOCH', 3 if historical else None)
            if fallback and not supported and action == 'open':
                env.setattr(compatibility, 'supported_reader_epochs', lambda: frozenset({1, 2, 3}))
            try:
                result = contract._probe(action, root)
            except Exception as exc:
                raise RuntimeError(f'{action} probe failed: {type(exc).__name__}: {exc}') from exc
            finally:
                importer.reset_ensured_sqlite_state()
                dispose_cached_sqlite_engines()
        db = root / 'state/vibe.sqlite'
        if python == candidate and action == 'write-head' and loss in ('cache', 'projection', 'vault', 'catalog', 'missing-catalog'):
            with sqlite3.connect(db) as conn:
                conn.execute({'cache': 'DELETE FROM session_cache_state',
                              'vault': 'DELETE FROM vault_audit_access_snapshots',
                              'catalog': "UPDATE agent_events SET content_json='{}' WHERE event_type='skill.catalog_result'",
                              'missing-catalog': 'DELETE FROM skill_catalogs',
                              'projection': "UPDATE messages SET metadata_json=json_set(metadata_json,'$.tool_projection.version',99)"
                                            " WHERE json_extract(metadata_json,'$.tool_projection.version')=1"}[loss])
        if fallback and action == 'exercise' and loss in ('replacement', 'json'):
            with sqlite3.connect(db) as conn:
                if conn.execute('SELECT version_num FROM alembic_version').fetchone() == (contract.FUTURE_REVISION,):
                    if loss == 'replacement':
                        conn.execute('UPDATE scope_settings SET reader_contract_optional=NULL')
                    else:
                        conn.execute("UPDATE runtime_records SET payload_json=json_remove(payload_json,'$.reader_contract_extra')"
                                     " WHERE record_type='active_poll'")
        if historical:
            return {**result, 'version': 'historical-control', 'storage': str(writer.parent.parent / 'storage/__init__.py')}
        return {**result, **{key: identity[key] for key in ('version', 'storage')}} if fallback else result

    def source_preparation(python, root, *, expected_position, pairing, source):
        assert python == candidate
        if not deferred:
            source_probe(candidate, 'prepare-head', root)
        contract._require_position(root / 'state/vibe.sqlite', *expected_position)
        assert source_probe(candidate, 'read-pairing', root)['pairing'] == pairing
        return {'source_bytes': source['bytes'], 'images': {}, 'max_image_bytes': 0,
                'total_image_bytes': 0, 'manifest_bytes': 0, 'retained': False}

    monkeypatch.setattr(contract, 'run_probe', source_probe)
    monkeypatch.setattr(contract, '_run_candidate_service', source_preparation)
    monkeypatch.setattr(contract, '_ordinary_command', lambda *args, **kwargs: True)
    assert migrations.alembic_dir().is_relative_to(contract.ROOT)
    return predecessor, writer, candidate, used


@pytest.mark.parametrize('loss', [None, 'replacement', 'json', 'projection', 'cache', 'vault', 'catalog', 'missing-catalog', 'bad-output'])
def test_source_fixture_exercises_probe_and_detects_reader_write_loss(tmp_path, monkeypatch, loss):
    predecessor, writer, candidate, used = _source_control(monkeypatch, tmp_path, loss)
    errors = {'replacement': 'lost new values', 'json': 'verify probe failed', 'projection': 'projection-read: projection',
              'cache': 'epoch3-read: cache', 'vault': 'epoch3-read: vault', 'catalog': 'epoch3-read: catalog',
              'missing-catalog': 'CatalogReferenceError', 'bad-output': 'Unexpected epoch3-read'}
    args = dict(expected_version='source-control', candidate=candidate, history_python=writer, strict=True)
    if loss:
        with pytest.raises((AssertionError, RuntimeError), match=errors[loss]):
            contract.verify_predecessor(predecessor, tmp_path, **args)
    else:
        assert contract.verify_predecessor(predecessor, tmp_path, **args) == (4, None, None)
        assert used.index((writer, 'epoch3-seed')) < used.index((candidate, 'prepare-head')) < used.index((candidate, 'write-head'))
        assert used.index((candidate, 'write-head')) < used.index((predecessor, 'exercise')) < used.index((candidate, 'verify'))


@pytest.mark.parametrize('strict,missing,expected', [(False, [], False), (False, ['messages'], True), (True, [], True)])
def test_tagged_release_requires_refusal_only_for_exact_promise_or_missing_schema(tmp_path, monkeypatch,
                                                                               strict, missing, expected):
    predecessor, writer, candidate, _ = _source_control(monkeypatch, tmp_path, None)
    source_probe = contract.run_probe

    def probe(python, action, home):
        result = source_probe(python, action, home)
        return {**result, 'missing': missing} if action == 'held-schema' else result

    def ordinary(python, home, *, required):
        assert python == candidate and home == tmp_path
        assert required is expected
        raise RuntimeError('ordinary requirement observed')

    monkeypatch.setattr(contract, 'run_probe', probe)
    monkeypatch.setattr(contract, '_ordinary_command', ordinary)
    with pytest.raises(RuntimeError, match='ordinary requirement observed'):
        contract.verify_predecessor(predecessor, tmp_path, expected_version='source-control',
                                    candidate=candidate, history_python=writer, strict=strict, release_mode=True)


@pytest.mark.parametrize('strict', [False, True])
def test_source_fixture_proves_trace_only_reader_refusal_is_not_a_capability_pass(tmp_path, monkeypatch, strict):
    predecessor, writer, candidate, _ = _source_control(monkeypatch, tmp_path, None, supported=False)
    args = dict(expected_version='source-control', candidate=candidate, history_python=writer, strict=strict)
    if strict:
        with pytest.raises(RuntimeError, match='cannot admit crossed candidate epoch'):
            contract.verify_predecessor(predecessor, tmp_path, **args)
    else:
        assert contract.verify_predecessor(predecessor, tmp_path, **args) == (None, None, None)


def test_source_preparation_must_reach_head_before_any_candidate_write(tmp_path, monkeypatch):
    predecessor, writer, candidate, used = _source_control(monkeypatch, tmp_path, None, deferred=True)
    with pytest.raises(RuntimeError, match='Expected fixture at'):
        contract.verify_predecessor(predecessor, tmp_path, expected_version='source-control',
                                    candidate=candidate, history_python=writer, strict=True)
    assert (candidate, 'write-head') not in used
