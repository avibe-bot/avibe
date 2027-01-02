"""One piece of a message, spoken, for the page that reads it aloud (``core/read_aloud.py``)."""

from __future__ import annotations

import asyncio
import base64
from datetime import datetime, timezone
import logging

from starlette.responses import StreamingResponse

from core import speech_stream
from core.async_timeouts import timeout
from core.cloud_line import CloudLine
from vibe.i18n import t
from vibe.ui_compat import Response, g, jsonify, request

logger = logging.getLogger(__name__)

#: The provider refuses a piece now and then when many ask in the same second; a moment later it does not.
_AGAIN_AFTER_SECONDS = 1.0
#: How long somebody who pressed waits for the first sound before he is told that it does not come. The way out of his home may
#: be dead, and nothing else would say so for a minute. Later pieces have no such end: what sounds goes on when the way is back.
_FIRST_SOUND_SECONDS = 8.0


async def _unless_gone(work):
    """What ``work`` answers, or nothing more of it once the page has hung up: after a stop nobody pays, here or at
    avibe.bot. It waits for the message that says so; ``Request.is_disconnected`` never sees it behind our middleware."""
    page = request._request

    async def hung_up():
        while (await page.receive())["type"] != "http.disconnect":
            pass

    answer, gone = asyncio.create_task(work), asyncio.create_task(hung_up())
    try:
        await asyncio.wait({answer, gone}, return_when=asyncio.FIRST_COMPLETED)
        return answer.result() if answer.done() else Response(status=499)
    finally:
        await _end(answer, gone)


async def _end(*tasks) -> None:
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


async def _events(mp3: bytes | None, sounds: asyncio.Queue, work: asyncio.Task):
    """The first sound and what comes after it, until ``work`` is through."""
    seq = total = 0
    while mp3 is not None:
        yield speech_stream.sound(seq, mp3)
        seq, total = seq + 1, total + len(mp3)
        mp3 = await sounds.get()
    if failure := work.exception():
        logger.info("Reading aloud: a piece broke off after %d sounds (%s)", seq, getattr(failure, "detail", failure))
    yield speech_stream.event("abort", code="upstream_error") if failure else speech_stream.event("done", total_bytes=total)


