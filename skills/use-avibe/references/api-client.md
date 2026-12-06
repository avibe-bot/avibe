# API Client

## Calling the Web UI API

Mutating API calls require:

- same-origin `Origin` or `Referer` header
- CSRF cookie named `vibe_csrf_token`
- matching `X-Vibe-CSRF-Token` header

Use this local curl pattern:

```bash
BASE="http://127.0.0.1:5123"  # or ui.setup_port
COOKIE_JAR="$(mktemp)"
CSRF="$(
  curl -fsS -c "$COOKIE_JAR" "$BASE/api/csrf-token" \
    | python3 -c 'import json,sys; print(json.load(sys.stdin)["csrf_token"])'
)"

curl -fsS -b "$COOKIE_JAR" -c "$COOKIE_JAR" \
  -H "Origin: $BASE" \
  -H "X-Vibe-CSRF-Token: $CSRF" \
  -H "Content-Type: application/json" \
  -X POST "$BASE/doctor" \
  --data '{}'
```

For `DELETE`, use the same cookie jar, `Origin`, and CSRF header.

Via Avibe Cloud, these calls need an OIDC session cookie from `/auth/callback`; prefer the local loopback origin (`ui.setup_port`, default `5123`) on the host.

Do not log full request bodies when they contain tokens or secrets.

### Reusable local API helper

For multi-step maintenance, use the bundled helper at `scripts/vibe_api.py` instead of hand-writing curl commands. The helper handles CSRF, same-origin headers, cookies, JSON encoding, and readable error output.

Resolve paths relative to this skill directory. If the skill is installed at `skills/use-avibe`, run:

Usage examples:

```bash
# Resolves base from config.json; pass --base or VIBE_UI_BASE to override.
python3 skills/use-avibe/scripts/vibe_api.py GET /health
python3 skills/use-avibe/scripts/vibe_api.py GET '/api/settings?platform=slack'
python3 skills/use-avibe/scripts/vibe_api.py POST /api/doctor '{}'
python3 skills/use-avibe/scripts/vibe_api.py POST /api/config '{"show_duration":true}'
python3 skills/use-avibe/scripts/vibe_api.py DELETE '/api/users/U123?platform=slack'
```

Payload can be passed as inline JSON, as `@payload.json`, or as `-` to read JSON from stdin.

For a scope update, read the scope's `expected_agent_name`, then patch only the fields that change:

```bash
API_HELPER="skills/use-avibe/scripts/vibe_api.py"
EXPECTED="$(python3 "$API_HELPER" GET '/api/settings?platform=slack' \
  | python3 -c 'import json,sys; print(json.dumps(((json.load(sys.stdin).get("channels") or {}).get("C123") or {}).get("expected_agent_name")))')"
python3 "$API_HELPER" PATCH /api/settings/scope "{
  \"platform\": \"slack\", \"scope\": \"channel\", \"id\": \"C123\",
  \"changes\": {\"enabled\": true, \"routing\": {\"agent_name\": \"codex\", \"model\": \"gpt-5.4\", \"reasoning_effort\": \"high\"}},
  \"expected_agent_name\": $EXPECTED
}"
```
