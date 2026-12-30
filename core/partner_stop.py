"""Who asked a partner to stop from a chat app, in the log.

Not in ``core/auth.py``: the log's redaction takes ``[auth.py:80]`` for a secret and strikes out the line behind it (#6991).
"""

import logging


def log_partner_stop(platform: str, is_dm: bool, outcome: str) -> None:
    logging.getLogger(__name__).info(
        "IM partner Stop platform=%s room=%s allowed=%s outcome=%s",
        platform, "direct" if is_dm else "group", outcome != "denied", outcome,
    )
