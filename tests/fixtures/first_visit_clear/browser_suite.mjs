#!/usr/bin/env node
// Drive real Chromium and WebKit against the real FirstVisitOriginClearMiddleware
// served by tests/test_first_visit_browser_integration.py.
import assert from "node:assert/strict"
import { readFile } from "node:fs/promises"
import { createRequire } from "node:module"
import { dirname, join, resolve } from "node:path"
import { fileURLToPath, pathToFileURL } from "node:url"
import { parseArgs } from "node:util"

const repoRoot = resolve(dirname(fileURLToPath(import.meta.url)), "../../..")
const requireFromUi = createRequire(join(repoRoot, "ui/package.json"))
const { chromium, webkit } = requireFromUi("playwright")
const { installBrowserIsolation } = await import(
  pathToFileURL(join(repoRoot, "ui/scripts/safe-browser.mjs")).href
)

const { values } = parseArgs({
  options: {
    manifest: { type: "string" }
  }
})
if (!values.manifest) throw new Error("--manifest is required")
const manifest = JSON.parse(await readFile(values.manifest, "utf8"))
const {
  chromiumOrigin,
  webkitOrigin,
  controlUrl,
  markerCookie,
  sessionCookie,
  wkHostPrefix,
  homeBMarker,
  homeBSession
} = manifest

async function setControl(patch) {
  const res = await fetch(`${controlUrl}/control`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(patch)
  })
  assert.equal(res.status, 200)
  return res.json()
}

async function getState() {
  const res = await fetch(`${controlUrl}/state`)
  assert.equal(res.status, 200)
  return res.json()
}

function cookieNameFor(engine, canonicalName) {
  if (engine === "webkit" && canonicalName.startsWith("__Host-")) {
    return `${wkHostPrefix}${canonicalName.slice("__Host-".length)}`
  }
  return canonicalName
}

async function pollUntil(fn, timeoutMs = 10_000, label = "condition") {
  const deadline = Date.now() + timeoutMs
  let lastErr
  while (Date.now() < deadline) {
    try {
      const result = await fn()
      if (result) return result
    } catch (err) {
      lastErr = err
    }
    await new Promise((r) => setTimeout(r, 100))
  }
  throw new Error(`Timed out waiting for ${label}${lastErr ? `: ${lastErr}` : ""}`)
}

async function newIsolatedContext(browser) {
  const context = await browser.newContext()
  await installBrowserIsolation(context)
  return context
}

async function seedHomeA(page, origin) {
  await setControl({ phase: "home-a", enabled: true, drop_marker: false, reset: true })
  await page.goto(`${origin}/`)
  await page.waitForFunction(() => window.__seededHomeA === true, { timeout: 15_000 })
  await page.goto(`${origin}/p/old-share/`)
  assert.equal(await page.locator("#who").textContent(), "from-home-a")
}

async function inspectOrigin(page) {
  return page.evaluate(async () => ({
    draft: localStorage.getItem("avibe.session-drafts.v1"),
    databases: (await indexedDB.databases()).map((d) => d.name ?? "").sort(),
    caches: await caches.keys(),
    workers: (await navigator.serviceWorker.getRegistrations()).map((r) => r.scope),
    cookie: document.cookie
  }))
}

