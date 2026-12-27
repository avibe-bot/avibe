"""Seed ASCII and Chinese-named client routes into an already-seeded Show Page.

Leaves Case 4 files (src/pages/index.tsx and public/*) untouched.
Usage:
    python3 seed_routes.py <show_page_dir>
"""

from __future__ import annotations

import sys
import textwrap
from pathlib import Path

ASCII_ROUTE = textwrap.dedent(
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
)

ZH_ROUTE = textwrap.dedent(
    """\
    import { useEffect, useState } from "react"
    import type { PageProps } from "../router"

    export default function ZhRoutePage({ query }: PageProps) {
      const form = query.get("form") ?? ""
      const label = query.get("label") ?? ""
      const doFetch = query.get("doFetch") === "1"
      const [fetchStatus, setFetchStatus] = useState("idle")

      useEffect(() => {
        if (!doFetch) return
        let cancelled = false
        const base = window.location.pathname.match(/^\\/(?:show|p)\\/[^/]+\\//)?.[0] ?? "./"
        const target = `${base}${encodeURIComponent("页面")}?form=${encodeURIComponent(form || "b")}&label=${encodeURIComponent(label || "中文参数")}`
        fetch(target)
          .then(async (res) => {
            const text = await res.text()
            if (!cancelled) {
              const ok = res.status === 200 && text.includes('<div id="root">')
              setFetchStatus(ok ? `fetched:200:${form || "b"}:${label || "中文参数"}` : `fetched:${res.status}`)
            }
          })
          .catch(() => { if (!cancelled) setFetchStatus("fetched:error") })
        return () => { cancelled = true }
      }, [doFetch, form, label])

      return (
        <main>
          <h1 id="zh-route-heading">中文页面路由</h1>
          <p id="zh-route-form">form={form}</p>
          <p id="zh-route-label">label={label}</p>
          <p id="zh-route-fetch">{fetchStatus}</p>
        </main>
      )
    }
    """
)


def seed_routes(page_dir: str | Path) -> list[str]:
    root = Path(page_dir)
    pages_dir = root / "src/pages"
    pages_dir.mkdir(parents=True, exist_ok=True)
    index_file = pages_dir / "index.tsx"
    before_index = index_file.read_bytes() if index_file.is_file() else None

    written: list[str] = []
    for filename, content in (("point.tsx", ASCII_ROUTE), ("页面.tsx", ZH_ROUTE)):
        target = pages_dir / filename
        target.write_text(content, encoding="utf-8")
        written.append(filename)

    if before_index is not None:
        assert index_file.read_bytes() == before_index, "Case 4 index.tsx must remain unchanged"
    return written


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("usage: seed_routes.py <show_page_dir>")
    names = seed_routes(sys.argv[1])
    print("seeded_routes", len(names))
