"""HTTP and WebSocket boundary helpers shared by the two Surface listeners."""

from starlette.responses import JSONResponse
from starlette.websockets import WebSocket

from core.surface_v1 import SurfaceError

NO_STORE = {"Cache-Control": "no-store"}


def error_response(error: SurfaceError) -> JSONResponse:
    return JSONResponse({"code": error.code}, status_code=error.status, headers=NO_STORE)


async def refuse(websocket: WebSocket, error: SurfaceError) -> None:
    if "websocket.http.response" in websocket.scope.get("extensions", {}):
        await websocket.send_denial_response(error_response(error))
    else:
        await websocket.close(code=1008)


def native_headers(connection) -> bool:
    # Native transport has no browser authority, and no way to negotiate auth via a subprotocol.
    return not any(name in connection.headers for name in ("origin", "cookie", "sec-websocket-protocol"))