async function runSuiteForEngine(browser, engine, origin) {
  const markerName = cookieNameFor(engine, markerCookie)
  const sessionName = cookieNameFor(engine, sessionCookie)

  // 1. Control (real first_visit_clear.ENABLED = False):
  // Home A SW, storage, planted cookies, and (on Chromium) HTTP cache remain readable on Home B.
  {
    const ctx = await newIsolatedContext(browser)
    try {
      const page = await ctx.newPage()
      await seedHomeA(page, origin)
      await setControl({ phase: "home-b", enabled: false, drop_marker: false })

      await page.goto(`${origin}/p/old-share/`)
      assert.equal(await page.locator("#who").textContent(), "from-home-a")

      await page.goto(`${origin}/`)
      const st = await inspectOrigin(page)
      assert.equal(st.draft, "former-holder-draft")
      assert.deepEqual(st.databases, ["avibe-local-store"])
      assert.deepEqual(st.caches, ["home-a-show-cache"])
      assert.equal(st.workers.length, 1)
      assert(st.cookie.includes("vibe_csrf_token=former-csrf-planted"), st.cookie)
      assert(st.cookie.includes("former_planted=big-stale-value"), st.cookie)

      if (engine === "chromium") {
        const before = (await getState()).cached_former_hits
        const cachedBody = await page.evaluate(async () => (await fetch("/cached-former")).text())
        assert.equal(cachedBody, "former-cached-bytes")
        assert.equal((await getState()).cached_former_hits, before)
      }
      console.log(`PASS [${engine}] control (ENABLED=False)`)
    } finally {
      await ctx.close()
    }
  }

  // 2. Treatment (real first_visit_clear.ENABLED = True):
  // Both engines expire foreign cookies and stamp real HMAC marker, with zero Clear-Site-Data on visit 2;
  // Chromium additionally evicts storage, IndexedDB, Cache Storage, HTTP cache, and Home A SW on visit 1.
  {
    const ctx = await newIsolatedContext(browser)
    try {
      const page = await ctx.newPage()
      await seedHomeA(page, origin)
      await setControl({ phase: "home-b", enabled: true, drop_marker: false })

      await page.goto(`${origin}/`)
      assert.equal(await page.locator("#who").textContent(), "home-b")
      const events1 = (await getState()).clear_events.filter((e) => !e.startsWith("SW:"))
      assert.deepEqual(events1, ["/"])

      const cookies = await ctx.cookies(origin)
      assert.equal(cookies.find((c) => c.name === "vibe_csrf_token"), undefined)
      assert.equal(cookies.find((c) => c.name === "former_planted"), undefined)
      assert.equal(cookies.find((c) => c.name === markerName)?.value, homeBMarker)

      if (engine === "chromium") {
        await pollUntil(async () => (await inspectOrigin(page)).workers.length === 0, 10_000, "chromium SW eviction")
        const st = await inspectOrigin(page)
        assert.equal(st.draft, null)
        assert.deepEqual(st.databases, [])
        assert.deepEqual(st.caches, [])
        assert.deepEqual(st.workers, [])

        const before = (await getState()).cached_former_hits
        await page.evaluate(async () => (await fetch("/cached-former")).text())
        assert.equal((await getState()).cached_former_hits, before + 1)

        await page.goto(`${origin}/p/old-share/`)
        assert.equal(await page.locator("#who").textContent(), "home-b-404")
        const events2 = (await getState()).clear_events.filter((e) => !e.startsWith("SW:"))
        assert.deepEqual(events2, ["/"])
      } else {
        // WebKit ignores Clear-Site-Data header-only storage eviction; marker still suppresses repeat clear.
        await page.goto(`${origin}/`)
        const events2 = (await getState()).clear_events.filter((e) => !e.startsWith("SW:"))
        assert.deepEqual(events2, ["/"])
      }
      console.log(`PASS [${engine}] treatment (ENABLED=True)`)
    } finally {
      await ctx.close()
    }
  }

  // 3. Case 4(a): Existing signed-in Home B browser holding a draft meets the new version.
  {
    const ctx = await newIsolatedContext(browser)
    try {
      await setControl({ phase: "home-b", enabled: false, drop_marker: false, reset: true })
      await ctx.addCookies([
        {
          name: sessionName,
          value: homeBSession,
          url: origin,
          httpOnly: true,
          secure: engine === "chromium",
          sameSite: "Lax"
        },
        {
          name: "vibe_csrf_token",
          value: "live-home-b-csrf",
          url: origin,
          secure: engine === "chromium",
          sameSite: "Strict"
        }
      ])
      const page = await ctx.newPage()
      await page.goto(`${origin}/`)
      assert.equal(await page.locator("#authed").textContent(), "yes")
      await page.evaluate(() => localStorage.setItem("avibe.session-drafts.v1", "my-half-written-message"))

      // Enable the real middleware.
      await setControl({ phase: "home-b", enabled: true, drop_marker: false })
      await page.goto(`${origin}/`)
      assert.equal(await page.locator("#authed").textContent(), "yes")
      assert.deepEqual((await getState()).clear_events, [])

      assert.equal(
        await page.evaluate(() => localStorage.getItem("avibe.session-drafts.v1")),
        "my-half-written-message"
      )
      const cookies = await ctx.cookies(origin)
      assert.equal(cookies.find((c) => c.name === sessionName)?.value, homeBSession)
      assert.equal(cookies.find((c) => c.name === "vibe_csrf_token")?.value, "live-home-b-csrf")
      assert.equal(cookies.find((c) => c.name === markerName)?.value, homeBMarker)
      console.log(`PASS [${engine}] case 4(a) existing signed-in browser keeps draft and gets marker`)
    } finally {
      await ctx.close()
    }
  }

  // 4. Case 4(b): Cleared browser signs in first try via ordinary OAuth AND via /new-device#<secret>.
  {
    const ctx1 = await newIsolatedContext(browser)
    try {
      const page = await ctx1.newPage()
      await seedHomeA(page, origin)
      await setControl({ phase: "home-b", enabled: true, drop_marker: false })
      await page.goto(`${origin}/auth/login`)
      assert.equal(await page.locator("#authed").textContent(), "yes")
      const navClears = (await getState()).clear_events.filter((e) => !e.startsWith("SW:"))
      assert.deepEqual(navClears, ["/auth/login"])
      if (engine === "chromium") {
        assert.equal(await page.evaluate(() => localStorage.getItem("avibe.session-drafts.v1")), null)
      }
    } finally {
      await ctx1.close()
    }

    const ctx2 = await newIsolatedContext(browser)
    try {
      const page = await ctx2.newPage()
      await seedHomeA(page, origin)
      await setControl({ phase: "home-b", enabled: true, drop_marker: false })
      await page.goto(`${origin}/new-device#one-time-secret-xyz`)
      assert.equal(await page.locator("#secret").textContent(), "#one-time-secret-xyz")
      if (engine === "chromium") {
        assert.equal(await page.evaluate(() => localStorage.getItem("avibe.session-drafts.v1")), null)
      }
      console.log(`PASS [${engine}] case 4(b) ordinary OAuth + /new-device#<secret> mail link`)
    } finally {
      await ctx2.close()
    }
  }

  // 5. Case 4(c): Browser refusing marker cookie re-clears harmlessly before sign-in, signs in first try.
  {
    const ctx = await newIsolatedContext(browser)
    try {
      const page = await ctx.newPage()
      await seedHomeA(page, origin)
      await setControl({ phase: "home-b", enabled: true, drop_marker: true })

      await page.goto(`${origin}/`)
      assert.deepEqual((await getState()).clear_events.filter((e) => !e.startsWith("SW:")), ["/"])

      await page.goto(`${origin}/`)
      assert.deepEqual((await getState()).clear_events.filter((e) => !e.startsWith("SW:")), ["/", "/"])

      await page.goto(`${origin}/auth/login`)
      assert.equal(await page.locator("#authed").textContent(), "yes")
      await page.evaluate(() => localStorage.setItem("avibe.session-drafts.v1", "after-signin-draft"))
      const navClearsBefore = (await getState()).clear_events.filter((e) => !e.startsWith("SW:")).length
      await page.goto(`${origin}/`)
      const navClearsAfter = (await getState()).clear_events.filter((e) => !e.startsWith("SW:")).length
      assert.equal(navClearsAfter, navClearsBefore)
      assert.equal(await page.evaluate(() => localStorage.getItem("avibe.session-drafts.v1")), "after-signin-draft")
      console.log(`PASS [${engine}] case 4(c) browser refusing marker cookie`)
    } finally {
      await ctx.close()
    }
  }

  // 6. Narrowed second belt: missing former Show Page SW evicted while Home B's real Show Page SW stays active.
  {
    const ctx = await newIsolatedContext(browser)
    try {
      const page = await ctx.newPage()
      await seedHomeA(page, origin)
      await setControl({ phase: "home-b", enabled: true, drop_marker: false })

      // Navigate into /p/old-share/ (intercepted by Home A's SW), then trigger SW script update.
      // On Chromium, Clear-Site-Data on the SW script response synchronously evicts the registration
      // mid-update (AbortError); on WebKit, UNREGISTER_WORKER activates and unregisters itself.
      await page.goto(`${origin}/p/old-share/`)
      await page.evaluate(async () => {
        const reg = await navigator.serviceWorker.getRegistration("/p/old-share/")
        try {
          await reg?.update()
        } catch {
          // Expected on Chromium when Clear-Site-Data synchronously evicts the SW during update().
        }
      })
      await pollUntil(async () => (await inspectOrigin(page)).workers.length === 0, 10_000, `${engine} SW eviction`)

      // Now register Home B's REAL Show Page SW (downstream 200) -> must pass untouched and serve normally.
      await page.goto(`${origin}/`)
      await page.evaluate(async () => {
        const reg = await navigator.serviceWorker.register("/p/live-b/sw.js", { scope: "/p/live-b/" })
        if (!reg.active) {
          const sw = reg.installing || reg.waiting
          if (sw) {
            await new Promise((resolve) => {
              if (sw.state === "activated") return resolve()
              sw.addEventListener("statechange", () => {
                if (sw.state === "activated") resolve()
              })
            })
          }
        }
      })
      await page.goto(`${origin}/p/live-b/`)
      const ping = await page.evaluate(async () => (await fetch("/p/live-b/ping")).text())
      assert.equal(ping, "from-home-b-sw")
      console.log(`PASS [${engine}] narrowed second belt (evicts missing SW, preserves Home B real SW)`)
    } finally {
      await ctx.close()
    }
  }
}

const chromiumBrowser = await chromium.launch()
const webkitBrowser = await webkit.launch()
try {
  await runSuiteForEngine(chromiumBrowser, "chromium", chromiumOrigin)
  await runSuiteForEngine(webkitBrowser, "webkit", webkitOrigin)
  console.log("All real-middleware first-visit origin clear browser proofs passed (Chromium + WebKit).")
} finally {
  await Promise.allSettled([chromiumBrowser.close(), webkitBrowser.close()])
}
