"""Fingerprint pytest failures without exposing exception messages in CI evidence."""

import ast
import hashlib
import json
import math
import re


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=True, sort_keys=True, allow_nan=False).encode()).hexdigest()


def _json_data(value):
    if isinstance(value, dict):
        return all(isinstance(k, str) and _json_data(v) for k, v in value.items())
    if isinstance(value, list):
        return all(_json_data(v) for v in value)
    return value is None or type(value) in (bool, int, float, str)


def _call_difference(text):
    expr = ast.parse(text.removeprefix('assert '), mode='eval').body
    if not isinstance(expr, ast.Compare) or len(expr.ops) != 1 or not isinstance(expr.ops[0], ast.Eq):
        return None
    left, right = map(ast.literal_eval, (expr.left, expr.comparators[0]))
    if not isinstance(left, dict) or not isinstance(right, dict):
        return None
    if left.keys() != {'id', 'name', 'args'} or right.keys() != {'name', 'args'}:
        return None
    # Only an extra locally generated id is noise. A wrong argument or name,
    # missing field, or different provider id is an ordinary, exact failure.
    call_id = left.pop('id')
    if (not isinstance(left['name'], str) or not isinstance(left['args'], dict)
            or not isinstance(call_id, str) or not _json_data(left) or not _json_data(right)
            or digest(left) != digest(right)
            or not re.fullmatch(re.escape(left['name']) + r'-[1-9][0-9]{18}-[1-9][0-9]*', call_id)):
        return None
    return 'extra-generated-call-id', left, right, call_id


def _sample_difference(text, assertion):
    phase, samples = ast.literal_eval(text)
    if not isinstance(phase, str) or not isinstance(samples, list) or not samples:
        return None
    if not re.fullmatch(r'assert \(\d+ > 0 and \d+ == 200\)', assertion):
        return None
    previous = -1
    for row in samples:
        if not isinstance(row, dict) or row.keys() != {'t', 'listed', 'entitled_status', 'excluded_status', 'excluded_listed'}:
            return None
        elapsed = row.pop('t')
        if (type(elapsed) not in (int, float) or not math.isfinite(elapsed) or elapsed < 0 or elapsed < previous
                or type(row['excluded_listed']) is not bool
                or any(type(row[key]) is not int for key in ('listed', 'entitled_status', 'excluded_status'))):
            return None
        previous = elapsed
    return 'sample-times', phase, samples, assertion


def failure_components(node, group):
    """Diagnostic only: never publish arbitrary text from an exception or its footer."""
    body = node.text or ''
    footer = body.rstrip().rsplit('\n', 1)[-1]
    site = re.fullmatch(r'(tests/(?:[A-Za-z_]\w*/)*test_\w+\.py):([1-9][0-9]{0,6}): \w+', footer)
    # Only reconstruct the testcase's own module; no absolute paths or exception prose.
    position = None
    if site and site[1][:-3].replace('/', '.') == group:
        position = {'line': int(site[2]), 'file': site[1]}
    return {'type': digest(node.get('type')), 'message': digest(node.get('message')),
            'body': digest(body), 'position': position}


# Both the paired capture and the released-wheel action use --basetemp. Only
# the side differs; the per-test directory (including its index) must match.
_TMP_FIXTURE = re.compile(
    r"\Atmp_path = PosixPath\('/home/runner/work/_temp/"
    r"(?:run/(?:baseline|candidate)|released/(?:baseline|run))"
    r"(?=/e2e-tmp/test_[a-z0-9_]+[0-9]'\)\n)"
)
_NESTED_FUNCTION = r'<function test_[a-z0-9_]+\.<locals>\.narrowed at '
_LOCAL_ADDRESS = re.compile(
    rf'^(?P<prefix>monkeypatch = <_pytest\.monkeypatch\.MonkeyPatch object at |func = <function _await at |'
    rf'condition = {_NESTED_FUNCTION}|args = (?P<tuple_open>\(){_NESTED_FUNCTION})'
    r'(?P<address>0x[0-9a-f]{12})(?=>(?(tuple_open),\))$)', re.MULTILINE,
)


def _exact_body(body):
    fixture = _TMP_FIXTURE.match(body)
    if not fixture or not re.search(r'\ntests/(?:\w+/)*test_\w+\.py:[1-9][0-9]*: \w+\s*\Z', body):
        return body
    # NUL cannot be literal JUnit XML text. Keep capture vs qualification roots
    # distinct and preserve whether two traceback locals reference the same object.
    start = fixture[0].rindex('/') + 1
    body = body[:start] + '\0pytest-side\0' + body[fixture.end():]
    addresses = {}

    def local(match):
        index = addresses.setdefault(match['address'], len(addresses))
        return f"{match['prefix']}\0repr-address:{index}\0"

    return _LOCAL_ADDRESS.sub(local, body)


def failure_signature(node):
    """Fingerprint a long traceback; leave unrecognized failure details exact."""
    body = node.text or ''
    if not body.strip() or len(body) > 128_000:
        return 'exact', digest([node.get('type'), node.get('message'), body])
    fallback = ('exact', digest([node.get('type'), node.get('message'), _exact_body(body)]))
    lines = body.rstrip().splitlines()
    site = re.fullmatch(r'(tests/[\w./-]+\.py:\d+): AssertionError', lines[-1])
    if not site or node.get('type') not in (None, 'AssertionError'):
        return fallback
    errors = [m[1].strip() for line in lines if (m := re.fullmatch(r'E\s+(.*)', line))]
    if not errors or not errors[0].startswith('AssertionError: '):
        return fallback
    first = errors[0].removeprefix('AssertionError: ')
    try:
        if first.startswith('assert {'):
            detail = _call_difference(first)
            if detail:
                kind, left, right, call_id = detail
                # Keep all supplemental pytest explanations; normalize only this id.
                detail = kind, left, right, [line.replace(repr(call_id), '<generated-id>') for line in errors[1:]]
        elif first.startswith('(') and len(errors) == 2:
            detail = _sample_difference(first, errors[1])
        else:
            detail = None
        if detail is not None:
            return detail[0], digest([site[0], detail])
    except (TypeError, ValueError, SyntaxError, OverflowError, RecursionError):
        pass
    return fallback
