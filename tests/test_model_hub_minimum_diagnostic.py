"""Different traceback text is not evidence unless both original symptoms and the diagnostic match."""

import json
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
