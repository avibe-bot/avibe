#!/usr/bin/env node
// Drive real Chromium and WebKit against the real UI Server and Show Runtime.
import assert from "node:assert/strict"
import { readFile, writeFile } from "node:fs/promises"
import { createRequire } from "node:module"
import { dirname, join, resolve } from "node:path"
import { fileURLToPath } from "node:url"
import { parseArgs } from "node:util"

const repoRoot = resolve(dirname(fileURLToPath(import.meta.url)), "../../..")
const requireFromUi = createRequire(join(repoRoot, "ui/package.json"))
const { chromium, webkit } = requireFromUi("playwright")

const { values } = parseArgs({
  options: {
    manifest: { type: "string" },
    "stay-ms": { type: "string", default: "62000" }
  }
})
if (!values.manifest) throw new Error("--manifest is required")
const stayMs = Number(values["stay-ms"])
const manifest = JSON.parse(await readFile(values.manifest, "utf8"))
const { origin, restartUrl, pages } = manifest

async function openAndCheck(browser, label, url, check) {
  const context = await browser.newContext()
  const page = await context.newPage()
  const consoleErrors = []
  const pageErrors = []
  const failedRequests = []
  const badResponses = []
  const seenUrls = []
  const hmrSockets = []

  page.on("console", (msg) => {
    if (msg.type() === "error") consoleErrors.push(msg.text())
  })
  page.on("pageerror", (err) => {
    pageErrors.push(String(err))
  })
  page.on("requestfailed", (req) => {
    failedRequests.push(`${req.method()} ${req.url()} (${req.failure()?.errorText ?? "failed"})`)
  })
  page.on("response", (res) => {
    seenUrls.push({ status: res.status(), url: res.url() })
    if (res.status() >= 400) {
      badResponses.push(`${res.status()} ${res.request().method()} ${res.url()}`)
    }
  })
  page.on("websocket", (ws) => {
    if (ws.url().includes("__vite_hmr")) hmrSockets.push(ws)
  })

  try {
    const response = await page.goto(url, { waitUntil: "domcontentloaded", timeout: 30_000 })
    assert(response, `${label}: no main document response for ${url}`)
    assert.equal(response.status(), 200, `${label}: expected 200 for ${url}, got ${response.status()}`)
    await check(page, { seenUrls, hmrSockets })
    assert.deepEqual(failedRequests, [], `${label}: failed requests on ${url}`)
    assert.deepEqual(badResponses, [], `${label}: HTTP >=400 responses on ${url}`)
    assert.deepEqual(pageErrors, [], `${label}: page errors on ${url}`)
    assert.deepEqual(consoleErrors, [], `${label}: console errors on ${url}`)
    console.log(`PASS ${label} (${url})`)
  } catch (err) {
    const bodyText = await page.evaluate(() => document.body?.innerText ?? "").catch(() => "<unreadable>")
    console.error(`FAIL ${label} (${url})`, {
      bodyText: bodyText.slice(0, 400),
      consoleErrors,
      pageErrors,
      failedRequests,
      badResponses
    })
    throw err
  } finally {
    await context.close()
  }
}

async function waitForText(page, selector, expected, timeout = 20_000) {
  await page.waitForFunction(
    ({ sel, text }) => {
      const el = document.querySelector(sel)
      return Boolean(el && el.textContent && el.textContent.includes(text))
    },
    { sel: selector, text: expected },
    { timeout }
  )
}

async function waitForImageLoaded(page, selector, timeout = 20_000) {
  await page.waitForFunction(
    (sel) => {
      const img = document.querySelector(sel)
      return Boolean(img && img.complete && img.naturalWidth > 0 && img.naturalHeight > 0)
    },
    selector,
    { timeout }
  )
}

async function checkTemplate(browser, engine, surface, url) {
  await openAndCheck(browser, `${engine}:1-template:${surface}`, url, async (page) => {
    await waitForText(page, "body", "Nothing here yet")
  })
}

async function checkNpmPackages(browser, engine, surface, url) {
  await openAndCheck(browser, `${engine}:2-npm:${surface}`, url, async (page, { seenUrls }) => {
    await waitForText(page, "h1", "NPM Packages Show Page")
    await waitForText(page, "#npm-label", "npm-packages ready")
    await waitForText(page, "#shim-status", "standin:true")
    await page.waitForSelector('svg[aria-label="check-icon"]', { timeout: 15_000 })
    const standinSeen = seenUrls.some((entry) => entry.url.includes("__vite-browser-external") && entry.status === 200)
    assert(standinSeen, `Expected 200 OK request for __vite-browser-external stand-in on ${url}`)
    console.log(`  [${engine}:2-npm:${surface}] browser-external-standin-request=${standinSeen}`)
  })
}

