"""Privacy and size contract for structured & non-JSON provider evidence."""

import json

from vibe.model_hub_runtime.probe_body import display_body


def test_nested_private_fields_and_map_keys_do_not_survive_serialization():
    body = {"error": {"message": "Request not allowed", "details": [{
        "apiKey": "opaque", "credentials": {"access_token": "secret"}, "accountId": 1234,
        "owner": "private@example.org", "custom": "literal-without-prefix",
        "cookie": "sid=unknown", "X-Request-Headers": {"Authorization": "Basic dGVzdA=="},
        "echo": {"model": "example", "messages": [{"role": "user", "content": "private prompt"}]},
        "another@example.org": "map value", "embedded": {"authorization": "private header"},
        "record": {"value": "sid=short", "header-name": "Set-Cookie"}, "pair": ["X-Forwarded-User", "short-user"],
        "headerRecord": {"name": "X-Forwarded-User", "value": "short-user"},
        "identityFields": [{"sub": "subject", "org": "tenant", "pwd": "pw", "user_ids": [4242]}],
        "extension": {"errorLocation": "first cell", "suggestion": "Choose another model"},
    }]}}
    uuid = 'abcaabcd-abba-dede-abab-abcdefabcdea'
    for name in ('Location', 'Host', 'Forwarded', 'Referer', 'Origin', 'X-Forwarded-For', 'X-Real-IP'):
        body['error']['details'].append({'name': name, 'value': 'private header value'})
    body['error']['details'].append({uuid: 'private map entry', 'context': f'refused for {uuid}'})
    result, _ = display_body(json.dumps(body).encode(), ("literal-without-prefix",))
    assert result.body_format == "json" and not result.truncated
    parsed = json.loads(result.body)
    assert parsed["error"]["message"] == "Request not allowed"
    assert parsed['error']['details'][1:-1] == ['[redacted]'] * 7
    assert uuid not in result.body and 'private map entry' not in result.body
    details = parsed["error"]["details"][0]
    assert details['record'] == details['pair'] == details['headerRecord'] == '[redacted]'
    assert details['extension'] == {"errorLocation": "first cell", "suggestion": "Choose another model"}
    for private in ("sid=short", '"subject"', '"tenant"', '"pw"', '4242', "opaque", "secret", "1234", "example.org", "literal-without-prefix", "sid=unknown",
                    "Basic", "private prompt", "map value", "private header"):
        assert private not in result.body


def test_plain_text_and_multibyte_limit_apply_after_redaction():
    for text, expected in [("Request not allowed", "Request not allowed"), ("denied: real-key", "[redacted]"),
                           ("short&#64;example.net", "[redacted]"), ("short%2540example.net", "[redacted]"),
                           ('workspace_id: team-blue', '[redacted]'), ('project id = team-blue', '[redacted]'),
                           ('<form><input type=hidden value=abcd></form>', '[redacted]')]:
        result, _ = display_body(text.encode(), ("real-key",))
        assert (result.body, result.body_format, result.truncated) == (expected, "text", False)
    text = "你好 " * 40000
    result, _ = display_body(text.encode(), ("real-key",))
    assert result.truncated and result.body == text.encode()[:262144].decode(errors="ignore")


def test_protocol_model_and_numeric_usage_preserve_nested_shapes():
    model = 'claude-3-5-sonnet-20241022'
    payload = {'model': model, 'usage': {'input_tokens_details': {'cached_tokens': 15},
                                        'output_tokens_details': {'reasoning_tokens': 3}},
               'usageMetadata': {'cachedContentTokenCount': 15}, 'extension': {'pwd': 'private'}}
    result, _ = display_body(json.dumps(payload).encode(), ('secret',), model=model)
    assert json.loads(result.body) == {**payload, 'extension': {'pwd': '[redacted]'}}
    model = 'name%40example.net'
    result, _ = display_body(json.dumps({'model': model, 'error': {'type': 'content_policy_violation',
        'code': 'invalid_encrypted_content', 'additional_troubleshooting_steps': ['Try a different model']}}).encode(), ('secret',), model=model)
    doc = json.loads(result.body)
    assert doc['model'] == '[redacted]'
    assert doc['error'] == {'type': 'content_policy_violation', 'code': 'invalid_encrypted_content',
                            'additional_troubleshooting_steps': ['Try a different model']}


def test_spooled_plain_text_is_checked_to_eof_before_returning_a_prefix(tmp_path):
    from vibe.model_hub_runtime.probe_large import diagnostic_input

    value = b'10% complete & still running. ' * 60000
    for ending, expected in [(b'', value[:262144]), (b'private@example.org', b'[redacted]')]:
        spool = tmp_path / 'body'
        spool.write_bytes(value + ending)
        with spool.open('rb') as reader:
            projected, cut = diagnostic_input(reader, spool.stat().st_size, ('secret',))
        result, _ = display_body(projected, ('secret',), shortened=cut)
        assert result.body.encode() == expected and result.truncated == (not ending)


def test_spooled_json_size_measures_public_fields_not_whitespace_or_cookie_payload(tmp_path):
    from vibe.model_hub_runtime.probe_large import diagnostic_input

    secret = ['private details ' * 100 for _ in range(1200)]
    for document, padding, shown in [
        ({'message': 'ok'}, b' ' * 1600000, {'message': 'ok'}),
        ({'cookie': secret, 'error': {'message': 'Request not allowed'}}, b'',
         {'cookie': '[redacted]', 'error': {'message': 'Request not allowed'}}),
    ]:
        spool = tmp_path / 'body'
        spool.write_bytes(padding + json.dumps(document).encode())
        with spool.open('rb') as reader:
            captured, lost = diagnostic_input(reader, spool.stat().st_size, ('fixture-key',))
        result, _ = display_body(captured, ('fixture-key',), shortened=lost)
        assert not result.truncated and json.loads(result.body) == shown
