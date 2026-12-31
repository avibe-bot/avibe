"""`vibe who ADDRESS --label / --unlabel`: the card's labels, by the same two doors as the page and with their rights."""
from __future__ import annotations

from core import contact_labels


def label(engine, address: str, give: list[str], take: list[str]) -> dict:
    from core.bots import BotError, BotService
    from storage.db import retry_sqlite_write
    from vibe.authorization import InstanceAuthorizationError, current_invocation_authority, instance_owner_context
    from vibe.mail_friends import request_friends

    asked = dict(give=give, take=take)
    try:
        contact_labels.asked(asked)
        name, at, avibe = address.rpartition("@")
        address = name + at + avibe.partition("/")[0]  # ADDRESS/NUMBER, as `vibe who` takes it.
        if at:
            context = current_invocation_authority() or instance_owner_context()
            body, status = request_friends(lambda: engine, context, "edit", dict(address=address, labels=asked))
            if status != 200:
                code = body["error"]
                if code == "invalid_request":  # Its words were read above: what is left is the number of them.
                    return dict(ok=False, code="invalid_label", error=f"One card has at most {contact_labels.MOST} labels.")
                return dict(ok=False, code="not_found" if code == "not_a_contact" else code)
            labels = body["labels"]
        else:
            with BotService() as service:
                bot = next((bot for bot in service.list_bots() if address in (bot.handle, bot.session_id)), None)
                if not bot:
                    return dict(ok=False, code="not_found")
                address, labels = bot.handle, retry_sqlite_write(lambda: service.update_bot(bot.handle, labels=asked)).labels
    except (InstanceAuthorizationError, PermissionError):  # The second: a Member who may not manage this Bot's Agent.
        return dict(ok=False, code="instance_access_forbidden")
    except BotError as exc:
        return dict(ok=False, code="invalid_label" if exc.code == "bot_labels_invalid" else exc.code, error=str(exc))
    except ValueError as exc:
        return dict(ok=False, code="invalid_label", error=str(exc))
    return dict(ok=True, address=address, labels=contact_labels.ordered(dict(labels)))
