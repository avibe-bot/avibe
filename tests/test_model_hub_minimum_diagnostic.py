"""Different traceback text is not evidence unless both original symptoms and the diagnostic match."""

import hashlib
import json
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest

from scripts import model_hub_engine_qualification as q


IDENTITY = ('minimum', '3.2.8', '71f37919f62ad76d4355ce6f226d288811a278a0b83250a9b7f9e0f3cb199d66',
            '59e96d32b9b14e70cc9c950ba05e8a33610acab349e277c094f1d0d2e6ec66d6',
            '2857ec1b4ea09deeaf91c098f97abb70901e2d0cc3b2ad4e4deb5b732e14cb43')
CHAT = 'tests.e2e.test_model_hub_google_chat::test_chat_google_text_finish_reason_and_usage'
STOP = CHAT + '[STOP-stop-stop-True]'
REFRESH = 'tests.e2e.test_model_hub_engine_contract::test_antigravity_source_refresh_right_after_engine_start'


def junit(path, case=STOP, *, status='failure', msg=None, footer=None, exc_type=None, detail=None):
    group, name = case.split('::')
    module = group.replace('.', '/') + '.py'
    message = msg or ('AssertionError: engine never reached: entitlement narrowing applied' if case == REFRESH
                      else "KeyError: 'content'")
    site = footer or f"{module}:{62 if case == REFRESH else 179}: {message.partition(':')[0]}"
    suite = ET.Element('testsuite', tests='1')
    node = ET.SubElement(suite, 'testcase', classname=group, name=name)
    if status != 'pass':
        failure = ET.SubElement(node, status, message=message)
        if exc_type is not None:
            failure.set('type', exc_type)
        failure.text = f"{path.stem} context\nE   {detail or message}\n\n{site}"
    ET.ElementTree(suite).write(path)
    return path


@pytest.mark.parametrize('case', [REFRESH, STOP, CHAT + '[MAX_TOKENS-length-length-True]',
                                   CHAT + '[SAFETY-content_filter-content_filter-True]'])
def test_differing_text_is_separately_accounted_for(tmp_path, case):
    a, b = (junit(tmp_path / f'{side}.xml', case) for side in ('base', 'head'))
    with pytest.raises(q.QualificationError):
        q.compare_released_cases(a, b)
    evidence = tmp_path / 'evidence.json'
    result = q.compare_released_cases(a, b, identity=IDENTITY, diagnostics=evidence)
    assert result == {'ignored': [case], 'fixed': [], 'diagnosed': [case]}
    row, = json.loads(evidence.read_text())
    assert row['baseline'] != row['candidate']


@pytest.mark.parametrize(('index', 'replacement'), [(0, 'current_stable'), (1, '3.2.9'), (2, 'a'*64),
                                                     (3, 'b'*64), (4, 'c'*64)])
def test_wrong_run_identity_cannot_use_the_diagnostic(tmp_path, index, replacement):
    identity = list(IDENTITY)
    identity[index] = replacement
    with pytest.raises(q.QualificationError):
        q.compare_released_cases(junit(tmp_path/'before'), junit(tmp_path/'after'), identity=tuple(identity))


@pytest.mark.parametrize('change', [dict(msg="KeyError: 'usage'"), dict(detail="KeyError: 'usage'"),
                                    dict(footer='tests/e2e/test_model_hub_google_chat.py:180: KeyError'),
                                    dict(footer='tests/e2e/test_model_hub_google_chat.py:179: ValueError'),
                                    dict(exc_type='ValueError'), dict(status='skipped'), dict(status='error')])
@pytest.mark.parametrize('side', ['before', 'after'])
def test_both_sides_must_still_show_the_original_symptom(tmp_path, change, side):
    a, b = (junit(tmp_path / s, **(change if s == side else {})) for s in ('before', 'after'))
    with pytest.raises(q.QualificationError):
        q.compare_released_cases(a, b, identity=IDENTITY)


def test_one_sided_pass_uses_existing_fix_or_regression_policy(tmp_path):
    passed, failed = junit(tmp_path/'pass', status='pass'), junit(tmp_path/'failed')
    assert q.compare_released_cases(failed, passed, identity=IDENTITY) == {'fixed': [STOP], 'ignored': []}
    with pytest.raises(q.QualificationError):
        q.compare_released_cases(passed, failed, identity=IDENTITY)


