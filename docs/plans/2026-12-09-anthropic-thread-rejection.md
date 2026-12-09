# Anthropic thread rejection recovery

Issue #5105. When the provider explicitly refuses message threads before output,
the Anthropic adapter sends the already authorized ordinary wire request once.
The fallback is not a new Agent run and neither reconstructs prior history nor
re-executes committed tool calls. The Hub carries a closed refusal code, not
provider prose. A failed fallback is terminal for that request.

Accepted inputs are owned by their original Turn and deduplicated by input ID.
Only untouched inputs may get a bounded recovery attempt, and only when the
failed request is known not to have executed. A Stop, uncertain execution or
partial output cannot authorize a resend. Inputs that cannot safely be sent
remain in the durable transcript.

Validation: mock upstream wire and Hub projection, exercise the real Agent
loop with a committed tool result and concurrent inputs, and preserve ordinary
thread and reset boundaries. Do not probe live credentials or Bot sessions.
