"""Address contract for the Show Page runtime transport."""

import json
import logging
import re
import threading
import unicodedata
from collections import OrderedDict
from pathlib import Path
from time import monotonic
from urllib.parse import unquote


_ID = r"[A-Za-z0-9](?:[A-Za-z0-9_.-]|%3A){0,127}"
_HELPERS = {
    "@id/__x00__virtual:avibe-show-hmr-transition-client",
    "@id/__x00__vite/wasm-helper.js",
    "@id/__x00__vite/dynamic-import-helper.js",
}
_MODULE = re.compile(r"[A-Za-z0-9_@./:+~-]{1,512}")
_PARAMETER = re.compile(
    r"t=[0-9]{13}|v=[0-9a-fA-F]{1,64}|(?:import|direct|html-proxy)=?|index=[0-9]{1,6}\.(?:js|css)"
    r"|raw|url|inline|no-inline|init|inline-css|style-attr|worker|sharedworker|worker_file|type=(?:classic|module|ignore)"
)


_refusals: OrderedDict[tuple[str, str], float] = OrderedDict()
_refusal_lock = threading.Lock()


def accept_kind(accept: str) -> str:
    media = {item.partition(';')[0].strip().lower() for item in accept.split(',')}
    return 'none' if not accept.strip() else 'html' if 'text/html' in media else 'any' if media == {'*/*'} else 'other'


def _refuse(page: str, name: str, reason: str, accept: str) -> None:
    with _refusal_lock:
        now = monotonic()
        while _refusals and next(iter(_refusals.values())) <= now:
            _refusals.popitem(last=False)
        if (page, reason) in _refusals or len(_refusals) >= 1024:
            return
        _refusals[page, reason] = now + 10
    logging.getLogger(__name__).info(
        "Show Page address refused page=%s name=%s reason=%s status=404 accept=%s",
        page, repr(name[:120])[1:-1][:120], reason, accept_kind(accept),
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


def _module_path(relative: str) -> str | None:
    asset = decoded_path(relative)
    if not asset or asset != unquote(relative) or asset.startswith("/") or "//" in asset.removeprefix("@fs/"):
        return None
    if asset == "@id/" or asset.partition("/")[0].lower() == "__open-in-editor":
        return None
    if "__x00__" in asset and asset not in _HELPERS:
        return None
    return asset


async def is_page_file(root: Path, asset: str, *, runtime_dir: Path | None = None) -> bool:
    from core.folder_health import read_folder

    if asset.startswith("@fs/"):
        name = Path(asset[4:])
        name = name if name.is_absolute() else Path("/") / name
        if runtime_dir and name.is_relative_to(runtime_dir):
            root = runtime_dir
        if not name.is_relative_to(root):
            return False
        candidates = (name,)
    else:
        candidates = (root / asset, root / "public" / asset)

    def exists():
        workspace = root.resolve(strict=True)
        return any(candidate.resolve().is_relative_to(workspace) and candidate.is_file()
                   for base in candidates for candidate in (base, base / "index.html"))

    try:
        return await read_folder(root, exists)
    except (OSError, RuntimeError):
        return False


async def runtime_address(
    path: str, *, workspace_root: Path | None = None, runtime_dir: Path | None = None,
    render_target: str | None = None, socket: bool = False, accept: str = "",
) -> str | None:
    """Check the final wire spelling, retaining only runtime parameters on page files."""
    raw, _, query = path.partition("?")
    if socket:
        if re.fullmatch(rf"/(?:show|p)/{_ID}/__vite_hmr", raw) and (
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
            rf"/sessions/{_ID}/render-markdown", path
        ):
            return path
        return None
    match = re.fullmatch(rf"/sessions/({_ID})/app/(.*)", raw, re.DOTALL)
    if not match:
        return None
    relative = match[2]
    if not relative:
        return raw
    asset = _module_path(relative)
    if asset is None:
        return _refuse(match[1], relative, "form", accept)
    # Node dispatches on the literal pathname before entering Vite.
    if relative == "api" or relative.startswith("api/"):
        return path
    root = workspace_root / unquote(match[1])
    filtered = _asset_query(query) if query else ""
    if filtered != query or not _MODULE.fullmatch(asset):
        if asset.startswith("@id/") or "__vite-" in asset or (filtered != query and asset.startswith("@fs/")):
            return _refuse(match[1], relative, "query" if filtered != query else "name", accept)
        if not await is_page_file(root, asset, runtime_dir=runtime_dir):
            # A page route can have its own query, but it cannot select a file transform.
            if (len(asset) <= 512 and not asset.startswith(("@fs/", "@vite/")) and asset != "@react-refresh"
                    and not any(part.startswith(".") for part in asset.split("/"))
                    and all(c in " _@./:+~-" or unicodedata.category(c)[0] in "LNM" for c in asset)):
                return raw
            return _refuse(match[1], relative, "name", accept)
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
        asset, sep, query = value[1:].partition("?")
        name = _module_path(asset)
        if not name or (sep and not query) or _asset_query(query) != query:
            return None
        if not _MODULE.fullmatch(name) and (name.startswith(("@id/", "@fs/")) or not await is_page_file(editor_root, name)):
            return None
    return json.dumps(message, separators=(",", ":"))
