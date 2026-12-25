"""Mailbox operations run in the authorized control worker, never on the controller loop."""

from argparse import Namespace
import re

from config.json_time import utc_now
from core.caller_context import caller_context_from_env
from core.send_address import AddressError, parse_address
from core.services.sessions import require_session_turn_authority
from storage import agent_mailbox as store
from storage.agent_session_rows import reserve_write_lock
from storage.background_turn_runs import run_update_event_transaction


def execute_box(operation: str, args: Namespace, invocation) -> dict:
    listing = operation in ('inbox.list', 'outbox.list')
    if listing:
        valid = (vars(args).keys() == {'address', 'q', 'all'} and type(args.all) is bool
                 and (args.q is None or isinstance(args.q, str) and len(args.q) <= 4096))
    elif operation == 'inbox.read':
        valid = vars(args).keys() == {'address'}
    else:
        valid = (operation == 'outbox.withdraw' and vars(args).keys() in ({'number'}, {'number', 'address'})
                 and type(args.number) is int and 0 < args.number < 2**63)
    if not valid:
        raise ValueError('invalid_box_arguments')
    caller = caller_context_from_env(invocation.caller_env)
    if not caller:
        return dict(ok=False, code='needs_session')
    sid = caller.session_id
    with run_update_event_transaction(invocation.stores.session_engine) as conn:
        if listing:
            conn.exec_driver_sql('BEGIN')  # pin authorization, address and rows to one snapshot
        else:
            reserve_write_lock(conn)
        require_session_turn_authority(conn, sid)
        now = utc_now()
        address, number = getattr(args, 'address', None), None
        if address is not None:
            if not isinstance(address, str) or not re.fullmatch(r'[a-zA-Z0-9_.*\-/]{1,256}', address):
                return dict(ok=False, code='invalid_address')
            if operation == 'inbox.read' and re.fullmatch('[1-9][0-9]{0,18}', address) and int(address) < 2**63:
                number, address = int(address), None
            elif '*' not in address:
                try:
                    parsed = parse_address(address)
                except AddressError:
                    return dict(ok=False, code='invalid_address')
                number, address = parsed.answers, parsed.name
            elif '/' in address or operation == 'outbox.withdraw':
                return dict(ok=False, code='invalid_address')
            if number and operation != 'inbox.read':
                return dict(ok=False, code='invalid_address')
        if operation == 'outbox.withdraw':
            return store.withdraw(conn, sid, number=args.number, address=address, now=now)
        if not listing:
            result, _ = store.read_box(conn, sid, address=address, number=number, now=now, budget=store.READ_BUDGET)
        else:
            result, _ = store.list_box(conn, sid, incoming=operation == 'inbox.list', address=address,
                                       q=args.q, all_rows=args.all, now=now, budget=store.READ_BUDGET)
        return result
