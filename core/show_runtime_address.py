"""Address contract for the Show Page runtime transport."""

import json
import re
from pathlib import Path
from urllib.parse import unquote


_ID = r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}"
_MODULE = re.compile(r"[A-Za-z0-9_@./:+~-]{1,512}")
_PARAMETER = re.compile(
    r"t=[0-9]{13}|v=[0-9a-fA-F]{1,64}|(?:import|direct|html-proxy)=?|index=[0-9]{1,6}\.(?:js|css)"
    r"|raw|url|inline|no-inline|init|inline-css|style-attr|worker|sharedworker|worker_file|type=(?:classic|module|ignore)"
)


def _asset_query(query: str) -> bool:
    keys = set()
    for part in query.split("&"):
        key = part.partition("=")[0]
        if key in keys or not _PARAMETER.fullmatch(part):
            return False
        keys.add(key)
    return (
        ("type" in keys) == ("worker_file" in keys)
        and ("index" in keys) == ("html-proxy" in keys)
        and (not keys.intersection({"inline-css", "style-attr"}) or "html-proxy" in keys)
    )


def decoded_path(value: str) -> str | None:
    """Return a stable path or reject. Never reinterpret escaped separators."""
    for _ in range(4):
        if re.search(r"[\x00-\x1f\x7f\\?#\ufffd]|%2f", value, re.I):
            return None
        next_value = unquote(value)
        if next_value == value:
            return None if any(part in {".", ".."} for part in value.split("/")) else value
        value = next_value
    return None


def _page_file(root: Path, asset: str) -> bool:
    try:
        if asset.startswith("@fs/"):
            # Installed dependencies can also live below a directory with spaces.
            filename = asset[4:]
            return (Path(filename) if Path(filename).is_absolute() else Path("/") / filename).is_file()
        workspace = root.resolve(strict=True)
        for candidate in (workspace / asset, workspace / "public" / asset):
            if candidate.resolve().is_relative_to(workspace) and candidate.is_file():
                return True
    except (OSError, RuntimeError):
        pass
    return False


def runtime_address(path: str, *, workspace_root: Path | None = None, render_target: str | None = None,
                    socket: bool = False) -> str | None:
    """Check the final wire spelling. Only browser document searches are removed."""
    raw, _, query = path.partition("?")
    if socket:
        if re.fullmatch(rf"/(?:show|p)/{_ID}/__vite_hmr", unquote(raw)) and (
            not query or re.fullmatch(r"token=[a-zA-Z0-9_-]{1,128}", query)
        ):
            return path
        return None
    if workspace_root is None:
        if re.fullmatch(r"/_show-runtime/vendor/[a-zA-Z0-9_-]+/(?:[\w-][\w.-]*/)*[\w-][\w.-]*", raw) and (
            not query or re.fullmatch(r"v=[0-9a-fA-F]{1,64}", query)
        ):
            return path
        return None
    if render_target is not None:
        target = decoded_path(render_target.partition("?")[0])
        if target and target.startswith("/") and not target.startswith("//") and re.fullmatch(
            rf"/sessions/{_ID}/render-markdown", unquote(path)
        ):
            return path
        return None
    match = re.fullmatch(r"/sessions/([^/]+)/app/(.*)", raw)
    if not match or not re.fullmatch(_ID, session := unquote(match[1])):
        return None
    relative = match[2]
    asset = decoded_path(relative)
    if asset is None or asset != unquote(relative) or asset.startswith("/") or "//" in asset.removeprefix("@fs/"):
        return None
    # Node dispatches on the literal pathname before entering Vite.
    if relative == "api" or relative.startswith("api/"):
        return path
    if not asset:
        return raw
    if asset == "@id/" or ("__x00__" in asset and asset != "@id/__x00__virtual:avibe-show-hmr-transition-client"):
        return None
    if not _MODULE.fullmatch(asset):
        if asset.startswith("@id/") or "__vite-" in asset or not _page_file(workspace_root / session, asset):
            return None
    document = asset.lower().endswith((".html", ".htm")) or (
        query and asset.endswith("/") and _page_file(workspace_root / session, asset + "index.html")
    )
    if document and not asset.startswith(("@id/", "@fs/")) and not re.search(
        r"(?:^|&)(?:html-proxy|import|raw|url)(?:=|&|$)", query
    ):
        return raw
    return path if not query or _asset_query(query) else None


def hmr_message(text: str | None, *, editor: bool) -> str | None:
    if not text or len(text) > 4096 or len(text.encode()) > 4096:
        return None
    try:
        message = json.loads(text)
    except (ValueError, RecursionError):
        return None
    if message == {"type": "ping"}:
        return '{"type":"ping"}'
    if not editor or not isinstance(message, dict):
        return None
    data = message.get("data")
    if not isinstance(data, dict) or message != {"type": "custom", "event": "vite:invalidate", "data": data}:
        return None
    if data.keys() - {"path", "firstInvalidatedBy", "message"} or not isinstance(data.get("message", ""), str):
        return None
    for key in ("path", "firstInvalidatedBy"):
        value = data.get(key)
        if not isinstance(value, str) or not value.startswith("/") or not _MODULE.fullmatch(value):
            return None
    return json.dumps(message, separators=(",", ":"))