async function checkPlainHtml(browser, engine, surface, url) {
  await openAndCheck(browser, `${engine}:3-plain-html:${surface}`, url, async (page) => {
    await waitForText(page, "#heading", "Plain HTML Heading")
    await waitForText(page, "#status", "Plain HTML script ran")
    await waitForText(page, "#versioned", "Versioned HTML script ran")
    const color = await page.evaluate(() => getComputedStyle(document.querySelector("#heading")).color)
    assert.equal(color, "rgb(17, 68, 119)", `plain.css did not apply (got ${color})`)
    const versionedColor = await page.evaluate(() => getComputedStyle(document.querySelector("#versioned")).color)
    assert.equal(versionedColor, "rgb(134, 25, 143)", `style.css?v=1.2.3 did not apply (got ${versionedColor})`)
  })
}

async function checkPictures(browser, engine, surface, url) {
  await openAndCheck(browser, `${engine}:4-pictures:${surface}`, url, async (page) => {
    await waitForText(page, "h1", "Pictures Show Page")
    await waitForImageLoaded(page, "#ascii-img")
    await waitForImageLoaded(page, "#unicode-img")
    await waitForImageLoaded(page, "#versioned-img")
    await waitForText(page, "#json-cache-text", "json:json-cache-bust-ok")
  })
}

async function checkImportsAndWorker(browser, engine, surface, url) {
  await openAndCheck(browser, `${engine}:5-imports-worker:${surface}`, url, async (page) => {
    await waitForText(page, "h1", "Imports And Worker")
    await waitForImageLoaded(page, "#imported-img")
    await waitForImageLoaded(page, "#query-imported-img")
    await waitForText(page, "#raw-text", "raw:raw-and-url-asset-ok")
    await waitForText(page, "#url-text", "url:raw-and-url-asset-ok")
    await waitForText(page, "#worker-text", "worker:42")
    const color = await page.evaluate(() => getComputedStyle(document.querySelector(".imported-box")).color)
    assert.equal(color, "rgb(22, 101, 52)", `imported CSS did not apply (got ${color})`)
  })
}

async function checkQueryParams(browser, engine, surface, baseUrl) {
  const url = `${baseUrl}?tab=2&q=${encodeURIComponent("中文测试")}`
  await openAndCheck(browser, `${engine}:6-query:${surface}`, url, async (page) => {
    await waitForText(page, "h1", "Query Show Page")
    await waitForText(page, "#tab-value", "tab=2")
    await waitForText(page, "#q-value", "q=中文测试")
  })
}

async function checkApiHandler(browser, engine, surface, url) {
  await openAndCheck(browser, `${engine}:7-api-handler:${surface}`, url, async (page) => {
    await waitForText(page, "h1", "API Handler Show Page")
    await waitForText(page, "#api-result", "api:hello 你好 #7")
  })
}

async function checkHmrInShow(browser, engine, pageEntry) {
  const url = `${origin}${pageEntry.showPath}`
  await openAndCheck(browser, `${engine}:8-hmr:show`, url, async (page, { hmrSockets }) => {
    await waitForText(page, "#hmr-heading", "HMR version one")
    // Give Vite's HMR client time to open its WebSocket before editing disk.
    const deadline = Date.now() + 10_000
    while (hmrSockets.length === 0 && Date.now() < deadline) {
      await page.waitForTimeout(100)
    }
    assert(hmrSockets.length > 0, "Expected Vite HMR WebSocket to connect on /show/")
    await page.waitForTimeout(300)

    await page.evaluate(() => { window.__hmrNoReloadMarker = "same-document" })
    let mainFrameNavigations = 0
    page.on("framenavigated", (frame) => {
      if (frame === page.mainFrame()) mainFrameNavigations += 1
    })

    const targetFile = join(pageEntry.workspace, "src/pages/index.tsx")
    await writeFile(
      targetFile,
      [
        "export default function HmrPage() {",
        "  return (",
        "    <main>",
        '      <h1 id="hmr-heading">HMR version two</h1>',
        "    </main>",
        "  )",
        "}",
        ""
      ].join("\n"),
      "utf8"
    )

    await waitForText(page, "#hmr-heading", "HMR version two", 20_000)
    const marker = await page.evaluate(() => window.__hmrNoReloadMarker)
    assert.equal(marker, "same-document", "Page reloaded instead of applying HMR update")
    assert.equal(mainFrameNavigations, 0, `Unexpected main-frame navigation during HMR (${mainFrameNavigations})`)
  })
}

