"""Versioned requests over Avibe's existing private control channel.

Caller fields preserve CLI behavior; they are not an identity/security boundary.
A deadline bounds admission, not an already-started operation. No request is
replayed and there is deliberately no new durable operation-id protocol.
"""
from __future__ import annotations

import math
import os
import time
from dataclasses import dataclass
from typing import Any, Mapping

from core.caller_context import CALLER_CONTEXT_ENV_NAMES

VERSION = 1
ADMISSION_SECONDS = 30.0

#: The finite set of named operations, each the CLI command whose existing
#: semantics it executes. The service checks arguments against that command's
#: own parser leaf; no other command, path or query is reachable.
OPERATIONS: dict[str, tuple[str, ...]] = {
    "bot.speaking": ("bot", "speaking"),
    "agent.run": ("agent", "run"),
    "message.send": ("send",),
    "letter.send": ("mail", "send"),  # Letters retain the owner floor, not send's member floor.
    "letter.retract": ("who", "remove"),
    "mail.propose": ("who", "add"),
    "inbox.list": ("inbox",),
    "inbox.read": ("inbox",),
    "outbox.list": ("outbox",),
    "outbox.withdraw": ("outbox",),
    "room.rewrite": ("room", "rewrite"),
    "room.withdraw": ("room", "withdraw"),
    **{f"topic.{verb}": ("topic", verb) for verb in ("list", "show", "new", "send", "rename", "archive", "unarchive", "read")},
    "mail.addresses": ("mail", "addresses"),
    "mail.send": ("mail", "send"),
    "mail.list": ("mail", "list"),
    "mail.read": ("mail", "read"),
    "mail.reply": ("mail", "reply"),
    "mail.log": ("mail", "log"),
    "mail.purge": ("mail", "purge"),
    "task.add": ("task", "add"),
    "task.update": ("task", "update"),
    "task.pause": ("task", "pause"),
    "task.resume": ("task", "resume"),
    "task.remove": ("task", "remove"),
    "task.run": ("task", "run"),
    "watch.add": ("watch", "add"),
    "watch.update": ("watch", "update"),
    "watch.pause": ("watch", "pause"),
    "watch.resume": ("watch", "resume"),
    "watch.remove": ("watch", "remove"),
    "session.update": ("session", "update"),
    "session.send-now": ("session", "send-now"),
    "session.reset": ("session", "reset"),
    "session.queue.remove": ("session", "queue", "remove"),
    "runs.cancel": ("runs", "cancel"),
}

#: The live Session owner's bound, the transport bound its HTTP adapter had.
LIVE_OWNER_SECONDS = 30.0
#: How long an admitted operation may wait on other work before it answers.
#: ``None`` is a wait only the service can bound: Watch startup confirmation
#: computes its bound from the recovering waiters in state the client cannot read.
OPERATION_WAIT_SECONDS: dict[str, float | None] = {
    "watch.add": None,
    "runs.cancel": LIVE_OWNER_SECONDS,
    "session.send-now": LIVE_OWNER_SECONDS,
    "session.reset": LIVE_OWNER_SECONDS,
    "mail.send": 90.0,
    "letter.send": 90.0,
    "mail.reply": 90.0,
}
#: Response allowance for an admitted operation's own store work.
EXECUTION_SECONDS = 30.0


@dataclass(frozen=True)
class ControlRequest:
    operation: str
    arguments: dict[str, Any]
    caller_env: dict[str, str]
    cwd: str
    deadline: float

    def to_payload(self) -> dict[str, Any]:
        return {"version": VERSION, **vars(self)}

    @classmethod
    def from_payload(cls, payload: object) -> ControlRequest:
        if not isinstance(payload, dict) or type(payload.get("version")) is not int or payload["version"] != VERSION:
            raise ValueError("Unsupported control request version")
        operation = payload.get("operation")
        arguments = payload.get("arguments")
        caller_env = payload.get("caller_env")
        cwd = payload.get("cwd")
        deadline = payload.get("deadline")
        if (
            not isinstance(operation, str)
            or not isinstance(arguments, dict)
            or not isinstance(caller_env, dict)
            or any(k not in CALLER_CONTEXT_ENV_NAMES or not isinstance(v, str) for k, v in caller_env.items())
            or not isinstance(cwd, str)
            or (cwd != "" and not os.path.isabs(cwd))
            or isinstance(deadline, bool)
            or not isinstance(deadline, (int, float))
            or not math.isfinite(deadline)
        ):
            raise ValueError("Invalid control request")
        return cls(operation, arguments, caller_env, cwd, float(deadline))

    @property
    def expired(self) -> bool:
        return time.time() >= self.deadline