class _Sounding(StreamingResponse):
    """What ``work`` makes, as it comes. A page that hangs up ends this, and it ``work``: here and not in ``_events``, which
    a page that hangs up while a sound is on its way leaves standing where it is."""

    def __init__(self, first: bytes, sounds: asyncio.Queue, work: asyncio.Task, headers: dict[str, str]):
        super().__init__(_events(first, sounds, work), media_type=speech_stream.MEDIA_TYPE, headers=headers)
        self._work = work

    async def __call__(self, scope, receive, send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            await _end(self._work)


def _next_month(now: datetime) -> str:
    """The month's limit is counted in UTC, so it begins anew on the first of the next one there."""
    return f"{now.year + now.month // 12:04}-{now.month % 12 + 1:02}-01"


async def message_aloud(session_id: str, message_id: str):
    return await _unless_gone(_message_aloud(session_id, message_id))


async def _message_aloud(session_id: str, message_id: str):
    """``{"piece": n}`` answers the n-th piece, spoken; ``X-Aloud-Pieces`` says how many there are.

    As MP3 where avibe.bot can give it, for every browser: it is less than half the size, and Apple's Lockdown Mode plays no WAV.
    A page that can play a piece while it is being made says ``"stream": true`` with it and gets events
    (``core.speech_stream``), unless avibe.bot has it only in one piece: the answer's type says which.

    ``{"soon": true}`` instead: he may press in a moment. It opens the line to avibe.bot and sends nothing over it.

    Whoever may write in this chat may ask, and only for what a partner said in it: the page names the message, the words
    are taken from it here. Asked again on every piece, since a right can end while a long message is being read.
    """
    from core import reactions, read_aloud
    from core.audio_asr import AudioAsrService
    from core.handlers.device_voice import VoiceUpstreamFailure, cloud_audio
    from core.services import settings as settings_service
    from vibe import ui_server

    context = getattr(g, "authorization_context", None)
    language = ui_server._request_ui_language()

    def refuse(code: str, status: int, **more):
        return ui_server._coded_error_response(code, t(f"readAloud.{code}", language), status, **more)

    body = request.json
    soon = isinstance(body, dict) and body.get("soon") is True
    number = 0 if soon else body.get("piece") if isinstance(body, dict) else None
    if type(number) is not int or number < 0:
        return refuse("invalid_piece", 400)
    streamed = body.get("stream") is True

    def look():
        config = settings_service.load_config()
        if not read_aloud.offers(config):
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
        if ui_server._voice_consent_for(ui_server._voice_consent_user_key()) != "granted":
            return "voice_consent_required", 403
        return config, read_aloud.pieces(words, streamed=streamed), voice

    found = await asyncio.to_thread(look)
    if len(found) == 2:
        return refuse(*found)
    config, pieces, voice = found
    if not pieces:
        return refuse("nothing_to_read", 422)
    if number >= len(pieces):
        return refuse("not_found", 404)
    line = ui_server.app.cloud_line
    if soon:
        if runtime := await AudioAsrService(config).runtime_config(require_asr=False):
            await line.open(runtime.base_url)
        return Response(status=204)

    # What sounds, as it comes, and nothing more once all of it is through.
    sounds: asyncio.Queue[bytes | None] = asyncio.Queue()
    begun = False

    def on_sound(mp3: bytes) -> None:
        nonlocal begun
        begun = True
        sounds.put_nowait(mp3)

    async def speak(again: bool = True):
        try:
            async with line.use() as lines:
                return await cloud_audio(config, "speech", pieces[number], voice=voice, use=read_aloud.SPEECH_USE, mp3=True,
                                         on_sound=on_sound if streamed else None, lines=lines)
        except VoiceUpstreamFailure as failure:
            # What has begun to sound is paid for: only another tap asks for it again.
            if failure.detail != 502 or not again or begun:
                raise
        await asyncio.sleep(_AGAIN_AFTER_SECONDS)
        return await speak(again=False)

    headers = {"X-Aloud-Pieces": str(len(pieces)), "Cache-Control": "no-store"}
    work = asyncio.create_task(speak())
    work.add_done_callback(lambda _: sounds.put_nowait(None))
    try:
        async with timeout(_FIRST_SOUND_SECONDS if number == 0 else None):
            first = await sounds.get()
        if first is not None:
            answer, work = _Sounding(first, sounds, work, headers), None
            return answer
        spoken = work.result()
    except asyncio.TimeoutError:
        await _end(work)
        work = None
        line.distrust()
        logger.info("Reading aloud: no sound for piece 1 of %d within %.0f s", len(pieces), _FIRST_SOUND_SECONDS)
        return refuse("voice_failed", 502)
    except VoiceUpstreamFailure as failure:
        if failure.detail == 429:
            return refuse("voice_used_up", 429, again_on=_next_month(datetime.now(timezone.utc)))
        logger.info("Reading aloud: no sound for piece %d of %d (%s)", number + 1, len(pieces), failure.detail)
        return refuse("voice_failed", 502)
    except ValueError as error:
        logger.info("Reading aloud: no sound for piece %d of %d (%s)", number + 1, len(pieces), error)
        return refuse("voice_failed", 502)
    finally:
        if work:
            await _end(work)
    return Response(base64.b64decode(spoken["audio"]), mimetype=spoken.get("type", "audio/wav"), headers=headers)


def register_read_aloud_routes(app) -> None:
    app.cloud_line = CloudLine()
    app.add_event_handler("shutdown", app.cloud_line.close)
    app.route("/api/sessions/<session_id>/messages/<message_id>/aloud", methods=["POST"])(message_aloud)
