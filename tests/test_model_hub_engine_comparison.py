"""The released wheel must not lose a passing case when only its engine changes."""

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
