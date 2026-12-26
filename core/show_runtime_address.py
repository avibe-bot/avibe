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


def _asset_query(query: str) -> str:
    # Preserve ordering, but discard ambiguous keys and incomplete transforms.
    fields = {}
    for part in query.split("&"):
        key = part.partition("=")[0]
        fields[key] = part if key not in fields and _PARAMETER.fullmatch(part) else None
    for primary, value in (("worker_file", "type"), ("html-proxy", "index")):
        if not (fields.get(primary) and fields.get(value)):
            fields.pop(primary, None)
            fields.pop(value, None)
    if "html-proxy" not in fields:
        fields.pop("inline-css", None)
        fields.pop("style-attr", None)
    return "&".join(part for part in fields.values() if part)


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


async def _page_file(root: Path, asset: str, *, index: bool = False) -> bool:
    from core.folder_health import read_folder

    def exists():
        workspace = root.resolve(strict=True)
        return any(candidate.resolve().is_relative_to(workspace) and candidate.is_file()
                   for base in (workspace / asset, workspace / "public" / asset)
                   for candidate in ((base, base / "index.html") if index else (base,)))

    try:
        if asset.startswith("@fs/"):
            filename = Path(asset[4:])
            filename = filename if filename.is_absolute() else Path("/") / filename
            return await read_folder(filename.parent, filename.is_file)
        return await read_folder(root, exists)
    except (OSError, RuntimeError):
        return False


async def runtime_address(path: str, *, workspace_root: Path | None = None, render_target: str | None = None,
                    socket: bool = False) -> str | None:
    """Check the final wire spelling, retaining only runtime parameters on page files."""
    raw, _, query = path.partition("?")
    if socket:
        if re.fullmatch(rf"/(?:show|p)/{_ID}/__vite_hmr", unquote(raw)) and (
            not query or re.fullmatch(r"token=[a-zA-Z0-9_-]{1,128}", query)
        ):
            return path
        return None
    if workspace_root is None:
        if path == "/health":
            return path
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
    root = workspace_root / session
    filtered = _asset_query(query) if query else ""
    if filtered != query or not _MODULE.fullmatch(asset):
        if asset.startswith("@id/") or "__vite-" in asset or (filtered != query and asset.startswith("@fs/")):
            return None
        if not await _page_file(root, asset, index=True):
            return None
    if asset.lower().endswith((".html", ".htm")) and not asset.startswith(("@id/", "@fs/")) and not re.search(
        r"(?:^|&)(?:html-proxy|import|raw|url)(?:=|&|$)", filtered
    ):
        return raw
    return f"{raw}?{filtered}" if filtered else raw


async def hmr_message(text: str | None, *, editor_root: Path | None) -> str | None:
    if not text or len(text) > 4096 or len(text.encode()) > 4096:
        return None
    try:
        message = json.loads(text)
    except (ValueError, RecursionError):
        return None
    if message == {"type": "ping"}:
        return '{"type":"ping"}'
    if editor_root is None or not isinstance(message, dict):
        return None
    data = message.get("data")
    if not isinstance(data, dict) or message != {"type": "custom", "event": "vite:invalidate", "data": data}:
        return None
    if data.keys() - {"path", "firstInvalidatedBy", "message"} or not isinstance(data.get("message", ""), str):
        return None
    for key in ("path", "firstInvalidatedBy"):
        value = data.get(key)
        if not isinstance(value, str) or not value.startswith("/") or "//" in value:
            return None
        asset, _, query = value[1:].partition("?")
        name = decoded_path(asset)
        if not name or _asset_query(query) != query:
            return None
        if not _MODULE.fullmatch(name) and (name.startswith(("@id/", "@fs/")) or not await _page_file(editor_root, name)):
            return None
    return json.dumps(message, separators=(",", ":"))
