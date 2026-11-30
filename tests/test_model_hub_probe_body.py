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
    }]}}
    result, _ = display_body(json.dumps(body).encode(), ("literal-without-prefix",))
    assert result.body_format == "json" and not result.truncated
    parsed = json.loads(result.body)
    assert parsed["error"]["message"] == "Request not allowed"
    for private in ("opaque", "secret", "1234", "example.org", "literal-without-prefix", "sid=unknown",
                    "Basic", "private prompt", "map value", "private header"):
        assert private not in result.body


def test_plain_text_and_multibyte_limit_apply_after_redaction():
    for text, expected in [("Request not allowed", "Request not allowed"), ("denied: real-key", "[redacted]")]:
        result, _ = display_body(text.encode(), ("real-key",))
        assert (result.body, result.body_format, result.truncated) == (expected, "text", False)
    text = "你好 " * 40000
    result, _ = display_body(text.encode(), ("real-key",))
    assert result.truncated and result.body == text.encode()[:262144].decode(errors="ignore")
