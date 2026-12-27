"""What ``in_process_cli_control`` lends its stand-in controller.

A test that needs a particular store (a file-backed one, or a stub) or a live
Session owner sets it here, usually with ``patch.object(lent, "task_store", store)``.
``None`` builds the store a real controller owns.
"""

from types import SimpleNamespace

lent = SimpleNamespace(
    task_store=None,
    watch_store=None,
    watch_runtime_store=None,
    session_turns=None,
    model_hub_service=None,
    mail_exchange=None,
)


def send_existing(address, message, *, queue=False, no_reply=False) -> int:
    """What ``vibe send`` asks the service, with its answer as JSON: where a test needs the Run behind a message."""
    import json
    import sys

    from core.control_requests import new_request
    from vibe import internal_client

    request = new_request("message.send", {"address": address, "message": message, "queue": queue, "no_reply": no_reply})
    response = internal_client.control_request_sync(request.to_payload())
    print(json.dumps(response["payload"], ensure_ascii=False), file=sys.stderr if response["exit_code"] else sys.stdout)
    return response["exit_code"]
