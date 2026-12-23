"""Static parser copy, shared with the Session digest service without loading the agent."""

REFRESH_HELP = {
    'refresh.help.command': "Ask a Vibey Session to write a digest of its own work: one read-only model call on its cached context that adds nothing to the Session. One digest per Session within a cooling-down period the owner sets; needs the owner's experimental setting session-whiteboard.",
    'refresh.help.short': 'Have a Session write a digest of its own work',
    'refresh.help.session_id': 'Session to digest (default: this Session)',
    'refresh.help.wait': 'Wait for the digest to finish and print it; without it the command returns once the digest has started',
    'refresh.help.json': 'Print the result as JSON',
}
