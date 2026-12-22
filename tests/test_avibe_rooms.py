import hashlib
import json
import zlib

import httpx
from sqlalchemy import select

from core import internal_server
from core.agent_core.cancel import CancelToken
from core.agent_core.messages import ToolCallBlock
from core.agent_core.tools.base import CallInstance, ToolContext
from modules.agents.vibey.reply import ReplyTool
from storage import payload_blobs
from storage.agent_transcript import SQLiteTranscriptStore
from storage.models import messages, payload_blobs as blobs
from tests.agent_core.fakes import assistant
from vibe.authorization import instance_owner_context

OWNER = instance_owner_context()
SID = "ses_main"
NOW = "2026-01-01T00:00:00Z"


async def wake(app, question):
    transport = httpx.ASGITransport(app=internal_server.create_app(app))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post("/internal/dispatch_async", json={**question["dispatch"], "text": "wrong"})
        assert response.status_code == 202, response.text


async def reply(db, room, body="yes", *, turn=None, blob=False, **kwargs):
    args = {"room": room, "text": body, **kwargs}
    block = ToolCallBlock("same", "reply", args)
    entry = await SQLiteTranscriptStore(db).append_response(
        SID, assistant("not for the room", calls=(block,)), final=False, turn_id=turn)
    instance = CallInstance(SID, entry.row_id, entry.context_seq, block.id)
    ctx = ToolContext(SID, block.id, instance, ".", {}, CancelToken())
    tool = ReplyTool(None, db, SID, lambda: True)
    result = await tool.execute(args, ctx)
    assert not result.details and (await tool.execute(args, ctx)) == result
    if blob:
        with db.begin() as conn:
            where = messages.c.id == entry.row_id
            raw = conn.scalar(select(messages.c.content_json).where(where)).encode()
            digest = hashlib.sha256(raw).hexdigest()
            conn.execute(blobs.insert().values(sha256=digest, raw_bytes=len(raw), codec=payload_blobs.SUPPORTED_CODEC,
                                              data=zlib.compress(raw), created_at=NOW))
            conn.execute(messages.update().where(where).values(content_json=json.dumps({"content_blob_ref": digest})))
    return json.loads(result.content[0].text)
