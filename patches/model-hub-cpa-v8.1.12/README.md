# Avibe-managed CPA v8.1.12

The [candidate manifest](../model-hub-engine-candidates/model-hub-engine-v8.1.12-1/model-hub-engine-manifest.json)
pins `model-hub-engine-v8.1.12-1` to `router-for-me/CLIProxyAPI` tag
`v8.1.12`, commit `1c0d1cd5fea1cb2aeda5a06358bf74ae9277a3cd`, built with
`go1.26.10` as required by upstream's `go.mod`.

## Patches in application order

Patches 1, 3, 4, 5, and 6 use the original files from
[v8.1.2](../model-hub-cpa-v8.1.2/README.md). Their detailed contracts are in
the [v8.0.63 patch set](../model-hub-cpa-v8.0.63/README.md).

1. **OpenAI-compatible native token field.** Preserve the request's token-limit
   field unless the model explicitly selects normalization. Check
   `TestNormalizeOpenAIMaxTokens` and `TestOpenAICompatExecutor_MaxTokensNormalization*`.
   Drop when upstream preserves the field through both Chat paths under the
   default configuration.
2. **OAuth callback forwarder.** Bind only to IPv4 loopback (`127.0.0.1`).
   Claude, Codex, and Antigravity must leave the OAuth session pending if the
   forwarder cannot bind so a pasted URL still completes the login. The port
   failure in the v8 Antigravity handler now leaves the PKCE session intact.
   The [engine check for AUTH-SETUP-130](../../tests/e2e/test_model_hub_engine_contract.py)
   inspects the listener address and starts a login with a busy callback port.
   Drop once upstream implements both the bind scope and the pasted-callback
   fallback for all three providers.
3. **Antigravity cold-start catalog.** Expose the static catalog until a probe
   supplies entitlement hints. Check
   `TestAntigravityModelRegistration_AsyncNonBlocking`. Drop when upstream
   registers a usable catalog before the first successful probe.
4. **Codex uTLS HTTP/2 health check.** Bound a dead connection with a PING
   deadline while allowing a quiet stream that still acknowledges PINGs.
   Check `internal/runtime/executor/helps/utls_client_health_test.go`.
   Revisit when upstream changes its post-connect timeout policy.
5. **Fallback HTTP/2 transport health check.** Apply the same PING deadline to
   the shared fallback transport. Check `internal/runtime/executor/helps/upstream_transport_test.go`.
   Revisit together with patch 4.
6. **Compatibility-provider item IDs.** Preserve long upstream IDs for
   compatible models on the Codex HTTP and WebSocket paths. Check
   `TestCodexExecutorExecuteStreamKeepsUpstreamIDsOverTheLimitForCompatModel`
   and `TestSanitizeCodexInputItemIDs*Compat*`. Drop once upstream exempts
   compatibility models from the ID limit or the upstream model rejects
   verbatim replay.
7. **Claude retry headers.** Keep retry and unified rate-limit headers from
   Claude error responses, including fast-mode decode errors. The central
   error path finds the carrier through wrappers and applies
   `FilterUpstreamHeaders` before producing the response. Trusted CPA
   cooldown replaces upstream retry timing, and direct-response primary
   headers win over overlapping additions. Retained headers use
   `*http.Header` so `statusErr` stays comparable for `errors.Is`.
   `Headers()` returns nil when no headers were retained. This folds in the
   [v8.1.7 comparability adapter](../model-hub-cpa-v8.1.7/README.md), retiring
   it as a separate patch. Drop when upstream ships equivalent behavior for
   both retry headers and error comparison.
