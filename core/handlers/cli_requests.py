"""Warm execution adapter for the CLI's existing mutation semantics.

The private channel carries invocation inputs, not ambient process globals.
Only named operations are supported; this is not an arbitrary CLI/SQL endpoint.
"""
from __future__ import annotations

import argparse
import asyncio
import concurrent.futures
import functools
import logging
import math
import os
import threading
from argparse import Namespace
from dataclasses import replace
from types import SimpleNamespace
from typing import Any, Awaitable, Callable

from core.read_attribution import track_read_op
from core.caller_context import CALLER_CONTEXT_ENV_NAMES, caller_context_from_env
from core.control_requests import OPERATIONS, ControlRequest, failure, result

logger = logging.getLogger(__name__)

_AGENT_RUN_STRINGS = frozenset({
    "agent", "bot", "session_id", "fork_session", "fork_after_message", "scope_id", "project", "visibility",
    "model", "reasoning_effort", "speed", "title", "cwd", "callback_session_id", "message", "message_file",
})
_AGENT_RUN_BOOLS = frozenset({
    "queue", "fork_self", "same_scope", "callback", "no_callback", "no_reply", "close_after", "sync_run", "json",
})

#: The ``help_command`` each command's own error printer adds to an error that names none.
_HELP_COMMANDS = {
    "task.add": "vibe task add --help",
    "task.update": "vibe task update --help",
    "watch.add": "vibe watch add --help",
    "watch.update": "vibe watch update --help",
    "session.update": "vibe session update --help",
    "session.send-now": "vibe session send-now --help",
    "session.reset": "vibe session reset --help",
    "session.condense": "vibe session condense --help",
    "session.queue.remove": "vibe session queue remove --help",
}
_NON_FINITE = {"inf", "-inf", "nan"}
#: How long a CLI route check waits for Model Hub's menu before the request fails.
_HUB_MENU_READ_SECONDS = 15.0


def _agent_run_arguments(arguments: dict[str, Any]) -> Namespace:
    defaults = {**dict.fromkeys(_AGENT_RUN_STRINGS), **dict.fromkeys(_AGENT_RUN_BOOLS, False), "wait_timeout": None}
    allowed = {*defaults, "command", "agent_command", "message_input_error", "invocation_home"}
    if arguments.keys() - allowed:
        raise ValueError("Unknown Agent Run arguments")
    values = {**defaults, **arguments}
    if (
        any(values[key] is not None and not isinstance(values[key], str) for key in _AGENT_RUN_STRINGS)
        or any(type(values[key]) is not bool for key in _AGENT_RUN_BOOLS)
        or values.get("command", "agent") != "agent"
        or values.get("agent_command", "run") != "run"
    ):
        raise ValueError("Invalid Agent Run arguments")
    if values["message_file"] is not None:
        raise ValueError("Message files must be read by the invoking client")
    input_error = values.get("message_input_error")
    if input_error is not None and (
        not isinstance(input_error, dict)
        or any(not isinstance(input_error.get(key), str) for key in ("code", "error"))
        or any(input_error.get(key) is not None and not isinstance(input_error[key], str)
               for key in ("hint", "example", "help_command"))
        or (input_error.get("details") is not None and not isinstance(input_error["details"], dict))
    ):
        raise ValueError("Invalid message input error")
    wait = values["wait_timeout"]
    if wait is not None and (type(wait) not in {int, float} or not math.isfinite(wait)):
        raise ValueError("Invalid Agent Run wait timeout")
    if values.get("invocation_home") is not None and not isinstance(values["invocation_home"], str):
        raise ValueError("Invalid invocation home")
    return Namespace(**values)


@functools.lru_cache(maxsize=None)
def _command_schema(path: tuple[str, ...]) -> tuple[dict[str, str], dict[str, list], dict[str, Any]]:
    """``(command words, actions by dest, defaults)`` of one command's own parser leaf."""
    from vibe import cli

    parser = cli.build_parser()
    words: dict[str, str] = {}
    for word in path:
        subparsers = next(item for item in parser._actions if isinstance(item, argparse._SubParsersAction))
        words[subparsers.dest] = word
        parser = subparsers.choices[word]
    actions: dict[str, list] = {}
    defaults: dict[str, Any] = {}
    for action in parser._actions:
        if isinstance(action, argparse._HelpAction) or action.dest == argparse.SUPPRESS:
            continue
        actions.setdefault(action.dest, []).append(action)
        defaults.setdefault(action.dest, action.default)
    for dest, value in parser._defaults.items():
        # ``set_defaults`` landing slots: the lifted ``-- <command ...>`` tails.
        actions.setdefault(dest, [])
        defaults.setdefault(dest, value)
    return words, actions, defaults


