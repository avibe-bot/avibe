"""``vibe send`` for tests that need the Run behind a message. Not in ``cli_control_support``: every test loads that one."""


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
