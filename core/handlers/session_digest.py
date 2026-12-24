from __future__ import annotations

import asyncio

from core.handlers.request_preview import require_preview_owner
from storage import session_digest as store
from vibe.authorization import InstanceAuthorizationError


async def handle(controller, data: dict) -> dict:
    try:
        await asyncio.to_thread(require_preview_owner, data.get('authority'))
    except InstanceAuthorizationError:
        return {'ok': False, 'code': 'not_owner'}
    backend = getattr(getattr(controller, 'agent_service', None), 'agents', {}).get('vibey')
    if not backend:
        return {'ok': False, 'code': 'unavailable'}

    def update():
        with backend._engine.begin() as conn:
            conn.exec_driver_sql('BEGIN IMMEDIATE')
            return store.update_settings(conn, data.get('settings'))

    try:
        return await asyncio.to_thread(update)
    except ValueError:
        return {'ok': False, 'code': 'invalid_payload'}
