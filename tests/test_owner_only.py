"""A 管理者 does what the Owner does. What is the Owner's alone stands in ``vibe.authorization.OWNER_ONLY``, and only there.

An address or a command that nobody classified asks for the Owner, so that nothing opens by mistake. Then this is red:
either somebody who manages the instance may do it, or it is a new matter for that list, which is the owner's word.
"""
import re

from vibe import ui_server
from vibe.authorization import _OWNER_ONLY_HTTP, OWNER_ONLY, http_authorization_policy
from vibe.cli import _CLI_COMMAND_FLOORS

#: Not opened yet, though no matter of the Owner's. It only gets shorter.
WAITING = {
    r"\w+ /api/mail/.+": (("mail", "log"), ("mail", "purge"), ("who", "add"), ("who", "remove")),
    r"\w+ /api/sessions/[^/]+/(restore-points|context-rewrite)(/.+)?": (),
    r"\w+ /api/settings/experimental/.+": (),
    r"\w+ /api/mcp(/.+)?": (("mcp",), ("mcp-add",), ("mcp-discover",)),
    r"POST /api/(slack|discord|lark|telegram)/(auth_test|temp_ws/\w+)|POST /api/wechat/.+|GET /api/platforms/connected-accounts": (),
    r"\w+ /api/(agent-onboarding|settings/assistants/.+|dependencies/model-hub-engine/.+)": (
        ("debug", "request", "preview"), ("model-requests", "list"), ("model-requests", "show"), ("model-requests", "export")),
    r"POST /api/remote-access/direct/.+": tuple(
        ("remote", "direct", *step) for step in (("on",), ("off",), ("relay", "public-trial"), ("install",))),
}


def owners_addresses():
    for route in ui_server.app.routes:
        raw = getattr(route, "path", None) or ""
        if raw.startswith("/api/"):
            path = re.sub(r"\{[^}]+\}", "example", raw.replace("{backend}", "assistant-0123456789abcdef"))
            for method in set(getattr(route, "methods", None) or ()) - {"HEAD", "OPTIONS"}:
                if http_authorization_policy(method, path).minimum_role == "owner":
                    yield f"{method} {path}"


def test_an_address_asks_for_the_owner_only_for_what_is_his():
    asked = set(owners_addresses())
    stray = {one for one in asked if not _OWNER_ONLY_HTTP.fullmatch(one)}
    assert not {one for one in stray if not any(re.fullmatch(wait, one) for wait in WAITING)}
    assert not [wait for wait in WAITING if not any(re.fullmatch(wait, one) for one in stray)]
    # Each matter of the list has something behind it, or it is a name and no rule.
    assert not [matter for matter, (requests, _) in OWNER_ONLY.items() if not any(re.fullmatch(requests, one) for one in asked)]


def test_a_command_asks_for_the_owner_only_for_what_is_his():
    asked = {command for command, floor in _CLI_COMMAND_FLOORS.items() if floor == "owner"}
    his = {command for _, commands in OWNER_ONLY.values() for command in commands}
    assert his <= asked and asked - his == {command for commands in WAITING.values() for command in commands}