def new_request(operation: str, arguments: Mapping[str, Any]) -> ControlRequest:
    try:
        cwd = os.getcwd()
    except OSError:
        # Existing/forked Sessions do not need the caller cwd. Preserve that
        # behavior after a shell's worktree is removed; only a consumer that
        # actually needs this directory refuses the empty unavailable marker.
        cwd = ""
    return ControlRequest(
        operation=operation,
        arguments=dict(arguments),
        caller_env={key: os.environ[key] for key in CALLER_CONTEXT_ENV_NAMES if key in os.environ},
        cwd=cwd,
        deadline=time.time() + ADMISSION_SECONDS,
    )


def result(payload: dict[str, Any], *, execution: str = "completed") -> dict[str, Any]:
    return {"version": VERSION, "execution": execution, "exit_code": 0 if payload.get("ok") else 1, "payload": payload}


def failure(code: str, message: str, *, execution: str = "not_executed") -> dict[str, Any]:
    hint = (
        "The operation was not executed. Start Avibe explicitly, or update an older running service, before trying again."
        if code == "service_unavailable"
        else "Do not retry blindly; inspect the resulting state before submitting new work."
        if execution == "execution_unknown"
        else "The operation was not executed."
    )
    return result(
        {"schema_version": 1, "ok": False, "kind": "error", "code": code,
         "error": message, "execution": execution, "hint": hint},
        execution=execution,
    )


def validate_result(value: object) -> dict[str, Any]:
    if (
        not isinstance(value, dict)
        or type(value.get("version")) is not int
        or value["version"] != VERSION
        or value.get("execution") not in {"completed", "not_executed", "execution_unknown"}
        or type(value.get("exit_code")) is not int
        or value["exit_code"] not in {0, 1}
        or not isinstance(value.get("payload"), dict)
        or type(value["payload"].get("ok")) is not bool
        or (value["exit_code"] == 0) != value["payload"]["ok"]
    ):
        raise ValueError("Invalid control response; execution is unknown")
    return value


def validate_vault_result(value: object, operation: str) -> dict[str, Any]:
    """Validate continuation before a client can consume an approval or egress."""
    response = validate_result(value)
    payload = response["payload"]
    approval = response.get("approval")
    valid = False
    if payload.get("kind") == "error" and payload["ok"] is False:
        valid = "approval" not in response or (
            operation == "vault.fetch" and response["execution"] == "not_executed"
            and payload.get("code") == "approval_required" and isinstance(approval, dict)
            and all(isinstance(approval.get(key), str) and approval[key] for key in ("auth", "request_id"))
            and ("provision_request_id" not in approval or (
                isinstance(approval["provision_request_id"], str) and bool(approval["provision_request_id"])
            ))
            and ("supports_prior_approval_request_id" not in approval or (
                type(approval["supports_prior_approval_request_id"]) is bool
            ))
            and type(approval.get("timeout")) in {int, float}
            and math.isfinite(approval["timeout"]) and approval["timeout"] > 0
        )
    elif operation == "vault.generate" and payload.get("kind") == "vault_secret":
        valid = (
            response["execution"] == "completed" and payload["ok"] is True and "approval" not in response
            and isinstance(payload.get("secret"), dict) and isinstance(payload.get("generated"), dict)
        )
    elif operation == "vault.fetch" and payload.get("kind") == "vault_fetch":
        valid = (
            response["execution"] == "completed" and "approval" not in response
            and isinstance(payload.get("body"), str) and type(payload.get("status")) is int
            and payload["ok"] == (200 <= payload["status"] <= 299)
        )
    elif operation == "vault.fetch.await" and payload.get("kind") == "vault_fetch_approved":
        valid = response["execution"] == "not_executed" and payload["ok"] is True and "approval" not in response
    if not valid:
        raise ValueError("Invalid Vault response; execution/continuation ownership is unknown")
    return response