async function checkRuntimeRestartOpenTabs(browser, engine, pageEntry) {
  assert(restartUrl, "restartUrl is required for open-tab restart check")
  const showUrl = `${origin}${pageEntry.showPath}`
  const publicUrl = `${origin}${pageEntry.publicPath}`
  const showCtx = await browser.newContext()
  await showCtx.addInitScript(() => {
    const NativeWS = globalThis.WebSocket
    const log = []
    globalThis.__wsTrace = log
    function ObservedWS(url, protocols) {
      const ws = arguments.length > 1 ? new NativeWS(url, protocols) : new NativeWS(url)
      let path = String(url)
      try { path = new URL(String(url), location.href).pathname } catch {}
      const entry = { path, protocols: protocols ?? null, opened: false, closed: false, code: null, wasClean: null, errored: false }
      log.push(entry)
      ws.addEventListener("open", () => { entry.opened = true })
      ws.addEventListener("error", () => { entry.errored = true })
      ws.addEventListener("close", (ev) => { entry.closed = true; entry.code = ev.code; entry.wasClean = ev.wasClean })
      return ws
    }
    ObservedWS.prototype = NativeWS.prototype
    ObservedWS.CONNECTING = 0; ObservedWS.OPEN = 1; ObservedWS.CLOSING = 2; ObservedWS.CLOSED = 3
    globalThis.WebSocket = ObservedWS
  })
  const publicCtx = await browser.newContext()
  const showPage = await showCtx.newPage()
  const publicPage = await publicCtx.newPage()

  const showErrors = { console: [], page: [], failed: [], bad: [] }
  const publicErrors = { console: [], page: [], failed: [], bad: [] }
  const hmrSockets = []
  const restartEvents = []
  let collectShowErrors = true
  let collectPublicErrors = true
  let trackingRestart = false
  let mainNavsAfterRestart = 0

  const stripQuery = (raw) => {
    try { return new URL(raw).pathname } catch { return raw.split("?")[0] }
  }

  showPage.on("console", (msg) => {
    if (trackingRestart) restartEvents.push(`console:${msg.type()}:${msg.text().slice(0, 120)}`)
    if (collectShowErrors && msg.type() === "error") showErrors.console.push(msg.text())
  })
  showPage.on("pageerror", (err) => {
    if (trackingRestart) restartEvents.push(`pageerror:${String(err).slice(0, 120)}`)
    if (collectShowErrors) showErrors.page.push(String(err))
  })
  showPage.on("requestfailed", (req) => {
    const line = `${req.method()} ${stripQuery(req.url())} (${req.failure()?.errorText ?? "failed"})`
    if (trackingRestart) restartEvents.push(`reqfail:${line}`)
    if (collectShowErrors) showErrors.failed.push(line)
  })
  showPage.on("response", (res) => {
    const line = `${res.status()} ${res.request().method()} ${stripQuery(res.url())}`
    if (trackingRestart) restartEvents.push(`resp:${line}`)
    if (collectShowErrors && res.status() >= 400) showErrors.bad.push(line)
  })
  showPage.on("websocket", (ws) => {
    const path = stripQuery(ws.url())
    if (trackingRestart) restartEvents.push(`ws-open:${path}`)
    if (ws.url().includes("__vite_hmr")) {
      hmrSockets.push(ws)
      ws.on("close", () => { if (trackingRestart) restartEvents.push(`ws-close:${path}`) })
      ws.on("socketerror", (e) => { if (trackingRestart) restartEvents.push(`ws-error:${path}:${String(e).slice(0, 80)}`) })
    }
  })
  showPage.on("framenavigated", (frame) => {
    if (trackingRestart && frame === showPage.mainFrame()) {
      mainNavsAfterRestart += 1
      restartEvents.push(`nav:${stripQuery(frame.url())}`)
    }
  })

  publicPage.on("console", (msg) => { if (collectPublicErrors && msg.type() === "error") publicErrors.console.push(msg.text()) })
  publicPage.on("pageerror", (err) => { if (collectPublicErrors) publicErrors.page.push(String(err)) })
  publicPage.on("requestfailed", (req) => { if (collectPublicErrors) publicErrors.failed.push(`${req.method()} ${stripQuery(req.url())} (${req.failure()?.errorText ?? "failed"})`) })
  publicPage.on("response", (res) => { if (collectPublicErrors && res.status() >= 400) publicErrors.bad.push(`${res.status()} ${res.request().method()} ${stripQuery(res.url())}`) })

  try {
    const showResp = await showPage.goto(showUrl, { waitUntil: "domcontentloaded", timeout: 30_000 })
    assert(showResp && showResp.status() === 200, `open-tab show load failed (${showResp?.status()})`)
    await waitForText(showPage, "#restart-heading", "Before restart v1")
    const deadline1 = Date.now() + 10_000
    while (hmrSockets.length === 0 && Date.now() < deadline1) {
      await showPage.waitForTimeout(100)
    }
    assert(hmrSockets.length > 0, "Expected initial HMR WebSocket before restart")

    const pubResp = await publicPage.goto(publicUrl, { waitUntil: "domcontentloaded", timeout: 30_000 })
    assert(pubResp && pubResp.status() === 200, `open-tab public load failed (${pubResp?.status()})`)
    await waitForText(publicPage, "#restart-heading", "Before restart v1")

    assert.deepEqual(showErrors, { console: [], page: [], failed: [], bad: [] }, "errors before restart on /show/")
    assert.deepEqual(publicErrors, { console: [], page: [], failed: [], bad: [] }, "errors before restart on /p/")

    // End the runtime and start a fresh one while both tabs remain open.
    const socketsBefore = hmrSockets.length
    collectShowErrors = false
    collectPublicErrors = false
    trackingRestart = true
    const restarted = await fetch(restartUrl, { method: "POST" })
    assert.equal(restarted.status, 200, `runtime restart endpoint failed (${restarted.status})`)

    // Phase A (cold): observe open /show/ tab for 6s after manager.ensure() with no page request.
    const coldDeadline = Date.now() + 6_000
    while (hmrSockets.length <= socketsBefore && mainNavsAfterRestart === 0 && Date.now() < coldDeadline) {
      await showPage.waitForTimeout(100)
    }
    const coldWsTrace = await showPage.evaluate(() => globalThis.__wsTrace ?? []).catch(() => [])
    const coldSummary = {
      socketsBefore,
      socketsAfterCold: hmrSockets.length,
      navsAfterCold: mainNavsAfterRestart,
      wsTrace: coldWsTrace,
      events: restartEvents.slice(0, 30)
    }
    console.log(`  [${engine}:10-cold]`, JSON.stringify(coldSummary))

    // Phase B (warmed): warm /show/<session>/ from a separate HTTP client without touching the tab.
    const eventsBeforeWarm = restartEvents.length
    const warmResp = await fetch(showUrl)
    assert.equal(warmResp.status, 200, `separate HTTP warm failed (${warmResp.status})`)
    await warmResp.text()

    // Wait for the untouched open /show/ tab to reconnect (either via auto-reload or new socket).
    const warmDeadline = Date.now() + 20_000
    while (hmrSockets.length <= socketsBefore && mainNavsAfterRestart === 0 && Date.now() < warmDeadline) {
      await showPage.waitForTimeout(100)
    }
    const warmWsTrace = await showPage.evaluate(() => globalThis.__wsTrace ?? []).catch(() => [])
    console.log(
      `  [${engine}:10-warmed] sockets=${socketsBefore}->${hmrSockets.length} navs=${mainNavsAfterRestart}`,
      JSON.stringify({ wsTrace: warmWsTrace, events: restartEvents.slice(eventsBeforeWarm, eventsBeforeWarm + 40) })
    )
    assert(
      hmrSockets.length > socketsBefore || mainNavsAfterRestart > 0,
      "Open /show/ tab did not reconnect or auto-reload after warming restarted runtime"
    )
    await waitForText(showPage, "#restart-heading", "Before restart v1", 15_000)
    await showPage.waitForTimeout(500)

    collectShowErrors = true
    const targetFile = join(pageEntry.workspace, "src/pages/index.tsx")
    await writeFile(
      targetFile,
      [
        "export default function RestartOpenPage() {",
        "  return (",
        "    <main>",
        '      <h1 id="restart-heading">After restart v2</h1>',
        "    </main>",
        "  )",
        "}",
        ""
      ].join("\n"),
      "utf8"
    )

    // The open /show/ tab must follow the file edit without any user reload.
    await waitForText(showPage, "#restart-heading", "After restart v2", 20_000)
    assert.deepEqual(showErrors, { console: [], page: [], failed: [], bad: [] }, "post-restart errors on /show/")

    // The open /p/ tab returns cleanly after an ordinary reload.
    collectPublicErrors = true
    const reloadResp = await publicPage.reload({ waitUntil: "domcontentloaded", timeout: 30_000 })
    assert(reloadResp && reloadResp.status() === 200, `public reload failed (${reloadResp?.status()})`)
    await waitForText(publicPage, "#restart-heading", "After restart v2", 20_000)
    assert.deepEqual(publicErrors, { console: [], page: [], failed: [], bad: [] }, "post-restart errors on /p/ reload")
    console.log(`PASS ${engine}:10-restart-open-tab:show+public (sockets=${socketsBefore}->${hmrSockets.length} navs=${mainNavsAfterRestart})`)
  } catch (err) {
    const showBody = await showPage.evaluate(() => document.body?.innerText ?? "").catch(() => "<unreadable>")
    const pubBody = await publicPage.evaluate(() => document.body?.innerText ?? "").catch(() => "<unreadable>")
    const wsTrace = await showPage.evaluate(() => globalThis.__wsTrace ?? []).catch(() => [])
    console.error(`FAIL ${engine}:10-restart-open-tab`, {
      hmrSockets: hmrSockets.length,
      mainNavsAfterRestart,
      wsTrace,
      restartEvents: restartEvents.slice(0, 40),
      showBody: showBody.slice(0, 300),
      pubBody: pubBody.slice(0, 300),
      showErrors,
      publicErrors
    })
    throw err
  } finally {
    await Promise.allSettled([showCtx.close(), publicCtx.close()])
  }
}

