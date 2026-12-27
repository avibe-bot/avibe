"""One malformed nested field must not drop the list or end the subscription."""
import json

import pytest
from fastapi.testclient import TestClient
from starlette.responses import JSONResponse

from core import browser_channel_ipc, internal_server
from tests.test_internal_server import _build_controller_double
from vibe import ui_compat


ROWS = [{"name": "先"}, {"meta": {"notes": ["\udc80\udc82\ud83d\ude00\ud800"]}}, {"name": "last"}]
EXPECTED = [{"name": "先"}, {"meta": {"notes": ["��😀�"]}}, {"name": "last"}]


@pytest.mark.parametrize("render", [ui_compat.jsonify, ui_compat.normalize_response, internal_server.JSONResponse])
def test_json_response_keeps_every_row(render):
    assert render(ROWS).body == JSONResponse(EXPECTED).body
    assert render(EXPECTED).body == JSONResponse(EXPECTED).body


@pytest.mark.parametrize("controller", [False, True])
def test_native_fastapi_keeps_every_row(controller):
    app = internal_server.create_app(_build_controller_double()) if controller else ui_compat.CompatApp()

    @app.get("/rows")
    async def rows() -> dict:
        return {"items": ROWS}

    assert TestClient(app).get("/rows").json() == {"items": EXPECTED}


def test_browser_channel_stream_keeps_every_row():
    assert json.loads(browser_channel_ipc._frame(ROWS)) == EXPECTED
