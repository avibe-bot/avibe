"""Resolve a command's reader and selected producer inside its registry snapshot."""
from datetime import datetime, timezone
import json
import time

from core.handlers.device_schedule import acting_subject
from core.mobile_health_contract import MobileError, text
from storage import device_health_source as sources, sender_identity


def require_reader(ctx):
    if not ctx.authority.has_role('member'):
        raise MobileError('health_read_forbidden', 403)


def label(reg, owner, account, caller):
    identifier = 'hp_' + sources.fingerprint(owner.instance, owner.subject, account)[:24]
    names = sender_identity.resolve_sender_labels(reg, [account], instance_id=owner.instance)
    return {'id': identifier, 'name': names.get(account) or identifier, 'self': caller == account}


def connected(reg, owner, caller, *, legacy=None):
    sources.admit(reg, owner)
    now = time.time()
    accounts = {owner.subject}
    for key, raw in sources.publications(reg):
        try:
            slot = json.loads(raw)
            if slot['kind'] == 'grant':
                g = sources.published_grant(slot)
                if sources.grant_owner(g) == owner and key in (sources.grant_key(g), sources._slot_key(owner)):
                    accounts.add(g.account)
        except (ValueError, TypeError, KeyError, RecursionError):
            continue
    result = {}
    for account in sorted(accounts):
        if sources.fenced(reg, owner, account):
            continue
        src = sources.current(reg, owner, now, account)
        if src.grant:
            phone = src.link['display_name'] or 'iPhone'
            last = datetime.fromtimestamp(src.link['last_seen'], timezone.utc).isoformat()
        elif account == owner.subject and legacy is not None:
            phone, last = legacy['name'], legacy['last_seen']
        else:
            continue
        result[account] = {**label(reg, owner, account, caller), 'phone': phone, 'last_contact_at': last}
    return result


def resolve(reg, owner, ctx, selector, *, refresh=False, legacy=None):
    caller = acting_subject(ctx.authority, owner)
    if selector is None:
        return caller
    query = text(selector, limit=320).strip().casefold()
    people = connected(reg, owner, caller, legacy=legacy)
    matches = [account for account, person in people.items() if person['id'] == query]
    if not matches:
        matches = [account for account, person in people.items() if person['name'].casefold() == query]
    if not matches:
        raise MobileError('health_person_not_found', 404)
    if len(matches) != 1:
        raise MobileError('health_person_ambiguous', 409, details={'candidates': [people[a] for a in matches]})
    account, = matches
    if refresh and account != caller:
        raise MobileError('health_refresh_self_only', 403, details={'person': people[account]})
    return account
