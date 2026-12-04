"""The released wheel must not lose a passing case when only its engine changes."""

import json
import subprocess
import sys
from xml.etree import ElementTree as ET

import pytest

from scripts import model_hub_engine_qualification as q


def report(path, statuses):
    suite = ET.Element('testsuite', tests=str(len(statuses)))
    for name, status in statuses:
        case = ET.SubElement(suite, 'testcase', classname='google', name=name)
        if status:
            ET.SubElement(case, 'failure', message=status).text = 'test.py:17: ' + status
    ET.ElementTree(suite).write(path)
    return path


@pytest.mark.parametrize('same_reason', [True, False])
def test_skips_compare_the_reason_not_the_harness_location(tmp_path, same_reason):
    def skipped(side, reason):
        xml = report(tmp_path/f'{side}.xml', [('optional', None)])
        tree = ET.parse(xml)
        node = ET.SubElement(tree.find('testcase'), 'skipped', type='pytest.skip', message=reason)
        node.text = f'/{side}/harness/tests/test_optional.py:17: {reason}'
        tree.write(xml)
        return xml

    base = skipped('baseline', 'unsupported')
    head = skipped('candidate', 'unsupported' if same_reason else 'different')
    if same_reason:
        assert q.compare_released_cases(base, head) == {'ignored': [], 'fixed': []}
    else:
        with pytest.raises(q.QualificationError, match='optional'):
            q.compare_released_cases(base, head)


@pytest.mark.parametrize(('candidate', 'ignored'), [
    ([('stream', 'missing content'), ('buffered', None)], ['google::stream']),
    ([('stream', None), ('buffered', None)], []),
])
def test_identical_failure_is_reported_and_a_fix_passes(tmp_path, candidate, ignored):
    baseline = report(tmp_path/'base.xml', [('stream', 'missing content'), ('buffered', None)])
    comparison = q.compare_released_cases(baseline, report(tmp_path/'candidate.xml', candidate))
    assert comparison['ignored'] == ignored
    assert comparison['fixed'] == ([] if ignored else ['google::stream'])


@pytest.mark.parametrize('candidate', [
    [('stream', 'missing content'), ('buffered', 'new failure')],
    [('stream', 'different failure'), ('buffered', None)],
    [('stream', 'missing content')],
    [('stream', 'missing content'), ('stream', 'missing content')],
])
def test_new_changed_or_incomplete_result_is_not_ignored(tmp_path, candidate):
    baseline = report(tmp_path/'base.xml', [('stream', 'missing content'), ('buffered', None)])
    with pytest.raises(q.QualificationError):
        q.compare_released_cases(baseline, report(tmp_path/'candidate.xml', candidate))


def test_real_junit_same_line_preserves_name_args_and_status(tmp_path):
    """Two runs of identical test source. Only the simulated engine replies change."""
    tests = tmp_path / 'tests'
    tests.mkdir()
    (tests / 'test_wire.py').write_text('''\
import json
from pathlib import Path
import pytest

rows = json.loads(Path('observations.json').read_text())

@pytest.mark.parametrize('case', sorted(rows))
def test_wire(case):
    row = rows[case]
    expected = {'name': 'lookup', 'args': {'number': 17}}
    if 'phase' in row:
        samples = row['samples']
        n, status = samples[0]['listed'], samples[0]['entitled_status']
        assert n > 0 and status == 200, (row['phase'], samples)
    else:
        assert row == expected
''', encoding='utf-8')

    def run(side, rows):
        xml = tmp_path / f'{side}.xml'
        (tmp_path / 'observations.json').write_text(json.dumps(rows), encoding='utf-8')
        proc = subprocess.run([
            sys.executable, '-m', 'pytest', '--tb=long', '-o', 'verbosity_assertions=2',
            '--show-capture=no', '-p', 'no:cacheprovider', '--junitxml', str(xml), 'tests',
        ], cwd=tmp_path, env={'HOME': str(tmp_path), 'PYTEST_DISABLE_PLUGIN_AUTOLOAD': '1'},
            stdout=subprocess.DEVNULL, check=False)
        assert proc.returncode == 1
        return xml

    def rows(ns, seconds):
        call = {'name': 'lookup', 'args': {'number': 17}, 'id': f'lookup-{ns}-1'}
        sample = {'t': seconds, 'listed': 7, 'excluded_listed': True,
                  'entitled_status': 503, 'excluded_status': 403}
        return {'call': call, 'timeline': {'phase': 'start', 'samples': [sample]}}

    base = run('base', rows(1700000000000000001, 0.1))
    candidate = rows(1700000000000000002, 0.2)
    evidence = tmp_path / 'comparison.json'
    result = q.compare_released_cases(base, run('noise', candidate), diagnostics=evidence)
    assert not result['fixed'] and len(result['ignored']) == 2
    for field, value in [('name', 'lookup2'), ('args', {'number': 18}), ('id', 'provider-123')]:
        changed = {**candidate, 'call': {**candidate['call'], field: value}}
        with pytest.raises(q.QualificationError, match=r'test_wire\[call\]'):
            q.compare_released_cases(base, run('changed', changed), diagnostics=evidence)
        text = evidence.read_text()
        record = next(row for row in json.loads(text) if row['case'].endswith('[call]'))
        assert record['baseline'][-1] != record['candidate'][-1]
        assert all(raw not in text for raw in ('lookup', 'number', 'provider-123', '1700000000'))
    candidate['timeline']['samples'][0]['excluded_status'] = 404
    with pytest.raises(q.QualificationError, match=r'test_wire\[timeline\]'):
        q.compare_released_cases(base, run('status', candidate))


def test_component_diagnostics_localize_without_disclosing_failure_values(tmp_path):
    def make(side, footer):
        path = report(tmp_path/f'{side}.xml', [('private-param', 'private-message')])
        tree = ET.parse(path)
        tree.find('testcase').set('classname', 'tests.e2e.test_wire')
        failure = tree.find('.//failure')
        failure.set('type', 'private-type')
        failure.text = f'private-body-{side}\n{footer}'
        tree.write(path)
        return path

    base = make('base', 'tests/e2e/test_wire.py:123: AssertionError')
    head = make('head', '/private-path/test_wire.py:321: AssertionError')
    out = tmp_path/'details.json'
    with pytest.raises(q.QualificationError, match='new or changed test outcome'):
        q.compare_released_cases(base, head, components=out)
    text = out.read_text()
    assert 'private-' not in text
    (pair,) = json.loads(text).values()
    before, after = pair['baseline'], pair['candidate']
    assert before['position'] == {'file': 'tests/e2e/test_wire.py', 'line': 123}
    assert after['position'] is None
    assert before['type'] == after['type'] and before['message'] == after['message']
    assert before['body'] != after['body']


@pytest.mark.parametrize('change', ['line', 'exception', 'error', 'whitespace', 'truncated'])
def test_incomplete_or_changed_failure_not_normalized(tmp_path, change):
    base = report(tmp_path/'a.xml', [('wire', 'mismatch')])
    tree = ET.parse(base)
    node = tree.find('.//failure')
    node.text = 'E   AssertionError: assert {...} == {...}\n\ntests/test_wire.py:8: AssertionError'
    tree.write(base)
    if change == 'error':
        node.tag = 'error'
    else:
        node.text = {'line': node.text.replace(':8:', ':9:'),
                     'exception': node.text.replace('AssertionError', 'ValueError'),
                     'whitespace': '  ', 'truncated': node.text.replace('{...}', '{...1}') }[change]
    head = tmp_path/'b.xml'
    tree.write(head)
    with pytest.raises(q.QualificationError):
        q.compare_released_cases(base, head)
