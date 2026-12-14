# Antigravity CLI 1.5.30 integration

Google added ACP media in 1.5.27 and both interactive browserless login and
per-turn fork points in 1.5.28. Keep the direct backend, Avibe-owned model
selection, existing account verification, and older CLI support. Model Hub
subscription reporting and user settings are outside this change.

- [x] Verify that Avibe-generated PreToolUse rules are actually discovered in an
  additional directory. Existing tests execute the script alone and would miss
  a CLI that ignored the directory or a deny response.
- [x] Route personal sign-in to the native no-browser command on supported
  versions. Exercise both paths through AUTH-SETUP-931. The current fixture
  assumes every binary needs a browser opener shim.
- [x] Inline audio, video and PDF for capable agy processes in normal and
  steering prompts. Existing fixtures only negotiate images. Preserve local
  path fallback and the live-database guard.
- [x] Capture the ACP step on successful replies and let --fork-after-message
  select a source result with --fork-session. Keep ordinary forks bounded when
  the source advances. Old peers may silently ignore an extension, so verify
  the nested metadata with a real CLI, test downgrade and invalid-point paths,
  and never retry an invalid point as a fork of the latest conversation.

## Isolated CLI verification

On macOS with agy 1.5.30, run the Avibe adapter with a temporary home,
workspace and rules root, no access to the real keychain, and external network
blocked. Give the Gemini API key flow a dummy value and route its base URL to
a local streaming fixture. Keep the CLI's title generation separate from the
main model responses. No Google credentials or billable inference are needed.

- Personal login reached the paste-code prompt with a URL and no opener shim.
  Cancel before exchanging a code. The new subcommand rejects the ACP telemetry
  flag. Passive auth, logout, probes and execution still use ACP.
- The main model request contained audio/wav, video/mp4 and application/pdf.
  For malformed MP4 or oversized media, agy returned -32602 before inference.
- Request schedule, run_workflow, swarm (status) and invoke_subagent via model
  function calls. All four returned explicit pre-tool denial with the Harness
  guidance, then the ordinary reply completed. This verifies discovery from
  the additional directory with the production permission flags.
- Give two turns distinct markers, close the source process, then fork in a
  fresh process from the first reply. The child model input had the first
  marker and its own prompt, without the second marker. The fork extension
  needs nested objects under _meta → jetbrains → air → fork → messageId.
  A flat dotted key silently copied the tip. An unknown nested ID returned
  -32602. The adapter uses the bounded summary in that case.
