"""The controller owns both settings changes and the mirror's disabled cache."""
from __future__ import annotations

import asyncio

from core.handlers.request_preview import require_preview_owner
from storage import message_revisions
from storage.db import get_cached_sqlite_engine
from vibe.authorization import InstanceAuthorizationError


async def settings_request(data: dict) -> dict:
    def update():
        require_preview_owner(data.get('authority'))
        with get_cached_sqlite_engine().begin() as conn:
            conn.exec_driver_sql('BEGIN IMMEDIATE')
            return message_revisions.update_settings(conn, data.get('settings'))

    try:
        return await asyncio.to_thread(update)
    except InstanceAuthorizationError:
        return {'ok': False, 'code': 'not_owner'}
    except ValueError:
        return {'ok': False, 'code': 'invalid_payload'}