@pytest.mark.parametrize('missing', ['log', 'reviewed_head', 'date', 'equal', 'negative_controls_rejected'])
def test_incomplete_evidence_cannot_grant_exception(tmp_path, monkeypatch, missing):
    read = q._read_json

    def incomplete(path):
        record = read(path)
        if missing == 'equal':
            for entry in record['cases'].values():
                entry['equal'].remove('trace_structure')
        else:
            del record[missing]
        return record

    monkeypatch.setattr(q, '_read_json', incomplete)
    with pytest.raises(q.QualificationError):
        q.compare_released_cases(junit(tmp_path/'base'), junit(tmp_path/'head'), identity=IDENTITY)


def test_unlisted_case_cannot_supply_its_own_evidence(tmp_path, monkeypatch):
    other = CHAT + '[STOP-stop-stop-False]'
    fake = tmp_path / 'model_hub_minimum_diagnostic.json'
    record = q._read_json(q.REPO_ROOT / 'scripts' / fake.name)
    records = record['cases']
    old_id = 'tests/e2e/test_model_hub_google_chat.py::' + STOP.split('::')[1]
    new_id = 'tests/e2e/test_model_hub_google_chat.py::' + other.split('::')[1]
    # Even a matching fabricated entry in cwd (or an environment variable) is not policy.
    records[new_id] = records[old_id]
    fake.write_text(json.dumps(record))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv('MODEL_HUB_MINIMUM_DIAGNOSTIC', str(fake))
    monkeypatch.setenv('INPUT_EXEMPTIONS', str(fake))
    with pytest.raises(q.QualificationError):
        q.compare_released_cases(junit(tmp_path/'base', other), junit(tmp_path/'head', other), identity=IDENTITY)


V4_IDENTITY = ('minimum', '3.2.8', IDENTITY[2],
               'a86dbc79f277bd9a8edfe6390f7a4709c7414dea92015f28e287136a5ac31f92',
               '5b388825b55926cc8b6e4f3790d4d8392377f021b58e4643d8fce2a4ed9d2645')
V4_PROVENANCE = {'tests_commit': '643075b3fa441939e4aa476e53cff747703e22a3',
                 'tests_sha256': '125cd1db2448bc7feda5e6950ea09f818aae6ff1ab0c3d51d4ad3d2056571f5b'}
V4_CASES = sorted([REFRESH, STOP, CHAT + '[MAX_TOKENS-length-length-True]',
                   CHAT + '[SAFETY-content_filter-content_filter-True]'])


def v4_report(tmp, side, cases=V4_CASES, changes=None):
    suite = ET.Element('testsuite', tests=str(len(cases)))
    for index, case in enumerate(cases):
        part = junit(tmp / f'{side}-{index}.xml', case, **(changes or {}).get(case, {}))
        suite.append(ET.parse(part).getroot()[0])
    path = tmp / f'{side}.xml'
    ET.ElementTree(suite).write(path)
    return path


def compare_v4(a, b, *, identity=V4_IDENTITY, provenance=V4_PROVENANCE):
    return q.compare_released_cases(a, b, identity=identity, provenance=provenance)


def test_v4_only_accepts_the_four_diagnosed_cases_as_a_complete_set(tmp_path):
    a, b = (v4_report(tmp_path, side) for side in ('base', 'head'))
    assert compare_v4(a, b) == {'ignored': V4_CASES, 'fixed': [], 'diagnosed': V4_CASES}
    with pytest.raises(q.QualificationError, match='new or changed test outcome'):
        compare_v4(a, b, provenance=None)
    single_a, single_b = (junit(tmp_path / f'{side}-single.xml') for side in ('base', 'head'))
    with pytest.raises(q.QualificationError, match='new or changed test outcome'):
        compare_v4(single_a, single_b)


@pytest.mark.parametrize(('index', 'replacement'), [(0, 'current_stable'), (1, '3.2.9'), (2, 'a'*64),
                                                     (3, IDENTITY[3]), (4, IDENTITY[4])])
def test_v4_rejects_each_wrong_comparison_identity(tmp_path, index, replacement):
    a, b = (v4_report(tmp_path, side) for side in ('base', 'head'))
    identity = list(V4_IDENTITY)
    identity[index] = replacement
    with pytest.raises(q.QualificationError, match='new or changed test outcome'):
        compare_v4(a, b, identity=tuple(identity))