def _is_strings(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _checked_value(dest: str, actions: list, value: Any) -> Any:
    """The parser's value for ``dest``, or ``ValueError`` when the parser could not produce it."""
    if not actions:
        if value is None or _is_strings(value):
            return value
    elif all(isinstance(action, (argparse._StoreTrueAction, argparse._StoreFalseAction)) for action in actions):
        if type(value) is bool:
            return value
    elif all(isinstance(action, argparse._StoreConstAction) for action in actions):
        if value is None or any(value == action.const for action in actions):
            return value
    elif len(actions) == 1:
        action = actions[0]
        if isinstance(action, argparse._AppendAction) and action.type is int:
            if value is None or (isinstance(value, list) and all(type(item) is int for item in value)):
                return value
        elif isinstance(action, argparse._StoreAction) and action.nargs == argparse.ZERO_OR_MORE:
            if action.type is None and _is_strings(value):
                return value
        elif isinstance(action, argparse._StoreAction) and action.nargs == argparse.REMAINDER:
            if value is None or _is_strings(value):
                return value
        elif isinstance(action, argparse._StoreAction) and action.nargs in (None, argparse.OPTIONAL):
            if value is None and getattr(action, "required", False):
                raise ValueError(f"Missing required argument: {dest}")
            if value is None and action.default is None and (action.option_strings or action.nargs == argparse.OPTIONAL):
                return value
            if action.type is None and isinstance(value, str):
                if not action.choices or value in action.choices:
                    return value
            if action.type is float:
                if isinstance(value, str) and value in _NON_FINITE:
                    return float(value)
                if type(value) in {int, float} and math.isfinite(value):
                    return value
            if action.type is int and type(value) is int:
                return value
    raise ValueError(f"Invalid argument: {dest}")


def _command_arguments(operation: str, path: tuple[str, ...], arguments: dict[str, Any]) -> Namespace:
    if operation in ('letter.send', 'letter.retract', 'mail.propose'):
        required = {'letter.send': {'address', 'message'}, 'mail.propose': {'address', 'note'}, 'letter.retract': {'address'}}
        words, files = {k: v for k, v in arguments.items() if k != 'files'}, arguments.get('files')
        more = {'subject', 'files', 'sends_as', 'folder'} if operation == 'letter.send' else set()  # But for `sends_as` an ordinary mail's.
        if (not required[operation] <= arguments.keys() <= required[operation] | more or not all(isinstance(v, str) for v in words.values())
                or files is not None and not (_is_strings(files) or isinstance(files, list) and all(isinstance(each, dict) for each in files))):
            raise ValueError('invalid_request')  # Of a letter to an Avibe each file comes with its sums: `mail_goes_up.pack` looks at them.
        return Namespace(mail_command=operation.split('.')[1] if operation != 'letter.send' else 'letter', **arguments)
    if operation == 'who.label':
        if arguments.keys() != {'address', 'give', 'take'} or not isinstance(arguments['address'], str) or not all(_is_strings(arguments[key]) for key in ('give', 'take')):
            raise ValueError('invalid_request')
        return Namespace(**arguments)
    if path[0] in ('inbox', 'outbox'):
        return Namespace(**arguments)  # exact schema checked by execute_box
    if path[0] == 'topic':
        from core.handlers.topic_directory import arguments as topic_arguments

        return topic_arguments(operation, arguments)
    if path[0] == 'room':
        # The caller already read the file. A controller never receives a path.
        required = {'command', 'room_command', 'ref'}
        required |= {'room.rewrite': {'text'}, 'room.react': {'emoji'}, 'room.strike': {'text'}, 'room.line': {'line'}}.get(operation, set())
        if (arguments.keys() != required or not all(isinstance(v, str) for v in arguments.values())
                or (arguments['command'], arguments['room_command']) != path):
            raise ValueError('invalid_request')
        return Namespace(**arguments)
    words, actions, defaults = _command_schema(path)
    extras = {"message_file_input"} if "message_file" in actions else set()
    if operation == "task.add":
        extras.add("invocation_timezone")
    if "cwd" in actions:
        extras.add("invocation_home")
    unknown = arguments.keys() - {*words, *actions, *extras}
    if unknown:
        raise ValueError(f"Unknown arguments: {', '.join(sorted(unknown))}")
    if any(arguments.get(dest, word) != word for dest, word in words.items()):
        raise ValueError("Arguments name a different command")
    values = {**words, **defaults, **{dest: arguments[dest] for dest in actions if dest in arguments}}
    # Every final value, a default included: an omitted required id is no id.
    for dest in actions:
        values[dest] = _checked_value(dest, actions[dest], values[dest])
    if "message_file_input" in extras:
        # Preparation is caller-owned and precedes service checks. A command may
        # reject before consuming it; the service must never open the caller path.
        materialized = arguments.get("message_file_input")
        needed = values["message"] is None and bool(values["message_file"])
        if needed != (materialized is not None) or (
            materialized is not None and (
                not isinstance(materialized, dict)
                or len(materialized) != 1
                or not isinstance(next(iter(materialized.values())), str)
                or next(iter(materialized)) not in {"text", "os_error", "error"}
            )
        ):
            raise ValueError("Message files must be read by the invoking client")
        values["message_file_input"] = materialized
    if "invocation_timezone" in extras:
        zone = arguments.get("invocation_timezone")
        if (not values["timezone"]) != isinstance(zone, str) or (zone is not None and not isinstance(zone, str)):
            raise ValueError("The invocation timezone must come from the invoking client")
        values["invocation_timezone"] = zone
    if "invocation_home" in extras:
        home = arguments.get("invocation_home")
        if home is not None and not isinstance(home, str):
            raise ValueError("Invalid invocation home")
        values["invocation_home"] = home
    return Namespace(**values)


def _bound_hub_agent_reader(controller, loop: asyncio.AbstractEventLoop):
    stores = _warm_stores(controller)
    stores.bind_loop(loop)
    return stores.hub_agent_reader


class WarmCliStores:
    """What a service-owned CLI command reads and writes through, never rebuilt per request.

    Definition, execution and Agent stores are the controller's own. A mutation
    publishes the in-process ``definitions.updated`` hint and the runtime-work
    lanes reconcile from these same mirrors whatever any reader's change probe
    reported, so nothing waits for a second mirror to notice. Each request
    refreshes the mirrors first, so a commit made by another process (the Web UI)
    is seen exactly as a fresh CLI process saw it. The definition projection
    reader is this channel's one addition: no controller store serves the
    public projection the CLI prints.
    """

    def __init__(self, controller: Any):
        self._controller = controller
        self._lock = threading.Lock()
        self._reader: Any = None
        self._runs_reader: Any = None
        self._mail_send_executor: concurrent.futures.ThreadPoolExecutor | None = None
        self._closed = False
        self._ensured_db_identity: tuple[Any, ...] | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

    def _ensure_sqlite_once(self) -> None:
        from config import paths
        from vibe import cli

        db_path = paths.get_sqlite_state_path()
        try:
            st = db_path.stat()
            identity: tuple[Any, ...] | None = (db_path, st.st_dev, st.st_ino)
        except OSError:
            identity = None
        if identity is not None and self._ensured_db_identity == identity:
            return
        with self._lock:
            if identity is not None and self._ensured_db_identity == identity:
                return
            cli._ensure_cli_sqlite_state()
            try:
                st = db_path.stat()
                self._ensured_db_identity = (db_path, st.st_dev, st.st_ino)
            except OSError:
                self._ensured_db_identity = None

    @property
    def task_store(self):
        store = self._controller.scheduled_task_service.store
        store.maybe_reload()
        return store

    @property
    def watch_store(self):
        store = self._controller.watch_service.store
        store.maybe_reload()
        return store

    @property
    def watch_runtime_store(self):
        return self._controller.watch_service.runtime_store

    @property
    def request_store(self):
        return self._controller.scheduled_task_service.request_store

    @property
    def agent_store(self):
        return self._controller.vibe_agent_store

    @property
    def definition_reader(self):
        from config import paths
        from vibe import cli

        db_path = paths.get_sqlite_state_path()
        with self._lock:
            if self._reader is not None and getattr(self._reader, "db_path", None) != db_path:
                old = self._reader
                self._reader = None
                try:
                    old.close()
                except Exception:
                    pass
            if self._reader is None:
                self._reader = cli._definition_reader()
            return self._reader

    @property
    def runs_reader(self):
        from config import paths
        from core.scheduled_tasks import TaskExecutionStore
        from storage.background import SQLiteBackgroundTaskStore

        db_path = paths.get_sqlite_state_path()
        service = getattr(self._controller, "scheduled_task_service", None)
        candidate = getattr(service, "request_store", None) if service is not None else None
        if isinstance(candidate, TaskExecutionStore):
            sqlite_backend = candidate.sqlite_backend
            if sqlite_backend is None or getattr(sqlite_backend, "db_path", None) == db_path:
                return candidate
        self._ensure_sqlite_once()
        with self._lock:
            if self._runs_reader is not None and getattr(self._runs_reader, "db_path", None) != db_path:
                old = self._runs_reader
                self._runs_reader = None
                try:
                    old.close()
                except Exception:
                    pass
            if self._runs_reader is None:
                self._runs_reader = SQLiteBackgroundTaskStore(db_path=db_path, read_only=True)
            return self._runs_reader

    @property
    def session_engine(self):
        from storage.db import get_cached_sqlite_engine

        self._ensure_sqlite_once()
        return get_cached_sqlite_engine()

    @property
    def read_only_session_engine(self):
        from storage.db import get_cached_sqlite_engine

        self._ensure_sqlite_once()
        return get_cached_sqlite_engine(read_only=True)

    @property
    def reply_enhancements(self) -> bool:
        return getattr(getattr(self._controller, 'config', None), 'reply_enhancements', True)

    @property
    def session_turns(self):
        return getattr(self._controller, "session_turns", None)

    @property
    def mail_exchange(self):
        work = getattr(self._controller, "mail_exchange", None)
        if work is None:
            return None
        return work if callable(getattr(work, "send", None)) else getattr(work, "service", None)

    def acquire_mail_send_executor(self) -> concurrent.futures.ThreadPoolExecutor | None:
        with self._lock:
            if self._closed:
                return None
            if self._mail_send_executor is None:
                self._mail_send_executor = concurrent.futures.ThreadPoolExecutor(
                    max_workers=4,
                    thread_name_prefix="mail-send",
                )
            return self._mail_send_executor

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        """The controller loop, which owns Model Hub's recovery state; set by each request on that loop."""
        self._loop = loop

    @property
    def hub_agent_reader(self):
        """Model Hub's Agent payload, the route menu the Web picker reads; None without a Model Hub service.

        The command's synchronous work runs off the loop, but the payload reads recovery state the loop owns,
        so the read is ``read_agent_sources`` on the loop, which offloads only the payload construction.
        """
        service = getattr(self._controller, "model_hub_service", None)
        loop = self._loop
        if service is None or loop is None:
            return None

        def read(backend: str):
            future = asyncio.run_coroutine_threadsafe(service.read_agent_sources(backend), loop)
            return future.result(timeout=_HUB_MENU_READ_SECONDS)

        return read

    def close(self) -> None:
        with self._lock:
            self._closed = True
            reader, self._reader = self._reader, None
            runs_reader, self._runs_reader = self._runs_reader, None
            mail_executor, self._mail_send_executor = self._mail_send_executor, None
            self._ensured_db_identity = None
        if mail_executor is not None:
            mail_executor.shutdown(wait=True, cancel_futures=True)
        if reader is not None:
            reader.close()
        if runs_reader is not None:
            runs_reader.close()


_STORES_LOCK = threading.Lock()


def _warm_stores(controller: Any) -> WarmCliStores:
    stores = getattr(controller, "cli_control_stores", None)
    if stores is None:
        with _STORES_LOCK:
            stores = getattr(controller, "cli_control_stores", None)
            if stores is None:
                stores = controller.cli_control_stores = WarmCliStores(controller)
    return stores


# One UI identity check at a time: a request arriving meanwhile is refused at once
# instead of queueing file-lock work behind it on the shared thread pool.
_LISTENER_CALLER_CHECK = threading.BoundedSemaphore(1)


async def _listener_caller_refusal(peer) -> str | None:
    """Admit only the kernel peer that is this home's recorded, token-backed UI process.

    The peer comes from the server's own socket, never the payload: same UID, the
    recorded PID, and that PID's live start token. Ancestry, argv, caller
    environment and the general control bearer confer nothing here.
    """
    from core.control_ipc import UnixPeerIdentity
    from vibe import runtime

    if not isinstance(peer, UnixPeerIdentity) or peer.uid != os.geteuid():
        return "caller_unverified"
    from core.runtime_work import answer_caught_cancellation, land_step

    if not _LISTENER_CALLER_CHECK.acquire(blocking=False):
        return "busy"
    started = False

    def check() -> bool:
        nonlocal started
        started = True
        try:
            return runtime.recorded_ui_matches(peer.pid)
        finally:
            _LISTENER_CALLER_CHECK.release()  # Only the thread that ran the check frees its slot.

    # The bounded check is never cancelled: a cancelled caller waits for that thread
    # to exit, so the slot can never be freed while it still reads the record.
    step, cancelled = await land_step(asyncio.to_thread(check))
    if not started:
        _LISTENER_CALLER_CHECK.release()  # The finished step never ran it: nothing else will.
    if cancelled:
        answer_caught_cancellation(step)
    error = step.exception()
    if isinstance(error, TimeoutError):
        return "busy"
    if error is not None:
        raise error
    return None if step.result() else "caller_unverified"


async def handle_control_request(
    controller: Any,
    payload: object,
    *,
    run_sync: Callable[[Callable[[], Any]], Awaitable[Any]] = asyncio.to_thread,
    device_emit=None,
    peer=None,
) -> dict[str, Any]:
    try:
        request = ControlRequest.from_payload(payload)
        if request.operation == "device.voice.listener":
            from vibe.voicebox_settings import VoiceboxError, model_or_error

            if request.expired:
                return failure("deadline_expired", "Control request expired before execution")
            # Only the recorded UI process asks; nothing is validated or scheduled before that.
            if refusal := await _listener_caller_refusal(peer):
                return failure(refusal, "Only this Avibe's settings page can start voice hardware")
            if set(request.arguments) != {"action", "model"} or request.arguments["action"] != "ensure":
                return failure("invalid_device_request", "Invalid listener request")
            try:
                model = model_or_error(request.arguments["model"])
                await controller.device_listeners.ensure_async(model)
            except VoiceboxError as error:
                return failure(error.code, "Voice hardware listener startup was not confirmed"
                               if error.code == "listener_unconfirmed" else "Voice hardware listener is not running")
            return result({"ok": True, "running": True})
        if request.operation == "device.voice":
            from core.handlers.device_voice import handle_device_voice

            return await handle_device_voice(controller, request, run_sync=run_sync, emit=device_emit, peer=peer)
        if request.operation == "vault.generate":
            from core.handlers.vault_generation import handle_generate_control_request

            return await handle_generate_control_request(request, run_sync=run_sync)
        if request.operation in {"vault.fetch", "vault.fetch.await"}:
            from core.handlers.vault_requests import handle_vault_control_request

            return await handle_vault_control_request(request, run_sync=run_sync)
        if request.operation == "show-git.refresh":
            if request.arguments:
                raise ValueError("Show Git refresh takes no arguments")
            if request.expired:
                return failure("deadline_expired", "Control request expired before execution")
            active = await controller.show_git_checkpoint_service.refresh_managed_git()
            return result({"ok": active})
        path = OPERATIONS.get(request.operation)
        if path is None:
            return failure("unsupported_operation", "This service does not support the requested operation")
        args = old_command = None
        if request.operation == "agent.run":
            from vibe.cli_agent import old_send

            if sent := old_send(request.arguments, request.caller_env):  # From here on it is a ``vibe send``, by its one road.
                request, old_command = replace(request, operation="message.send", arguments=sent), f"vibe send {sent['address']}"
        if request.operation == "message.send":
            from core.send_address import send_arguments

            address, arguments = send_arguments(request.arguments)
            args = _agent_run_arguments(arguments)
            args.send_address = address
            args.later = request.arguments.get('later', False)
            args.old_command = old_command
        elif request.operation == "agent.run":
            arguments = dict(request.arguments)
            if 'speech_call' in arguments:
                token = arguments.pop('speech_call')
                if not isinstance(token, str) or not 0 < len(token) <= 8192:
                    raise ValueError('Invalid Agent Run arguments')
            args = _agent_run_arguments(arguments)
            args.no_reply = False  # Whoever is brought in answers with a letter: the option does nothing here, and its note says so.
    except ValueError as exc:
        return failure("invalid_control_request", str(exc))
    if request.expired:
        return failure("deadline_expired", "Control request expired before execution")
    if args is not None:
        response = await _agent_run(controller, request, args, run_sync)
    else:
        response = await _command(controller, request, path, run_sync)
    text = request.arguments.get(_TEXT_OF.get(request.operation))
    if response["exit_code"] == 0 and isinstance(text, str) and "#<top" in text:
        response["payload"]["put_away"] = await _put_away(controller, request, text, run_sync)
    return response


#: Commands whose words may link to a topic, and the argument that holds the words.
_TEXT_OF = {"message.send": "message", "room.rewrite": "text", "topic.new": "message"}


async def _put_away(controller, request, text, run_sync) -> list:
    """What the sender should know of the topics it named. The words are sent: nothing here may say otherwise."""
    from storage.topic_list import named_put_away
    from vibe import cli
    from vibe.authorization import instance_owner_context

    caller = caller_context_from_env(request.caller_env)

    def look():
        with _warm_stores(controller).session_engine.connect() as conn:
            return named_put_away(conn, cli._cli_invocation_authority(request.caller_env) or instance_owner_context(),
                                  caller.session_id if caller else None, text)

    try:
        return await run_sync(look)
    except Exception:
        logger.warning("Could not look up the topics a message names", exc_info=True)
        return []


async def _command(controller, request: ControlRequest, path, run_sync) -> dict[str, Any]:
    help_command = _HELP_COMMANDS.get(request.operation)
    loop = asyncio.get_running_loop()

    # Argument decoding (the parser, its import), admission, store work and its
    # first effects all run off the loop. The second deadline check is inside the
    # worker, after any executor queue wait. An operation that still has to wait
    # on other work hands back a continuation rather than holding this worker.
    def start():
        if request.expired:
            return failure("deadline_expired", "Control request expired before execution"), None
        try:
            args = _command_arguments(request.operation, path, request.arguments)
        except ValueError as exc:
            if path[0] == 'room':
                return result({'ok': False, 'changed': False, 'code': 'invalid_request'}, execution='not_executed'), None
            return failure("invalid_control_request", str(exc)), None
        from vibe import cli
        from vibe.authorization import invocation_authority

        try:
            authority = cli._cli_invocation_authority(request.caller_env)
            with invocation_authority(authority):
                try:
                    cli._require_command_path_admission(path)
                    if request.operation in ("letter.send", "letter.retract", "mail.propose", "mail.log", "mail.purge"):
                        from core.mail_box import history_manager, manager
                        from vibe.authorization import InstanceAuthorizationError
                        try:
                            if request.operation in ("mail.log", "mail.purge"):
                                history_manager()
                            else:
                                manager()
                        except InstanceAuthorizationError as exc:
                            raise cli.TaskCliError(str(exc), code=exc.code) from exc
                except cli.TaskCliError as exc:
                    return result(cli._task_error_payload(exc), execution="not_executed"), None
                if request.expired:
                    return failure("deadline_expired", "Control request expired before execution"), None
                stores = _warm_stores(controller)
                stores.bind_loop(loop)
                invocation = cli._ServiceInvocation(
                    caller_env=request.caller_env,
                    cwd=request.cwd,
                    stores=stores,
                    home=getattr(args, "invocation_home", None),
                )
                if path[0] in ('inbox', 'outbox'):
                    from core.handlers.agent_mailbox import execute_box

                    return result(execute_box(request.operation, args, invocation)), None
                if path[0] == 'topic':
                    from core.handlers.topic_directory import topic_operation

                    return result(topic_operation(request.operation, args, invocation)), None
                outcome = cli._SERVICE_COMMANDS[request.operation](args, invocation)
                if callable(outcome):
                    return None, (authority, outcome)
                return result(outcome), None
        except Exception as exc:
            return result(_error_payload(cli, request, exc, help_command)), None

    response, pending = await run_sync(start)
    if pending is None:
        return response
    from vibe import cli
    from vibe.authorization import invocation_authority

    authority, finish = pending
    with invocation_authority(authority):
        try:
            return result(await finish())
        except Exception as exc:
            return result(await asyncio.to_thread(_error_payload, cli, request, exc, help_command))


def _error_payload(cli, request: ControlRequest, exc: Exception, help_command) -> dict[str, Any]:
    """The command's own error payload; an unexpected failure also keeps its traceback.

    The direct command let some of these escape as a traceback. The caller now
    gets the generic structured error, and the service log keeps the traceback,
    naming only the operation: arguments can carry message text.
    """
    payload = cli._task_error_payload(exc, help_command=help_command)
    if payload.get("code") == "task_command_failed":
        logger.error("CLI control operation %s failed unexpectedly", request.operation, exc_info=exc)
    return payload


def _wakes_itself(args, request: ControlRequest) -> bool:
    """An old ``agent run --session-id`` with its own id has always waked the Session that gave it. ``vibe send`` to that id can
    be a word to the user."""
    from core.caller_context import caller_context_from_env

    caller = caller_context_from_env(request.caller_env)
    return bool(args.old_command and caller and request.arguments["address"].partition("/")[0] == caller.session_id)


async def _agent_run(controller, request: ControlRequest, args, run_sync) -> dict[str, Any]:
    from core.speech_route import OUTWARD, carry

    loop = asyncio.get_running_loop()
    # Admission, file access, configuration and SQLite all run off the loop. The
    # second deadline check is inside the worker, after any executor queue wait.
    @track_read_op("cli_admit")
    def enqueue():
        from core.send_address import SendConfirmationLost
        from vibe import cli
        from vibe.authorization import invocation_authority
        from vibe.cli_agent import old_form

        if request.expired:
            return failure("deadline_expired", "Control request expired before execution")
        try:
            authority = cli._cli_invocation_authority(request.caller_env)
            with invocation_authority(authority):
                try:
                    cli._require_command_path_admission(OPERATIONS[request.operation])
                except cli.TaskCliError as exc:
                    return result(cli._task_error_payload(exc), execution="not_executed")
                if request.expired:
                    return failure("deadline_expired", "Control request expired before execution")
                if request.operation == 'message.send':
                    from core.speech_route import send_room
                    try:
                        room = None if _wakes_itself(args, request) else send_room(controller, request)
                    except Exception:
                        # A commit may already have landed. Never serialize SQL parameters or tool text.
                        return failure('execution_unknown', 'execution_unknown', execution='execution_unknown')
                    if room is None and request.arguments.get('todo'):
                        room = {'ok': False, 'code': 'todo_elsewhere'}  # A letter is on nobody's list.
                    if room is not None:
                        return room if OUTWARD in room else result(room)
                elif line := old_form(args, request.caller_env):
                    # A command from before an update can still be running against this service.
                    return failure("old_form", line)
                from storage.agent_messages import speech_call

                token = speech_call.set(request.arguments.get('speech_call'))
                try:
                    return result(cli._enqueue_agent_run(
                        args, caller_env=request.caller_env, invocation_cwd=request.cwd,
                        agent_store=controller.vibe_agent_store, request_store=controller.scheduled_task_service.request_store,
                        hub_agent_reader=_bound_hub_agent_reader(controller, loop),
                    ))
                finally:
                    speech_call.reset(token)
        except SendConfirmationLost:
            return failure("execution_unknown", "Agent Run may have been enqueued; its result could not be confirmed",
                           execution="execution_unknown")
        except Exception as exc:
            return result(cli._task_error_payload(exc, help_command="vibe agent run --help"))

    answer = await run_sync(enqueue)
    # A word for a chat app is committed by now, and is sent from here: no worker waits for the app.
    return result(await carry(controller, answer)) if OUTWARD in answer else answer


FAST_CLI_VERSION = 1
FAST_CLI_MAX_ARGV = 128
FAST_CLI_ALLOWED_PATHS: frozenset[tuple[str, ...]] = frozenset(
    {
        ("who",),
        ("watch", "list"),
        ("task", "list"),
        ("runs", "list"),
        ("session", "list"),
    }
)
_FAST_CLI_PAYLOAD_FIELDS = frozenset(
    {
        "version",
        "argv",
        "caller_env",
        "avibe_home",
        "stdout_encoding",
        "stderr_encoding",
        "terminal_columns",
    }
)
_FAST_CLI_TWO_TOKEN_COMMANDS = frozenset(
    {
        ("watch", "list"),
        ("task", "list"),
        ("runs", "list"),
        ("session", "list"),
    }
)
_FAST_CLI_PARSER_LOCK = threading.Lock()
_FAST_CLI_PARSER: Any = None


def _fast_cli_parser():
    global _FAST_CLI_PARSER
    parser = _FAST_CLI_PARSER
    if parser is not None:
        return parser
    with _FAST_CLI_PARSER_LOCK:
        if _FAST_CLI_PARSER is None:
            from vibe import cli

            _FAST_CLI_PARSER = cli.build_parser()
        return _FAST_CLI_PARSER


def is_allowed_fast_cli_argv(argv: list[str]) -> bool:
    """Strict pre-parse allowlist for warm read-only CLI dispatch."""
    if not argv:
        return False
    if argv in (["--help"], ["-h"]):
        return True
    first = argv[0]
    if first == "who":
        expect_value = False
        for token in argv[1:]:
            if expect_value:
                expect_value = False
                continue
            if token in {"--bot", "--session-id", "--q"}:
                expect_value = True
                continue
            if token.startswith(("--bot=", "--session-id=", "--q=")):
                continue
            if token in {"--", "set", "add", "remove", "-h", "--help"} or token.startswith(("--label", "--unlabel")):
                return False
        return True
    return len(argv) >= 2 and (first, argv[1]) in _FAST_CLI_TWO_TOKEN_COMMANDS


def _validate_fast_cli_payload(payload: object) -> tuple[list[str], dict[str, str], str, str, str, int | None]:
    if not isinstance(payload, dict):
        raise ValueError("Payload must be a JSON object")
    if payload.keys() - _FAST_CLI_PAYLOAD_FIELDS:
        raise ValueError("Unknown fields in fast CLI request")
    if type(payload.get("version")) is not int or payload["version"] != FAST_CLI_VERSION:
        raise ValueError("Unsupported fast CLI protocol version")
    argv = payload.get("argv")
    if (
        not isinstance(argv, list)
        or not (1 <= len(argv) <= FAST_CLI_MAX_ARGV)
        or any(not isinstance(item, str) for item in argv)
    ):
        raise ValueError("Invalid argv")
    caller_env = payload.get("caller_env")
    if (
        not isinstance(caller_env, dict)
        or any(key not in CALLER_CONTEXT_ENV_NAMES or not isinstance(value, str) for key, value in caller_env.items())
    ):
        raise ValueError("Invalid caller_env")
    avibe_home = payload.get("avibe_home")
    if not isinstance(avibe_home, str) or not avibe_home.strip():
        raise ValueError("Missing avibe_home")
    stdout_encoding = payload.get("stdout_encoding", "utf-8")
    stderr_encoding = payload.get("stderr_encoding", "utf-8")
    if (
        not isinstance(stdout_encoding, str)
        or not (1 <= len(stdout_encoding) <= 64)
        or not isinstance(stderr_encoding, str)
        or not (1 <= len(stderr_encoding) <= 64)
    ):
        raise ValueError("Invalid stream encoding")
    terminal_columns = payload.get("terminal_columns")
    if terminal_columns is not None and (
        type(terminal_columns) is not int or not (1 <= terminal_columns <= 10000)
    ):
        raise ValueError("Invalid terminal_columns")
    return argv, caller_env, avibe_home, stdout_encoding, stderr_encoding, terminal_columns


async def handle_fast_cli_dispatch(
    controller: Any,
    payload: object,
    *,
    run_sync: Callable[[Callable[[], Any]], Awaitable[Any]] = asyncio.to_thread,
    server_home: str | None = None,
) -> tuple[int, dict[str, Any]]:
    """Run one strictly allowlisted read-only CLI command inside the warm daemon."""
    from config import paths

    try:
        argv, caller_env, avibe_home, stdout_encoding, stderr_encoding, terminal_columns = (
            _validate_fast_cli_payload(payload)
        )
    except ValueError as exc:
        return 400, {"ok": False, "code": "invalid_request", "error": str(exc)}

    if not is_allowed_fast_cli_argv(argv):
        return 400, {
            "ok": False,
            "code": "command_not_allowed",
            "error": "Command is not allowlisted for fast CLI dispatch",
        }

    resolved_server_home = (
        server_home
        if server_home is not None
        else os.path.realpath(os.path.expanduser(os.fspath(paths.get_vibe_remote_dir())))
    )
    client_home = os.path.realpath(os.path.expanduser(avibe_home))
    if client_home != resolved_server_home:
        return 409, {
            "ok": False,
            "code": "home_mismatch",
            "fallback": True,
            "error": "Caller AVIBE_HOME does not match running Avibe service",
        }

    def execute() -> tuple[int, dict[str, Any]]:
        from storage.migrations import ServiceUpdatePending
        from vibe import cli
        from vibe.authorization import invocation_authority

        out_stream = SimpleNamespace(encoding=stdout_encoding)
        err_stream = SimpleNamespace(encoding=stderr_encoding)

        def ok_text(text: str) -> tuple[int, dict[str, Any]]:
            return 200, {"version": FAST_CLI_VERSION, "exit_code": 0, "stdout": text, "stderr": ""}

        def ok_json(data: dict[str, Any]) -> tuple[int, dict[str, Any]]:
            return ok_text(cli._json_text(data, stream=out_stream) + "\n")

        def err_response(exc: Exception, *, help_command: str | None = None) -> tuple[int, dict[str, Any]]:
            err_text = cli._json_text(cli._task_error_payload(exc, help_command=help_command), stream=err_stream) + "\n"
            return 200, {"version": FAST_CLI_VERSION, "exit_code": 1, "stdout": "", "stderr": err_text}

        parser = _fast_cli_parser()
        with cli._capture_parser_io(
            stderr_encoding=stderr_encoding,
            terminal_columns=terminal_columns,
            caller_env=caller_env,
        ) as (out_buf, err_buf):
            try:
                args = parser.parse_args(argv)
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else (1 if exc.code else 0)
                return 200, {
                    "version": FAST_CLI_VERSION,
                    "exit_code": code,
                    "stdout": out_buf.getvalue(),
                    "stderr": err_buf.getvalue(),
                }

        path, subcommand_missing = cli._dispatch_path(parser, args)
        if (
            path not in FAST_CLI_ALLOWED_PATHS
            or (subcommand_missing and path != ("who",))
            or (path == ("who",) and (getattr(args, "who_command", None) is not None or args.label or args.unlabel))
        ):
            return 400, {
                "ok": False,
                "code": "command_not_allowed",
                "error": "Command is not allowlisted for fast CLI dispatch",
            }

        authority = cli._cli_invocation_authority(caller_env)
        with invocation_authority(authority):
            try:
                cli._require_command_path_admission(path)
            except cli.TaskCliError as exc:
                return err_response(exc)

            stores = _warm_stores(controller)
            try:
                if path == ("who",):
                    try:
                        is_json, data = cli._who_read_result(
                            args,
                            caller_env=caller_env,
                            engine=stores.read_only_session_engine,
                        )
                    except Exception as exc:
                        if sentence := cli._who_not_found(exc, args):
                            return 200, {"version": FAST_CLI_VERSION, "exit_code": 1, "stdout": "", "stderr": f"{sentence}\n"}
                        return err_response(exc, help_command="vibe who --help")
                    return ok_json(data) if is_json else ok_text(f"{data}\n")

                if path == ("watch", "list"):
                    try:
                        page_request = cli._page_request_from_args(args, help_command="vibe watch list --help")
                        scope = cli._resolve_session_list_scope(
                            args,
                            help_command="vibe watch list --help",
                            caller_env=caller_env,
                        )
                    except cli.TaskCliError as exc:
                        return err_response(exc, help_command="vibe watch list --help")
                    data = cli._watch_list_payload(
                        scope=scope,
                        include_finished=getattr(args, "include_finished", False),
                        query=getattr(args, "query", None),
                        page_request=page_request,
                        reader=stores.definition_reader,
                    )
                    return ok_json(data)

                if path == ("task", "list"):
                    try:
                        page_request = cli._page_request_from_args(args, help_command="vibe task list --help")
                        scope = cli._resolve_session_list_scope(
                            args,
                            help_command="vibe task list --help",
                            caller_env=caller_env,
                        )
                    except cli.TaskCliError as exc:
                        return err_response(exc, help_command="vibe task list --help")
                    data = cli._task_list_payload(
                        scope=scope,
                        include_finished=getattr(args, "include_finished", False),
                        query=getattr(args, "query", None),
                        page_request=page_request,
                        reader=stores.definition_reader,
                    )
                    return ok_json(data)

                if path == ("runs", "list"):
                    try:
                        data = cli._runs_list_payload(
                            args,
                            caller_env=caller_env,
                            request_store=stores.runs_reader,
                        )
                    except Exception as exc:
                        return err_response(exc, help_command="vibe runs list --help")
                    return ok_json(data)

                if path == ("session", "list"):
                    try:
                        data = cli._session_list_payload(
                            args,
                            caller_env=caller_env,
                            engine=stores.read_only_session_engine,
                        )
                    except Exception as exc:
                        return err_response(exc, help_command="vibe session list --help")
                    return ok_json(data)
            except ServiceUpdatePending as exc:
                return err_response(exc)

        return 400, {
            "ok": False,
            "code": "command_not_allowed",
            "error": "Command is not allowlisted for fast CLI dispatch",
        }

    return await run_sync(execute)
