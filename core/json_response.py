"""UI and controller JSON share Starlette's wire format and one UTF-8 fallback."""
from starlette.responses import JSONResponse as StarletteJSONResponse

from core.agent_core.ai.wire_json import encoded, utf8


class JSONResponse(StarletteJSONResponse):
    render = staticmethod(encoded)


def event_chunk(frame: str) -> str | bytes:
    # Leave ASCII frames alone. StreamingResponse writes bytes directly and
    # the event socket decodes the same bytes for its text-only transport.
    return frame if frame.isascii() else utf8(frame)