@pytest.mark.parametrize('key', ['tests_commit', 'tests_sha256'])
def test_v4_rejects_different_release_test_source_or_tree(tmp_path, key):
    a, b = (v4_report(tmp_path, side) for side in ('base', 'head'))
    with pytest.raises(q.QualificationError, match='new or changed test outcome'):
        compare_v4(a, b, provenance={**V4_PROVENANCE, key: '0' * len(V4_PROVENANCE[key])})


@pytest.mark.parametrize('side', ['base', 'head'])
@pytest.mark.parametrize(('case', 'change'), [
    (STOP, {'msg': "KeyError: 'usage'"}),
    (STOP, {'detail': "KeyError: 'usage'"}),
    (STOP, {'footer': 'tests/e2e/test_model_hub_google_chat.py:180: KeyError'}),
    (STOP, {'status': 'pass'}),
    (REFRESH, {'msg': 'AssertionError: engine never reached: an unrelated assertion'}),
])
def test_v4_rejects_changed_original_symptoms_on_either_side(tmp_path, side, case, change):
    a, b = (v4_report(tmp_path, label, changes={case: change} if label == side else None)
            for label in ('base', 'head'))
    with pytest.raises(q.QualificationError, match='new or changed test outcome'):
        compare_v4(a, b)


def test_v4_rejects_changed_id_even_if_both_inventories_rename_it(tmp_path):
    cases = [STOP.replace('-True]', '-False]') if case == STOP else case for case in V4_CASES]
    a, b = (v4_report(tmp_path, side, cases=cases) for side in ('base', 'head'))
    with pytest.raises(q.QualificationError, match='new or changed test outcome'):
        compare_v4(a, b)


def test_v4_does_not_accept_an_unrelated_changed_failure(tmp_path):
    other = CHAT + '[STOP-stop-stop-False]'
    a, b = (v4_report(tmp_path, side, cases=[*V4_CASES, other]) for side in ('base', 'head'))
    with pytest.raises(q.QualificationError, match='new or changed test outcome') as exc:
        compare_v4(a, b)
    assert str(exc.value) == f'new or changed test outcome: {other}'


@pytest.mark.parametrize('side', ['base', 'head'])
def test_v4_rejects_missing_case_on_one_side(tmp_path, side):
    a, b = (v4_report(tmp_path, label, cases=[c for c in V4_CASES if c != STOP or side != label])
            for label in ('base', 'head'))
    with pytest.raises(q.QualificationError, match='different comparison case inventories'):
        compare_v4(a, b)


@pytest.mark.parametrize('artifact', ['provenance.json', 'observations.json'])
@pytest.mark.parametrize('missing', [True, False])
def test_v4_requires_both_pinned_artifact_members(tmp_path, monkeypatch, artifact, missing):
    read = Path.read_bytes

    def altered(path):
        if path.parent.name == 'model_hub_minimum_diagnostic_v4' and path.name == artifact:
            if missing:
                raise FileNotFoundError(path)
            return read(path) + b' '
        return read(path)

    monkeypatch.setattr(Path, 'read_bytes', altered)
    a, b = (v4_report(tmp_path, side) for side in ('base', 'head'))
    with pytest.raises(q.QualificationError, match='new or changed test outcome'):
        compare_v4(a, b)


@pytest.mark.parametrize('control', ['changed-list', 'dropped-content', 'missing-vs-null', 'per-side', 'case'])
def test_v4_requires_recorded_controls_and_cases_even_with_a_correct_payload_digest(tmp_path, monkeypatch, control):
    path = Path(q.__file__).with_name('model_hub_minimum_diagnostic_v4') / 'observations.json'
    doc = json.loads(path.read_bytes())
    if control == 'per-side':
        doc['controls']['STOP'][1]['dropped-content'] = False
    elif control == 'case':
        del doc['cases']['STOP']
    else:
        doc['negatives_rejected'][control] = False
    payload = json.dumps(doc).encode()
    read = Path.read_bytes
    monkeypatch.setattr(Path, 'read_bytes', lambda p: payload if p == path else read(p))
    monkeypatch.setitem(q._V4_DIAGNOSTIC_FILES, path.name, hashlib.sha256(payload).hexdigest())
    a, b = (v4_report(tmp_path, side) for side in ('base', 'head'))
    with pytest.raises(q.QualificationError, match='new or changed test outcome'):
        compare_v4(a, b)
