"""Agent-facing texts for partners running under the ``speaks_by_send`` mark.

Every word an Agent reads under the mark lives here, numbered by its row in the
Piece D wording audit table, so post-probe wording changes are one edit and one
prompt digest. When the mark is off, none of these texts are rendered.
"""

from __future__ import annotations

#: Row 11 — ``[Harness: ...]`` label for a CLI-dispatched input that has no address to answer.
T11_CLI_INPUT_HEADER = "message {number} from the CLI. It has no address, so it cannot be answered."
T11_CLI_UNNUMBERED_HEADER = "agent run {run_id} from the CLI. It has no address, so it cannot be answered."
T11_CLI_UNNUMBERED_BARE = "agent run from the CLI. It has no address, so it cannot be answered."

#: Row 12 — report hint on an Agent-dispatched input under the mark.
T12_REPORT_HINT = (
    "Write back with `vibe send {target}` when the work is done, when you need a decision, "
    "or when a problem changes the plan; not for progress."
)


def cli_input_source(*, number: int | None = None, run_id: str = "") -> str:
    """Render Row 11 (CLI input label inside ``[Harness: ...]``) under the mark."""
    if type(number) is int and number > 0:
        return T11_CLI_INPUT_HEADER.format(number=number)
    clean_run_id = str(run_id or "").strip()
    if clean_run_id:
        return T11_CLI_UNNUMBERED_HEADER.format(run_id=clean_run_id)
    return T11_CLI_UNNUMBERED_BARE


def report_hint(target: str) -> str:
    """Render Row 12 (Agent-dispatched report hint) under the mark."""
    return T12_REPORT_HINT.format(target=str(target or "").strip())
