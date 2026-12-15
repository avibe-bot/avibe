# Direct model settings and OpenCode 2.x forks

A V2 custom model edit saved variant names without the provider settings. A steer can
add another user message within one running turn. Cutting at the last user message
then copies unfinished work. A bound but empty source also fails native fork.

- Preserve the provider-specific variant payload on Direct saves. Leave Hub projection,
  V1 settings and existing files alone until the user edits the model.
- Freeze the cut at the first input after the last native idle marker. Cover the
  first turn and preserve imported histories lacking those markers. Use indexed
  native reads and keep the existing nonwaiting lock behavior.
- Only an unbounded fork of a verified empty V2 source may create a fresh child.
  Preserve directory, history and error checks for all other requests.

The old tests cover V1 effort values, one input per turn and populated sources.
Extend them with V2 serialization, consumed steering and the empty-source HTTP
response. Verify the upstream payload and actual child history with isolated
OpenCode 2.0.32 and a local mock, then run V1/V2 stop and live fork coverage.

Validation on macOS: all four new cases failed before the change and passed after it.
The isolated V2 HTTP, scope, fork, history and reasoning suites passed (130 tests).
Real 2.0.32 sent high in the mock relay request, created the empty child and kept
only the prior turn after a consumed steer. The dual-version Web checks passed
for Direct and Hub live forks, attachments, stop and the next turn.