8. **Antigravity Gemini protojson tool parameters.** Encode
   `FunctionDeclaration.parameters` and `.response` as Gemini proto Schema
   JSON, matching AGY's `custom_agent` capture on `gemini-4-neon-high`:
   uppercase `type` (`OBJECT`/`STRING`), string int64 constraints
   (`minLength: "1"`), and retained `enum`/`pattern`/`format` plus the
   numeric `minimum`/`maximum` fields. Client property names stay as sent
   (they are map keys, not proto fields). Claude VALIDATED keeps the stricter
   JSON Schema dialect. The legacy `parametersJsonSchema` carrier is renamed
   to `parameters` and encoded as proto; the snake_case
   `parameters_json_schema` and `responseJsonSchema` carriers stay JSON
   Schema. Check `TestEncodeJSONSchemaAsGeminiProtoJSONMatchesAGYFunctionParameters`,
   `TestCleanJSONSchemaForAntigravityGeminiProtoToolKeepsAGYConstraints`,
   `TestSanitizeAntigravityGeminiParametersMatchAGYProtoJSON`, and
   `TestSanitizeAntigravityClaudeParametersKeepValidatedJSONSchemaDialect`.
   Drop when upstream emits protojson Schema on Gemini Antigravity function
   declarations. This patch is not in `model-hub-engine-v8.1.12-1`; the next
   engine rebuild must apply it before the binaries change.
9. **Antigravity CLI client profile.** Add the opt-in
   `oauth.providers.antigravity.client-profile: hub|cli` setting. `cli`
   switches the inference identity from the Hub desktop app to the
   Antigravity CLI (agy) captured on `gemini-4-neon-high`:
   `antigravity/cli/<version> (aidev_client; os_type=...; arch=...;
   cl=...; auth_method=consumer)`, default `requestType: custom_agent` and a
   matching `requestId` prefix, `labels.trajectory_source:
   CORTEX_TRAJECTORY_SOURCE_CLI`, a positive signed 64-bit `sessionId`,
   retention of a caller-provided `maxOutputTokens`, and `includeThoughts`
   when a thinking level is present. `hub` stays the default. An explicit
   `antigravity/cli/...` credential `user_agent` selects the CLI profile;
   any other explicit UA keeps the Hub envelope. `loadCodeAssist` and model
   discovery stay on the Hub identity. The version/CL constants track agy
   releases. Check `TestAntigravityCLIClientProfileMatchesCLIEnvelope`,
   `TestAntigravityHubClientProfileIsUnchanged`, and
   `TestAntigravityExplicitHubUserAgentKeepsHubEnvelope`. Drop when upstream
   provides a configurable Antigravity client profile. Not in
   `model-hub-engine-v8.1.12-1`; enable with `client-profile: cli` after the
   next engine rebuild.

## Fork build for the Content Profile

`model-hub-engine-v8.1.12-2` builds from the `avibe-bot/CLIProxyAPI` release
branch commit that carries patches 8 and 9 plus the opt-in Content Profile.
Patches 1-7 above apply to that commit unchanged and remain listed in the
candidate's `build.patches`; patches 8 and 9 are part of the source and are not
applied again. The content profile stays default-off and is enabled with
`content-profile: agy` together with `client-profile: cli`.

## Native Responses candidate on the same fork

`model-hub-engine-v8.1.12-4` keeps the `-2` source commit and applies the
same first seven patches. It then applies, in order:

1. `native-responses-websocket.patch`: opt-in native Responses v1 with a
   route-bound, single-write continuation and local receipts.
2. `native-upstream-error.patch`: distinguish a provably rejected parent
   from an ambiguous write and preserve structured upstream errors.
3. `native-provider-boundary-v2.patch`: separately negotiate v2, remove
   the local `event_id` only at provider egress, and associate provider
   reads with the active turn on the physical socket. Keep v1's READY
   shape and provider-facing `event_id` unchanged.

These are build-time patches from Avibe commit `094b204a94f1d19cf55e719996387844d5682627`,
not changes to the fork. The `-4` candidate record does not change which
engine Avibe bundles or enable the native path.

The primary retry-header checks on the patched source are
`TestClaudeExecutor_ErrorCarriesRetryHeaders`,
`TestClaudeExecutorFastHTTPDecodeErrorKeepsRetryHeaders`,
`TestMissingAntigravityProjectIDError_PreservesCauseTOSViolationAndMetadata`,
`TestExecutionErrorMessageFindsUpstreamHeadersThroughWrappers`,
`TestExecutionErrorMessageFiltersUpstreamHeadersLikeSuccess`,
`TestExecutionErrorMessageKeepsCPARetryTimingForEveryConsumer`, and
`TestExecutionErrorMessageDirectResponseKeepsPrimaryHeaders`. Retain those
regression checks during qualification if future upstream changes supersede
the patch.