async function checkStayOpen(browser, engine, url) {
  await openAndCheck(browser, `${engine}:9-stay-open:public`, url, async (page) => {
    await waitForText(page, "#stay-heading", "Shared page open one minute")
    await page.waitForTimeout(stayMs)
    await waitForText(page, "#stay-heading", "Shared page open one minute")
  })
}

const chromiumBrowser = await chromium.launch()
const webkitBrowser = await webkit.launch()

try {
  // Chromium: cases 1-7 on both /show/ and /p/, case 8 on /show/, case 10 open-tab restart.
  for (const [surface, pathKey] of [["show", "showPath"], ["public", "publicPath"]]) {
    await checkTemplate(chromiumBrowser, "chromium", surface, `${origin}${pages.template[pathKey]}`)
    await checkNpmPackages(chromiumBrowser, "chromium", surface, `${origin}${pages.npm_packages[pathKey]}`)
    await checkPlainHtml(chromiumBrowser, "chromium", surface, `${origin}${pages.plain_html[pathKey]}`)
    await checkPictures(chromiumBrowser, "chromium", surface, `${origin}${pages.pictures[pathKey]}`)
    await checkImportsAndWorker(chromiumBrowser, "chromium", surface, `${origin}${pages.imports_and_worker[pathKey]}`)
    await checkQueryParams(chromiumBrowser, "chromium", surface, `${origin}${pages.query_params[pathKey]}`)
    await checkApiHandler(chromiumBrowser, "chromium", surface, `${origin}${pages.api_handler[pathKey]}`)
  }
  await checkHmrInShow(chromiumBrowser, "chromium", pages.hmr_live)
  await checkRuntimeRestartOpenTabs(chromiumBrowser, "chromium", pages.restart_open)

  // WebKit: cases 1 and 6 on both /show/ and /p/.
  for (const [surface, pathKey] of [["show", "showPath"], ["public", "publicPath"]]) {
    await checkTemplate(webkitBrowser, "webkit", surface, `${origin}${pages.template[pathKey]}`)
    await checkQueryParams(webkitBrowser, "webkit", surface, `${origin}${pages.query_params[pathKey]}`)
  }

  // Case 9: shared page /p/... left open for a minute in Chromium and WebKit in parallel.
  const stayUrl = `${origin}${pages.stay_open.publicPath}`
  await Promise.all([
    checkStayOpen(chromiumBrowser, "chromium", stayUrl),
    checkStayOpen(webkitBrowser, "webkit", stayUrl)
  ])
  console.log("All Show Page browser checks passed (Chromium 1-9, WebKit 1, 6, 9).")
} finally {
  await Promise.allSettled([chromiumBrowser.close(), webkitBrowser.close()])
}
