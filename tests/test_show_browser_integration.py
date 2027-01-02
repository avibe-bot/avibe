"""Real browser checks for ordinary Show Pages through UI Server and Show Runtime.

Run by scripts/check_show_router.mjs inside the show-router-integration CI job
with the pinned Show Runtime and preinstalled Chromium/WebKit browsers.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import shlex
import shutil
import socket
import struct
import textwrap
import zlib

import pytest
import uvicorn

from config import paths
from core import show_runtime
from core.show_pages import ShowPageStore, ensure_show_page_dir
from storage.importer import ensure_sqlite_state
from tests.ui_server_test_helpers import _save_config
from vibe import ui_server

ROOT = Path(__file__).resolve().parents[1]
BROWSER_SUITE = ROOT / "tests/fixtures/show_pages/browser_suite.mjs"


def _png_bytes(width: int = 4, height: int = 4) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        checksum = zlib.crc32(kind + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", checksum)

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    scanlines = (b"\x00" + b"\x22\x88\x55" * width) * height
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(scanlines))
        + chunk(b"IEND", b"")
    )


def _create_public_page(session_id: str) -> tuple[Path, str]:
    page_dir = ensure_show_page_dir(session_id)
    store = ShowPageStore()
    try:
        page = store.update_visibility(session_id, "public")
        assert page.share_id
        return page_dir, page.share_id
    finally:
        store.close()


def _create_limited_page(session_id: str) -> tuple[Path, str]:
    page_dir = ensure_show_page_dir(session_id)
    store = ShowPageStore()
    try:
        page = store.ensure(session_id)
        result = store.apply_access(
            session_id,
            expected_revision=page.access_revision,
            target_access_mode="limited",
            target_share_id=page.share_id,
            target_emails=["viewer@example.com"],
        )
        assert result.status == "applied"
        updated = store.get(session_id)
        assert updated is not None and updated.share_id
        return page_dir, updated.share_id
    finally:
        store.close()


@pytest.fixture
async def show_browser_env(tmp_path, monkeypatch):
    configured = os.environ.get("AVIBE_SHOW_API_RUNTIME_ROOT")
    if not configured:
        pytest.skip("Requires the Show Runtime built by show-router-integration")
    cli = Path(configured).resolve() / "packages/runtime/dist/cli.js"
    node = shutil.which("node")
    assert node and cli.is_file()

    # Keep browser driver variables aside so the UI Server and Show Runtime
    # start in a clean synthetic environment while Playwright finds its browsers.
    playwright_env = {
        key: value
        for key, value in os.environ.items()
        if key in ("PATH", "HOME", "XDG_CACHE_HOME", "DISPLAY") or key.startswith("PLAYWRIGHT_")
    }
    if "PLAYWRIGHT_BROWSERS_PATH" not in playwright_env and Path("/ms-playwright").is_dir():
        playwright_env["PLAYWRIGHT_BROWSERS_PATH"] = "/ms-playwright"

    for name in tuple(os.environ):
        if name not in (
            "PATH",
            "HOME",
            "AVIBE_HOME",
            "XDG_CONFIG_HOME",
            "XDG_DATA_HOME",
            "XDG_CACHE_HOME",
            "XDG_STATE_HOME",
        ):
            monkeypatch.delenv(name)
    monkeypatch.setenv("AVIBE_ALLOW_DEV_STATE_MIGRATION", "1")
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    config = _save_config(tmp_path)
    cloud = config.remote_access.vibe_cloud
    cloud.backend_url = "https://backend.test"
    cloud.issuer = "https://backend.test"
    cloud.jwks_uri = "https://backend.test/oauth/jwks.json"
    config.save()
    ensure_sqlite_state()

    manager = show_runtime.ShowRuntimeManager(
        command=shlex.join([node, str(cli)]),
        workspace_root=paths.get_show_pages_dir(),
        runtime_dir=tmp_path / "runtime",
        auto_install=False,
        offline=True,
    )
    monkeypatch.setattr(show_runtime, "get_show_runtime_manager", lambda: manager)

    last_nav_headers: dict[str, str] = {}

    def _record_nav_headers(scope) -> None:
        path = scope.get("path", "")
        if not path.endswith(("/point", "/point/")):
            return
        hdrs = {k.decode("latin1").lower(): v.decode("latin1") for k, v in scope.get("headers", ())}
        last_nav_headers.clear()
        last_nav_headers.update(
            {
                "path": path,
                "accept": hdrs.get("accept", ""),
                "secFetchDest": hdrs.get("sec-fetch-dest", ""),
                "secFetchMode": hdrs.get("sec-fetch-mode", ""),
            }
        )

    async def handle_control(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            raw = await reader.read(4096)
            first_line = raw.split(b"\r\n", 1)[0].decode("latin1", errors="replace")
            if " /last-nav-headers " in first_line:
                payload = json.dumps(last_nav_headers).encode("utf-8")
                status = "200 OK"
            else:
                old_pid = manager._process.pid if manager._process is not None else None
                await asyncio.to_thread(manager.stop)
                ready = await manager.ensure()
                new_pid = manager._process.pid if manager._process is not None else None
                ok = bool(ready.available and new_pid is not None and new_pid != old_pid)
                payload = json.dumps({"ok": ok}).encode("utf-8")
                status = "200 OK" if ok else "500 Internal Server Error"
            writer.write(
                f"HTTP/1.1 {status}\r\nContent-Type: application/json\r\n"
                f"Content-Length: {len(payload)}\r\nConnection: close\r\n\r\n".encode("ascii")
                + payload
            )
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    control_server = await asyncio.start_server(handle_control, "127.0.0.1", 0)
    control_port = control_server.sockets[0].getsockname()[1]

    async def local_app(scope, receive, send):
        if scope["type"] == "http":
            _record_nav_headers(scope)
        await ui_server.app(scope, receive, send)

    remote = {"app": ui_server.app}

    async def remote_app(scope, receive, send):
        if scope["type"] == "http":
            _record_nav_headers(scope)
            headers = [(k, v) for k, v in scope.get("headers", ()) if k.lower() != b"host"]
            headers.append((b"host", b"alex.avibe.bot"))
            scope = {**scope, "scheme": "https", "client": ("203.0.113.10", 54321), "headers": headers}
        await remote["app"](scope, receive, send)

    with socket.socket() as listener, socket.socket() as remote_listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        remote_listener.bind(("127.0.0.1", 0))
        remote_port = remote_listener.getsockname()[1]
        server = uvicorn.Server(
            uvicorn.Config(local_app, host="127.0.0.1", port=port, lifespan="off", log_level="error"),
        )
        remote_server = uvicorn.Server(
            uvicorn.Config(remote_app, host="127.0.0.1", port=remote_port, lifespan="off", log_level="error"),
        )
        task = None
        remote_task = None
        try:
            ready = await manager.ensure()
            assert ready.available, ready.reason
            task = asyncio.create_task(server.serve(sockets=[listener]))
            remote_task = asyncio.create_task(remote_server.serve(sockets=[remote_listener]))
            for _ in range(100):
                if server.started and remote_server.started:
                    break
                await asyncio.sleep(0.02)
            assert server.started and remote_server.started
            yield {
                "origin": f"http://127.0.0.1:{port}",
                "remote_origin": f"http://127.0.0.1:{remote_port}",
                "remote": remote,
                "restart_url": f"http://127.0.0.1:{control_port}/restart-runtime",
                "headers_url": f"http://127.0.0.1:{control_port}/last-nav-headers",
                "node": node,
                "playwright_env": playwright_env,
                "tmp_path": tmp_path,
            }
        finally:
            control_server.close()
            await control_server.wait_closed()
            server.should_exit = True
            remote_server.should_exit = True
            try:
                if task is not None:
                    await asyncio.wait_for(task, 10)
                if remote_task is not None:
                    await asyncio.wait_for(remote_task, 10)
            finally:
                manager.stop()


def _seed_all_pages() -> dict[str, dict[str, str]]:
    pages: dict[str, dict[str, str]] = {}

    def record(key: str, session_id: str) -> tuple[Path, str]:
        page_dir, share_id = _create_public_page(session_id)
        pages[key] = {
            "sessionId": session_id,
            "shareId": share_id,
            "showPath": f"/show/{session_id}/",
            "publicPath": f"/p/{share_id}/",
            "workspace": str(page_dir),
        }
        return page_dir, share_id

    # 1. Ordinary React page from the stock template.
    record("template", "sestpl01")

    # 2. React page using runtime npm packages (clsx, lucide-react, motion/react,
    # @/components/ui/badge) plus a module importing a Node built-in so Vite serves
    # the empty browser stand-in (/@id/__vite-browser-external).
    npm_dir, _ = record("npm_packages", "sesnpm02")
    (npm_dir / "src/nodeCompat.ts").write_text(
        'import nodePath from "path"\n'
        'export const nodeStandinReady = typeof nodePath === "object"\n',
        encoding="utf-8",
    )
    (npm_dir / "src/pages/index.tsx").write_text(
        textwrap.dedent(
            """\
            import clsx from "clsx"
            import { Check } from "lucide-react"
            import { motion } from "motion/react"
            import { Badge } from "@/components/ui/badge"
            import { nodeStandinReady } from "../nodeCompat"

            export default function NpmPage() {
              const label = clsx("npm-packages", "ready")
              return (
                <main>
                  <motion.h1 initial={{ opacity: 1 }} animate={{ opacity: 1 }}>NPM Packages Show Page</motion.h1>
                  <Badge id="npm-label">{label}</Badge>
                  <p id="shim-status">standin:{String(nodeStandinReady)}</p>
                  <Check aria-label="check-icon" size={16} />
                </main>
              )
            }
            """
        ),
        encoding="utf-8",
    )

    # 3. Plain HTML page with its own script and stylesheet (plain and ?v=1.2.3).
    html_dir, _ = record("plain_html", "seshtml03")
    shutil.rmtree(html_dir / "src", ignore_errors=True)
    (html_dir / "plain.css").write_text("#heading { color: rgb(17, 68, 119); }\n", encoding="utf-8")
    (html_dir / "plain.js").write_text(
        'document.getElementById("status").textContent = "Plain HTML script ran";\n',
        encoding="utf-8",
    )
    (html_dir / "style.css").write_text("#versioned { color: rgb(134, 25, 143); }\n", encoding="utf-8")
    (html_dir / "versioned.js").write_text(
        'document.getElementById("versioned").textContent = "Versioned HTML script ran";\n',
        encoding="utf-8",
    )
    (html_dir / "index.html").write_text(
        textwrap.dedent(
            """\
            <!doctype html>
            <html lang="en">
              <head>
                <meta charset="utf-8" />
                <title>Plain HTML Show Page</title>
                <link rel="stylesheet" href="./plain.css" />
                <link rel="stylesheet" href="./style.css?v=1.2.3" />
                <script src="./plain.js" defer></script>
                <script src="./versioned.js?v=1.2.3" defer></script>
              </head>
              <body>
                <main>
                  <h1 id="heading">Plain HTML Heading</h1>
                  <p id="status">waiting</p>
                  <p id="versioned">waiting</p>
                </main>
              </body>
            </html>
            """
        ),
        encoding="utf-8",
    )

    # 4. Pictures (ASCII, Chinese with spaces, ?v=3-zh) and cache-busted JSON fetch.
    img_dir, _ = record("pictures", "sesimg04")
    public_dir = img_dir / "public"
    public_dir.mkdir(exist_ok=True)
    png = _png_bytes(4, 4)
    (public_dir / "sample.png").write_bytes(png)
    (public_dir / "中文 图片 名称.png").write_bytes(png)
    (public_dir / "data.json").write_text(json.dumps({"label": "json-cache-bust-ok"}), encoding="utf-8")
    (img_dir / "src/pages/index.tsx").write_text(
        textwrap.dedent(
            """\
            import { useEffect, useState } from "react"

            export default function PicturesPage() {
              const [jsonLabel, setJsonLabel] = useState("")
              useEffect(() => {
                let cancelled = false
                fetch(`./data.json?_=${Date.now()}`)
                  .then((r) => r.json())
                  .then((data: { label: string }) => { if (!cancelled) setJsonLabel(data.label) })
                return () => { cancelled = true }
              }, [])
              return (
                <main>
                  <h1>Pictures Show Page</h1>
                  <img id="ascii-img" src="./sample.png" alt="ascii" width={4} height={4} />
                  <img id="unicode-img" src="./中文 图片 名称.png" alt="unicode" width={4} height={4} />
                  <img id="versioned-img" src="./sample.png?v=3-zh" alt="versioned" width={4} height={4} />
                  <p id="json-cache-text">json:{jsonLabel}</p>
                </main>
              )
            }
            """
        ),
        encoding="utf-8",
    )

    # 5. Styles by import, pictures by import (plain and ./a.png?x), ?raw, ?url, and a worker.
    asset_dir, _ = record("imports_and_worker", "sesasset05")
    (asset_dir / "src/extra.css").write_text(".imported-box { color: rgb(22, 101, 52); }\n", encoding="utf-8")
    (asset_dir / "src/badge.png").write_bytes(png)
    (asset_dir / "src/pages/a.png").write_bytes(png)
    (asset_dir / "src/note.txt").write_text("raw-and-url-asset-ok", encoding="utf-8")
    (asset_dir / "src/double.worker.ts").write_text(
        "self.onmessage = (event: MessageEvent<{ value: number }>) => {\n"
        "  self.postMessage({ doubled: event.data.value * 2 })\n"
        "}\n",
        encoding="utf-8",
    )
    (asset_dir / "src/pages/index.tsx").write_text(
        textwrap.dedent(
            """\
            import { useEffect, useState } from "react"
            import "../extra.css"
            import badgeUrl from "../badge.png"
            import queryImgUrl from "./a.png?x"
            import noteRaw from "../note.txt?raw"
            import noteUrl from "../note.txt?url"

            export default function ImportsPage() {
              const [fetched, setFetched] = useState("")
              const [workerReply, setWorkerReply] = useState("")

              useEffect(() => {
                let cancelled = false
                fetch(noteUrl)
                  .then((r) => r.text())
                  .then((text) => { if (!cancelled) setFetched(text.trim()) })
                const worker = new Worker(new URL("../double.worker.ts", import.meta.url), { type: "module" })
                worker.onmessage = (event: MessageEvent<{ doubled: number }>) => {
                  if (!cancelled) setWorkerReply(String(event.data.doubled))
                }
                worker.postMessage({ value: 21 })
                return () => {
                  cancelled = true
                  worker.terminate()
                }
              }, [])

              return (
                <main>
                  <h1 className="imported-box">Imports And Worker</h1>
                  <img id="imported-img" src={badgeUrl} alt="badge" width={4} height={4} />
                  <img id="query-imported-img" src={queryImgUrl} alt="query-imported" width={4} height={4} />
                  <p id="raw-text">raw:{noteRaw.trim()}</p>
                  <p id="url-text">url:{fetched}</p>
                  <p id="worker-text">worker:{workerReply}</p>
                </main>
              )
            }
            """
        ),
        encoding="utf-8",
    )

    # 6. Page reading location.search (?tab=2 and a Chinese value).
    query_dir, _ = record("query_params", "sesquery06")
    (query_dir / "src/pages/index.tsx").write_text(
        textwrap.dedent(
            """\
            export default function QueryPage() {
              const params = new URLSearchParams(window.location.search)
              return (
                <main>
                  <h1>Query Show Page</h1>
                  <p id="tab-value">tab={params.get("tab") ?? ""}</p>
                  <p id="q-value">q={params.get("q") ?? ""}</p>
                </main>
              )
            }
            """
        ),
        encoding="utf-8",
    )

    # 7. Page with its own server handler reading query parameters.
    api_dir, _ = record("api_handler", "sesapi07")
    (api_dir / "api").mkdir(exist_ok=True)
    (api_dir / "api/greet.ts").write_text(
        textwrap.dedent(
            """\
            export function GET(request: Request) {
              const url = new URL(request.url)
              const name = url.searchParams.get("name") ?? "missing"
              const count = url.searchParams.get("count") ?? "0"
              return Response.json({ greeting: `hello ${name} #${count}` })
            }
            """
        ),
        encoding="utf-8",
    )
    (api_dir / "src/pages/index.tsx").write_text(
        textwrap.dedent(
            """\
            import { useEffect, useState } from "react"

            export default function ApiPage() {
              const [greeting, setGreeting] = useState("")
              useEffect(() => {
                let cancelled = false
                fetch("./api/greet?name=%E4%BD%A0%E5%A5%BD&count=7")
                  .then((r) => r.json())
                  .then((data: { greeting: string }) => { if (!cancelled) setGreeting(data.greeting) })
                return () => { cancelled = true }
              }, [])
              return (
                <main>
                  <h1>API Handler Show Page</h1>
                  <p id="api-result">api:{greeting}</p>
                </main>
              )
            }
            """
        ),
        encoding="utf-8",
    )

    # 8. Live update without reload in /show/.
    hmr_dir, _ = record("hmr_live", "seshmr08")
    (hmr_dir / "src/pages/index.tsx").write_text(
        textwrap.dedent(
            """\
            export default function HmrPage() {
              return (
                <main>
                  <h1 id="hmr-heading">HMR version one</h1>
                </main>
              )
            }
            """
        ),
        encoding="utf-8",
    )

    # 9. Shared page left open for a minute.
    stay_dir, _ = record("stay_open", "sesstay09")
    (stay_dir / "src/pages/index.tsx").write_text(
        textwrap.dedent(
            """\
            export default function StayOpenPage() {
              return (
                <main>
                  <h1 id="stay-heading">Shared page open one minute</h1>
                </main>
              )
            }
            """
        ),
        encoding="utf-8",
    )

    # 10. Open tabs surviving a Show Runtime restart in /show/ (warmed) and /p/.
    restart_dir, _ = record("restart_open", "sesrst10")
    (restart_dir / "src/pages/index.tsx").write_text(
        textwrap.dedent(
            """\
            export default function RestartOpenPage() {
              return (
                <main>
                  <h1 id="restart-heading">Before restart v1</h1>
                </main>
              )
            }
            """
        ),
        encoding="utf-8",
    )

    # 11. Page with its own client route opened directly with query parameters,
    # trailing slash, reload, and fetched by the page itself with a parameter.
    route_dir, _ = record("own_routes", "sesrte11")
    (route_dir / "src/pages/point.tsx").write_text(
        textwrap.dedent(
            """\
            import { useEffect, useState } from "react"
            import type { PageProps } from "../router"

            export default function PointPage({ query }: PageProps) {
              const form = query.get("form") ?? ""
              const view = query.get("view") ?? ""
              const doFetch = query.get("doFetch") === "1"
              const [fetchStatus, setFetchStatus] = useState("idle")

              useEffect(() => {
                if (!doFetch) return
                let cancelled = false
                const base = window.location.pathname.match(/^\\/(?:show|p)\\/[^/]+\\//)?.[0] ?? "./"
                fetch(`${base}point?form=${encodeURIComponent(form || "b")}`)
                  .then(async (res) => {
                    const text = await res.text()
                    if (!cancelled) {
                      const ok = res.status === 200 && text.includes('<div id="root">')
                      setFetchStatus(ok ? `fetched:200:${form || "b"}` : `fetched:${res.status}`)
                    }
                  })
                  .catch(() => { if (!cancelled) setFetchStatus("fetched:error") })
                return () => { cancelled = true }
              }, [doFetch, form])

              return (
                <main>
                  <h1 id="route-heading">Own Route Point</h1>
                  <p id="route-form">form={form}</p>
                  <p id="route-view">view={view}</p>
                  <p id="route-fetch">{fetchStatus}</p>
                </main>
              )
            }
            """
        ),
        encoding="utf-8",
    )

    # 13. Limited-access Show Page with the same client route for Accept: */* parity checks.
    limited_dir, limited_share_id = _create_limited_page("seslim13")
    (limited_dir / "src/pages/point.tsx").write_text(
        (route_dir / "src/pages/point.tsx").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    pages["limited_routes"] = {
        "sessionId": "seslim13",
        "shareId": limited_share_id,
        "showPath": "/show/seslim13/",
        "publicPath": f"/p/{limited_share_id}/",
        "workspace": str(limited_dir),
    }

    # 14. Page whose api/ handler persists JSON under workspace-root data/ without
    # reloading open tabs or losing half-typed form input, while src/ edits still update
    # and direct HTTP access to data/ (private and shared) returns 404.
    data_dir, _ = record("api_data_save", "sesdat14")
    (data_dir / "api").mkdir(exist_ok=True)
    (data_dir / "public/data").mkdir(parents=True, exist_ok=True)
    (data_dir / "public/data/pub.json").write_text(json.dumps({"public": "pub-data-ok"}), encoding="utf-8")
    (data_dir / "src/data").mkdir(parents=True, exist_ok=True)
    (data_dir / "src/data/label.ts").write_text('export const title = "Data Save v1"\n', encoding="utf-8")
    if os.name != "nt":
        (data_dir / "public/leak-data.json").symlink_to("../data/notes.json")
    (data_dir / "api/notes.ts").write_text(
        textwrap.dedent(
            """\
            import { mkdir, readFile, writeFile } from "node:fs/promises"
            import { join } from "node:path"

            export async function GET(_request: Request, context: { session: { workspace: string } }) {
              const file = join(context.session.workspace, "data", "notes.json")
              try {
                return new Response(await readFile(file, "utf8"), {
                  headers: { "content-type": "application/json", "cache-control": "no-store" }
                })
              } catch {
                return Response.json({ items: [] }, { headers: { "cache-control": "no-store" } })
              }
            }

            export async function POST(request: Request, context: { session: { workspace: string } }) {
              const dir = join(context.session.workspace, "data")
              await mkdir(dir, { recursive: true })
              const file = join(dir, "notes.json")
              let items: string[] = []
              try {
                items = (JSON.parse(await readFile(file, "utf8")) as { items?: string[] }).items ?? []
              } catch {}
              const body = (await request.json()) as { item?: string }
              if (typeof body.item === "string" && body.item.trim()) items.push(body.item.trim())
              await writeFile(file, JSON.stringify({ items }), "utf8")
              return Response.json({ items }, { headers: { "cache-control": "no-store" } })
            }
            """
        ),
        encoding="utf-8",
    )
    (data_dir / "src/pages/index.tsx").write_text(
        textwrap.dedent(
            """\
            import { useEffect, useState } from "react"

            export default function DataSavePage() {
              const [draft, setDraft] = useState("")
              const [items, setItems] = useState<string[]>([])

              async function load() {
                const res = await fetch("./api/notes")
                const data = (await res.json()) as { items: string[] }
                setItems(data.items)
              }

              useEffect(() => { void load() }, [])

              async function save(item: string) {
                await fetch("./api/notes", {
                  method: "POST",
                  headers: { "content-type": "application/json" },
                  body: JSON.stringify({ item })
                })
                await load()
              }

              return (
                <main>
                  <h1 id="data-heading">Data Save v1</h1>
                  <input
                    id="draft-input"
                    value={draft}
                    onChange={(e) => setDraft(e.target.value)}
                    placeholder="Half-typed draft"
                  />
                  <button id="save-btn" type="button" onClick={() => void save("saved-from-page")}>
                    Save
                  </button>
                  <button id="refresh-btn" type="button" onClick={() => void load()}>
                    Refresh
                  </button>
                  <p id="saved-items">{items.join(",")}</p>
                </main>
              )
            }
            """
        ),
        encoding="utf-8",
    )

    return pages


async def test_show_worker_updates_across_homes(show_browser_env, monkeypatch, capsys):
    """Observe the browser's first document separately from the server's update response."""
    from starlette.responses import JSONResponse, Response
    from tests.test_instance_address import OLD, _configure_address, sign_in
    from vibe import remote_access

    env = show_browser_env
    _configure_address(monkeypatch)
    session, _ = sign_in("viewer", "viewer")
    live, _ = _create_public_page("seslive")
    (live / "public").mkdir(exist_ok=True)
    (live / "public/worker.js").write_text(
        "self.addEventListener('fetch', e => e.respondWith(new Response('live B')));", encoding="utf-8",
    )
    checks = []
    clears = []
    home = "A"

    async def homes(scope, receive, send):
        nonlocal home
        path = scope["path"]
        if path in {"/A", "/B"}:
            home = path[1:]
            checks.clear()
            return await Response(status_code=204)(scope, receive, send)
        if path == "/observed":
            return await JSONResponse(checks)(scope, receive, send)
        if home == "A":
            response = Response("seed", media_type="text/html")
            if path.endswith("/worker.js"):
                response = Response(
                    "self.addEventListener('fetch', e => e.respondWith(new Response('old A',"
                    " {headers:{'Content-Type':'text/html'}})));", media_type="text/javascript",
                )
            response.headers["Cache-Control"] = "no-store"
            return await response(scope, receive, send)

        # Loopback HTTP in the browser; the ASGI boundary supplies the managed
        # Host and a real signed viewer session, not a login or HTTPS test.
        headers = [(k, v) for k, v in scope["headers"] if k not in {b"host", b"cookie"}]
        headers.append((b"host", OLD.encode()))
        if not path.startswith("/show/sesstranger/"):
            headers.append((b"cookie", f"{remote_access.SESSION_COOKIE_NAME}={session}".encode()))

        async def observe(message):
            if message["type"] == "http.response.start":
                if b"clear-site-data" in dict(message["headers"]):
                    clears.append(path)
                if path.endswith("/worker.js") or path.startswith("/show/sesgone/fresh-"):
                    checks.append([path, dict(headers).get(b"service-worker", b"").decode(), message["status"]])
            await send(message)

        await ui_server.app({**scope, "headers": headers}, receive, observe)

    env["remote"]["app"] = homes
    with capsys.disabled():
        proc = await asyncio.create_subprocess_exec(
            env["node"], str(BROWSER_SUITE.with_name("worker_updates.mjs")), env["remote_origin"], str(env["tmp_path"]),
            cwd=str(ROOT), env=env["playwright_env"],
        )
        try:
            assert await asyncio.wait_for(proc.wait(), timeout=150) == 0
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
    assert not clears


async def test_every_kind_of_show_page_opens_in_browser(show_browser_env):
    pages = _seed_all_pages()
    manifest_path = show_browser_env["tmp_path"] / "show-browser-manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "origin": show_browser_env["origin"],
                "remoteOrigin": show_browser_env["remote_origin"],
                "restartUrl": show_browser_env["restart_url"],
                "headersUrl": show_browser_env["headers_url"],
                "pages": pages,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    proc = await asyncio.create_subprocess_exec(
        show_browser_env["node"],
        str(BROWSER_SUITE),
        "--manifest",
        str(manifest_path),
        cwd=str(ROOT),
        env=show_browser_env["playwright_env"],
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=300)
    out = stdout.decode("utf-8", errors="replace")
    err = stderr.decode("utf-8", errors="replace")
    assert proc.returncode == 0, f"Browser suite failed (rc={proc.returncode})\nSTDOUT:\n{out}\nSTDERR:\n{err}"
