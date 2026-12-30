"""One piece of a message, spoken, for the page that reads it aloud (``core/read_aloud.py``)."""

from __future__ import annotations

import asyncio
import base64
from datetime import datetime, timezone
import logging

from vibe.ui_compat import Response, g, jsonify, request

logger = logging.getLogger(__name__)

#: The provider refuses a piece now and then when many ask in the same second; a moment later it does not.
_AGAIN_AFTER_SECONDS = 1.0


def _next_month(now: datetime) -> str:
    """The month's limit is counted in UTC, so it begins anew on the first of the next one there."""
    return f"{now.year + now.month // 12:04}-{now.month % 12 + 1:02}-01"


async def message_aloud(session_id: str, message_id: str):
    """``{"piece": n}`` answers the n-th piece as a WAV; ``X-Aloud-Pieces`` says how many there are.

    Whoever may write in this chat may ask, and only for what a partner said in it: the page names the message, the words
    are taken from it here. Asked again on every piece, since a right can end while a long message is being read.
    """
    from core import reactions, read_aloud
    from core.handlers.device_voice import VoiceUpstreamFailure, cloud_audio
    from core.services import settings as settings_service
    from vibe import ui_server

    body = request.json
    number = body.get("piece") if isinstance(body, dict) else None
    if type(number) is not int or number < 0:
        return ui_server._coded_error_response("invalid_piece", "piece is a number from 0.", 400)
    context = getattr(g, "authorization_context", None)
    language, user_key = ui_server._request_ui_language(), ui_server._voice_consent_user_key()

    def look():
        config = settings_service.load_config()
        if not read_aloud.offers(config.remote_access.vibe_cloud.instance_id):
            return "voice_unavailable", 503
        with ui_server._projects_engine().connect() as conn:
            conn.exec_driver_sql("BEGIN")
            row = reactions.target(conn, session_id, message_id)
            if not ui_server._session_can_chat(conn, context, session_id):
                return "session_send_forbidden", 403
            if not row or row["author"] != "agent":
                return "not_found", 404
            words = read_aloud.words_of(conn, row["content_text"] or "", authorization_context=context, language=language)
            voice = read_aloud.voice_in_room(conn, session_id)
        if ui_server._voice_consent_for(user_key, about="read_aloud") != "granted":
            return "read_aloud_consent_required", 403
        return config, read_aloud.pieces(words), voice

    found = await asyncio.to_thread(look)
    if len(found) == 2:
        code, status = found
        return ui_server._coded_error_response(code, code, status)
    config, pieces, voice = found
    if not pieces:
        return ui_server._coded_error_response("nothing_to_read", "Nothing in this message can be spoken.", 422)
    if number >= len(pieces):
        return ui_server._coded_error_response("not_found", "The message has no such piece.", 404)

    async def speak():
        return await cloud_audio(config, "speech", pieces[number], voice=voice, use=read_aloud.SPEECH_USE)

    try:
        try:
            spoken = await speak()
        except VoiceUpstreamFailure as failure:
            if failure.detail != 502:
                raise
            await asyncio.sleep(_AGAIN_AFTER_SECONDS)
            spoken = await speak()
    except VoiceUpstreamFailure as failure:
        if failure.detail == 429:
            return ui_server._coded_error_response("voice_used_up", "This month's reading aloud is used up.", 429,
                                                   again_on=_next_month(datetime.now(timezone.utc)))
        logger.info("Reading aloud: no sound for piece %d of %d (%s)", number + 1, len(pieces), failure.detail)
        return ui_server._coded_error_response("voice_failed", "The piece could not be spoken.", 502)
    except ValueError as error:
        logger.info("Reading aloud: no sound for piece %d of %d (%s)", number + 1, len(pieces), error)
        return ui_server._coded_error_response("voice_failed", "The piece could not be spoken.", 502)
    return Response(base64.b64decode(spoken["audio"]), mimetype="audio/wav",
                    headers={"X-Aloud-Pieces": str(len(pieces)), "Cache-Control": "no-store"})


def register_read_aloud_routes(app) -> None:
    app.route("/api/sessions/<session_id>/messages/<message_id>/aloud", methods=["POST"])(message_aloud)
