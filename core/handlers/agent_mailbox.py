"""Mailbox operations run in the authorized control worker, never on the controller loop."""

from argparse import Namespace
import re

from config.json_time import utc_now
from core import mail, mail_box
from core.caller_context import caller_context_from_env
from core.send_address import AddressError, parse_address
from core.services.sessions import require_session_turn_authority
from storage import agent_mailbox as store
from storage.agent_session_rows import reserve_write_lock
from storage.background_turn_runs import run_update_event_transaction


def execute_box(operation: str, args: Namespace, invocation) -> dict:
    result = _execute_box(operation, args, invocation)
    if operation == 'outbox.withdraw' and result.get('letter') and result['ok'] and not result['already']:
        from core.inbox_events import publish_mail_friends_updated

        publish_mail_friends_updated()  # A card that asks its user for this very letter may stand open.
    return result


def _execute_box(operation: str, args: Namespace, invocation) -> dict:
    listing = operation in ('inbox.list', 'outbox.list')
    if listing:
        valid = (vars(args).keys() == {'address', 'q', 'all'} and type(args.all) is bool
                 and (args.q is None or isinstance(args.q, str) and len(args.q) <= 4096))
    elif operation in ('inbox.read', 'inbox.fetch'):
        valid = vars(args).keys() == {'address'}
    elif operation == 'inbox.wait':
        valid = vars(args).keys() == {'address', 'after'} and (args.after is None or type(args.after) is int and 0 <= args.after < 2**63)
    else:
        valid = (operation == 'outbox.withdraw' and vars(args).keys() in ({'number'}, {'number', 'address'})
                 and type(args.number) is int and 0 < args.number < 2**63)
    if not valid:
        raise ValueError('invalid_box_arguments')
    caller = caller_context_from_env(invocation.caller_env)
    if not caller:
        return dict(ok=False, code='needs_session')
    sid = caller.session_id
    owed = []
    with run_update_event_transaction(invocation.stores.session_engine) as conn:
        if listing or operation == 'inbox.wait':
            conn.exec_driver_sql('BEGIN')  # pin authorization, address and rows to one snapshot
        else:
            reserve_write_lock(conn)
        require_session_turn_authority(conn, sid)
        now = utc_now()
        bot = mail_box.caller(conn, sid)
        address, number = getattr(args, 'address', None), None
        letters_only = bot and isinstance(address, str) and '@' in address
        if operation == 'inbox.fetch' and not bot:
            return dict(ok=False, code='no_letters')
        if operation == 'inbox.wait' and (not bot or address is not None and not letters_only):
            return dict(ok=False, code='invalid_address' if bot else 'no_letters')
        if letters_only:
            try:
                name, label, number = mail_box.parse(address, pattern=operation != 'outbox.withdraw')
                address = f'{name}@{label}'
            except mail.MailError:
                return dict(ok=False, code='invalid_address')
        elif address is not None:
            if not isinstance(address, str) or not re.fullmatch(r'[a-zA-Z0-9_.*\-/]{1,256}', address):
                return dict(ok=False, code='invalid_address')
            if operation in ('inbox.read', 'inbox.fetch') and re.fullmatch('[1-9][0-9]{0,18}', address) and int(address) < 2**63:
                number, address = int(address), None
            elif '*' not in address:
                try:
                    parsed = parse_address(address)
                except AddressError:
                    return dict(ok=False, code='invalid_address')
                number, address = parsed.answers, parsed.name
            elif '/' in address or operation == 'outbox.withdraw':
                return dict(ok=False, code='invalid_address')
            if number and operation not in ('inbox.read', 'inbox.fetch'):
                return dict(ok=False, code='invalid_address')
        if operation == 'inbox.fetch':
            if not number:
                return dict(ok=False, code='invalid_address')
            return mail_box.fetch(conn, bot, address=address, number=number, now=now)
        if operation == 'inbox.wait':
            if number:
                return dict(ok=False, code='invalid_address')
            return mail_box.arrived(conn, bot, address=address, after=args.after, now=now)
        include_letters = bot and (letters_only or address is None)
        if operation == 'outbox.withdraw':
            if number:
                return dict(ok=False, code='invalid_address')
            if include_letters:
                letter = mail_box.withdraw(conn, bot, args.number, address=address)
                if letter or letters_only:
                    return letter or dict(ok=False, code='not_yours', number=args.number)
            return store.withdraw(conn, sid, number=args.number, address=address, now=now)
        options = dict(address=address, now=now)
        budget = store.READ_BUDGET
        result = dict(ok=True, items=[], remaining=0)
        if listing:
            incoming = operation == 'inbox.list'
            options.update(incoming=incoming, q=args.q, all_rows=args.all)
            if not letters_only:
                result, _ = store.list_box(conn, sid, **options, budget=budget)
            elif incoming and (args.q or '').split():
                result['unsearched'] = 0
            elif incoming and not args.all:
                result = dict(ok=True, unread=0, senders=[], remaining=0)
            if include_letters:
                result = mail_box.add_list(conn, bot, result, number=number, owed=owed, **options)
        else:
            if not letters_only:
                messages, budget = store.read_box(conn, sid, **options, number=number, budget=budget)
                if not include_letters or (number and messages.get('code') != 'not_to_you'):
                    return messages
                if not number:
                    result = messages
            return mail_box.add_read(conn, bot, result, **options, number=number, budget=budget, sid=sid)
    if owed:
        mail_box.settle(invocation.stores.session_engine, sid, bot, owed)
    return result
