#!/usr/bin/env node
// Drive real Chromium and WebKit against the real UI Server and Show Runtime.
import assert from "node:assert/strict"
import { readFile, writeFile } from "node:fs/promises"
import { request as httpRequest } from "node:http"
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
const { origin, remoteOrigin, restartUrl, headersUrl, pages } = manifest

async function installWildcardAccept(context) {
  await context.route("**/*", async (route) => {
    const req = route.request()
    if (!req.isNavigationRequest()) {
      await route.continue()
      return
    }
    const headers = { ...await req.allHeaders() }
    for (const key of Object.keys(headers)) {
      if (key.toLowerCase() === "accept") delete headers[key]
    }
    headers.accept = "*/*"
    await route.continue({ headers })
  })
}

async function readServerNavHeaders() {
  const res = await fetch(headersUrl)
  assert.equal(res.status, 200)
  return res.json()
}

async function openAndCheck(browser, label, url, check, { wildcardAccept = false } = {}) {
  const context = await browser.newContext()
  if (wildcardAccept) await installWildcardAccept(context)
  const page = await context.newPage()
  const consoleErrors = []
  const pageErrors = []
  const failedRequests = []
  const badResponses = []
  const seenUrls = []
  const hmrSockets = []
  let ignoringReloadAbort = false

  page.on("console", (msg) => {
    if (msg.type() === "error") consoleErrors.push(msg.text())
  })
  page.on("pageerror", (err) => {
    pageErrors.push(String(err))
  })
  page.on("requestfailed", (req) => {
    const errText = req.failure()?.errorText ?? "failed"
    if (ignoringReloadAbort && (errText.includes("cancelled") || errText.includes("ERR_ABORTED"))) return
    failedRequests.push(`${req.method()} ${req.url()} (${errText})`)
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

  const reloadCleanly = async () => {
    ignoringReloadAbort = true
    try {
      return await page.reload({ waitUntil: "domcontentloaded", timeout: 30_000 })
    } finally {
      ignoringReloadAbort = false
    }
  }

  try {
    const response = await page.goto(url, { waitUntil: "domcontentloaded", timeout: 30_000 })
    assert(response, `${label}: no main document response for ${url}`)
    assert.equal(response.status(), 200, `${label}: expected 200 for ${url}, got ${response.status()}`)
    await check(page, { seenUrls, hmrSockets, reloadCleanly })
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
  const publicCtx = await browser.newContext()
  const showPage = await showCtx.newPage()
  const publicPage = await publicCtx.newPage()

  const showErrors = { console: [], page: [], failed: [], bad: [] }
  const publicErrors = { console: [], page: [], failed: [], bad: [] }
  const hmrSockets = []
  let collectShowErrors = true
  let collectPublicErrors = true
  let trackNavs = false
  let mainNavsAfterRestart = 0

  const stripQuery = (raw) => {
    try { return new URL(raw).pathname } catch { return raw.split("?")[0] }
  }

  showPage.on("console", (msg) => { if (collectShowErrors && msg.type() === "error") showErrors.console.push(msg.text()) })
  showPage.on("pageerror", (err) => { if (collectShowErrors) showErrors.page.push(String(err)) })
  showPage.on("requestfailed", (req) => { if (collectShowErrors) showErrors.failed.push(`${req.method()} ${stripQuery(req.url())} (${req.failure()?.errorText ?? "failed"})`) })
  showPage.on("response", (res) => { if (collectShowErrors && res.status() >= 400) showErrors.bad.push(`${res.status()} ${res.request().method()} ${stripQuery(res.url())}`) })
  showPage.on("websocket", (ws) => { if (ws.url().includes("__vite_hmr")) hmrSockets.push(ws) })
  showPage.on("framenavigated", (frame) => { if (trackNavs && frame === showPage.mainFrame()) mainNavsAfterRestart += 1 })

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

    // End the runtime and start a fresh one while both tabs remain open, then
    // warm the page from a separate HTTP request (as when any tab opens it again).
    const socketsBefore = hmrSockets.length
    collectShowErrors = false
    collectPublicErrors = false
    trackNavs = true
    const restarted = await fetch(restartUrl, { method: "POST" })
    assert.equal(restarted.status, 200, `runtime restart endpoint failed (${restarted.status})`)

    const warmResp = await fetch(showUrl)
    assert.equal(warmResp.status, 200, `separate HTTP warm failed (${warmResp.status})`)
    await warmResp.text()

    // Wait for the untouched open /show/ tab to reconnect or auto-reload on its own.
    const warmDeadline = Date.now() + 20_000
    while (hmrSockets.length <= socketsBefore && mainNavsAfterRestart === 0 && Date.now() < warmDeadline) {
      await showPage.waitForTimeout(100)
    }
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

    // The open /show/ tab follows the file edit without any user reload.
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
    console.error(`FAIL ${engine}:10-restart-open-tab`, {
      hmrSockets: hmrSockets.length,
      mainNavsAfterRestart,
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

async function checkOwnRouteNavigation(browser, engine, surface, baseUrl, options = {}, tag = "11") {
  const verifyWire = async (label) => {
    if (!options.wildcardAccept) return
    const srv = await readServerNavHeaders()
    assert.equal(srv.accept, "*/*", `${label}: server must receive Accept: */*, got ${JSON.stringify(srv)}`)
    assert(
      srv.secFetchDest === "document" || srv.secFetchMode === "navigate",
      `${label}: server must receive browser Sec-Fetch navigation metadata, got ${JSON.stringify(srv)}`
    )
  }
  // Direct open with one parameter.
  await openAndCheck(browser, `${engine}:${tag}-route-1param:${surface}`, `${baseUrl}point?form=b`, async (page) => {
    await waitForText(page, "#route-heading", "Own Route Point")
    await waitForText(page, "#route-form", "form=b")
    await verifyWire(`${engine}:${tag}-route-1param:${surface}`)
  }, options)
  // Direct open with two parameters, then reload.
  await openAndCheck(browser, `${engine}:${tag}-route-2params-reload:${surface}`, `${baseUrl}point?form=b&view=detail`, async (page, { reloadCleanly }) => {
    await waitForText(page, "#route-heading", "Own Route Point")
    await waitForText(page, "#route-form", "form=b")
    await waitForText(page, "#route-view", "view=detail")
    await verifyWire(`${engine}:${tag}-route-2params:${surface}`)
    const reloadResp = await reloadCleanly()
    assert(reloadResp && reloadResp.status() === 200, `${engine}:${tag}-route-reload:${surface}: expected 200, got ${reloadResp?.status()}`)
    await waitForText(page, "#route-heading", "Own Route Point")
    await waitForText(page, "#route-form", "form=b")
    await waitForText(page, "#route-view", "view=detail")
    await verifyWire(`${engine}:${tag}-route-reload:${surface}`)
  }, options)
  // Direct open with trailing slash and parameter.
  await openAndCheck(browser, `${engine}:${tag}-route-slash:${surface}`, `${baseUrl}point/?form=c`, async (page) => {
    await waitForText(page, "#route-heading", "Own Route Point")
    await waitForText(page, "#route-form", "form=c")
    await verifyWire(`${engine}:${tag}-route-slash:${surface}`)
  }, options)
}

async function openRedirectSample(browser, url, { wildcardAccept = false } = {}) {
  const context = await browser.newContext()
  if (wildcardAccept) await installWildcardAccept(context)
  const page = await context.newPage()
  const pageErrors = []
  let firstResp = null
  page.on("pageerror", (err) => { pageErrors.push(String(err)) })
  page.on("response", (res) => {
    if (!firstResp && res.url() === url) {
      firstResp = {
        status: res.status(),
        location: res.headers()["location"] ?? "",
        contentType: (res.headers()["content-type"] ?? "").toLowerCase()
      }
    }
  })
  try {
    try {
      await page.goto(url, { waitUntil: "domcontentloaded", timeout: 30_000 })
    } catch (err) {
      // A server-side 302 to synthetic https://backend.test/... cannot resolve DNS in CI;
      // keep the captured 302 response once we already observed the redirect hop.
      if (!firstResp || firstResp.status !== 302) throw err
    }
    const serverHeaders = await readServerNavHeaders()
    assert.deepEqual(pageErrors, [], `page errors on ${url}`)
    return {
      status: firstResp?.status ?? 0,
      location: firstResp?.location ?? "",
      contentType: firstResp?.contentType ?? "",
      serverHeaders
    }
  } finally {
    await context.close()
  }
}

async function checkWildcardRedirectParity(browser, engine, kind, baseUrl, exactLocation) {
  const routes = [
    ["1param", `${baseUrl}point?form=b`],
    ["2params", `${baseUrl}point?form=b&view=detail`],
    ["slash", `${baseUrl}point/?form=c`]
  ]
  for (const [suffix, url] of routes) {
    const label = `${engine}:13-wildcard-${kind}-${suffix}`
    const htmlRes = await openRedirectSample(browser, url)
    const wildRes = await openRedirectSample(browser, url, { wildcardAccept: true })
    assert.equal(wildRes.serverHeaders.accept, "*/*", `${label}: server must receive Accept: */*, got ${JSON.stringify(wildRes.serverHeaders)}`)
    assert(
      wildRes.serverHeaders.secFetchDest === "document" || wildRes.serverHeaders.secFetchMode === "navigate",
      `${label}: server must receive browser Sec-Fetch navigation metadata, got ${JSON.stringify(wildRes.serverHeaders)}`
    )
    assert.equal(htmlRes.status, 302, `${label}: baseline text/html expected 302, got ${JSON.stringify(htmlRes)}`)
    assert.equal(wildRes.status, 302, `${label}: Accept:*/* expected 302 matching text/html, got ${JSON.stringify(wildRes)}`)
    if (exactLocation) {
      assert.equal(wildRes.location, htmlRes.location, `${label}: redirect Location mismatch (${wildRes.location} vs ${htmlRes.location})`)
    } else {
      const htmlTarget = new URL(htmlRes.location)
      const wildTarget = new URL(wildRes.location)
      assert.equal(wildTarget.origin + wildTarget.pathname, htmlTarget.origin + htmlTarget.pathname, `${label}: redirect target mismatch`)
      assert(wildTarget.searchParams.get("state"), `${label}: missing state param in wildcard redirect`)
    }
    console.log(`PASS ${label} (status=302 srv=${JSON.stringify(wildRes.serverHeaders)})`)
  }
}

async function checkOwnRouteFetch(browser, engine, surface, baseUrl) {
  await openAndCheck(browser, `${engine}:11-route-fetch:${surface}`, `${baseUrl}point?form=b&doFetch=1`, async (page) => {
    await waitForText(page, "#route-heading", "Own Route Point")
    await waitForText(page, "#route-form", "form=b")
    await waitForText(page, "#route-fetch", "fetched:200:b")
  })
}

async function checkRefusedAddressWindow(browser, engine, surface, baseUrl) {
  const url = `${baseUrl}src/item%5B1%5D.js`
  const label = `${engine}:12-refused-window:${surface}`
  const context = await browser.newContext({ acceptDownloads: true })
  const page = await context.newPage()
  const pageErrors = []
  const downloads = []

  page.on("pageerror", (err) => { pageErrors.push(String(err)) })
  page.on("download", (dl) => { downloads.push(dl.suggestedFilename()) })

  try {
    const response = await page.goto(url, { waitUntil: "domcontentloaded", timeout: 30_000 })
    assert(response, `${label}: no document response for ${url}`)
    assert.equal(response.status(), 404, `${label}: expected 404 for ${url}, got ${response.status()}`)
    const contentType = (response.headers()["content-type"] ?? "").toLowerCase()
    assert(contentType.includes("text/html"), `${label}: expected text/html content-type, got ${JSON.stringify(contentType)}`)
    assert.deepEqual(downloads, [], `${label}: browser triggered a download instead of showing a readable page`)
    const { heading, bodyText } = await page.evaluate(() => ({
      heading: (document.querySelector("h1")?.textContent ?? "").trim(),
      bodyText: (document.body?.innerText ?? "").trim()
    }))
    assert(heading.length > 0 && bodyText.length > 0, `${label}: expected readable error page, got heading=${JSON.stringify(heading)} body=${JSON.stringify(bodyText)}`)
    assert.deepEqual(pageErrors, [], `${label}: page errors on ${url}`)
    console.log(`PASS ${label} (${url})`)
  } catch (err) {
    const bodyText = await page.evaluate(() => document.body?.innerText ?? "").catch(() => "<unreadable>")
    console.error(`FAIL ${label} (${url})`, { downloads, pageErrors, bodyText: bodyText.slice(0, 300) })
    throw err
  } finally {
    await context.close()
  }
}

async function checkStayOpen(browser, engine, url) {
  await openAndCheck(browser, `${engine}:9-stay-open:public`, url, async (page) => {
    await waitForText(page, "#stay-heading", "Shared page open one minute")
    await page.waitForTimeout(stayMs)
    await waitForText(page, "#stay-heading", "Shared page open one minute")
  })
}

async function checkApiDataSaveNoReload(browser, engine, pageEntry) {
  const url = `${origin}${pageEntry.showPath}`
  const label = `${engine}:14-api-data-save:show`
  const ctxA = await browser.newContext()
  const ctxB = await browser.newContext()
  const pageA = await ctxA.newPage()
  const pageB = await ctxB.newPage()
  const errsA = { console: [], page: [], failed: [], bad: [] }
  const errsB = { console: [], page: [], failed: [], bad: [] }
  const socketsA = []
  const socketsB = []
  let navsA = 0
  let navsB = 0

  const attach = (page, errs, sockets, onNav) => {
    page.on("console", (msg) => { if (msg.type() === "error") errs.console.push(msg.text()) })
    page.on("pageerror", (err) => { errs.page.push(String(err)) })
    page.on("requestfailed", (req) => { errs.failed.push(`${req.method()} ${req.url()} (${req.failure()?.errorText ?? "failed"})`) })
    page.on("response", (res) => { if (res.status() >= 400) errs.bad.push(`${res.status()} ${res.request().method()} ${res.url()}`) })
    page.on("websocket", (ws) => { if (ws.url().includes("__vite_hmr")) sockets.push(ws) })
    page.on("framenavigated", (frame) => { if (frame === page.mainFrame()) onNav() })
  }
  attach(pageA, errsA, socketsA, () => { navsA += 1 })
  attach(pageB, errsB, socketsB, () => { navsB += 1 })

  try {
    const [respA, respB] = await Promise.all([
      pageA.goto(url, { waitUntil: "domcontentloaded", timeout: 30_000 }),
      pageB.goto(url, { waitUntil: "domcontentloaded", timeout: 30_000 })
    ])
    assert(respA && respA.status() === 200, `${label}: tab A load failed (${respA?.status()})`)
    assert(respB && respB.status() === 200, `${label}: tab B load failed (${respB?.status()})`)
    await Promise.all([
      waitForText(pageA, "#data-heading", "Data Save v1"),
      waitForText(pageB, "#data-heading", "Data Save v1")
    ])

    const deadline = Date.now() + 10_000
    while ((socketsA.length === 0 || socketsB.length === 0) && Date.now() < deadline) {
      await pageA.waitForTimeout(100)
    }
    assert(socketsA.length > 0 && socketsB.length > 0, `${label}: expected HMR WebSockets on both tabs`)
    await pageA.waitForTimeout(300)

    navsA = 0
    navsB = 0
    await Promise.all([
      pageA.evaluate(() => { window.__dataSaveMarker = "same-document" }),
      pageB.evaluate(() => { window.__dataSaveMarker = "same-document" })
    ])

    await pageA.fill("#draft-input", "half-typed-by-person-a")
    await pageB.fill("#draft-input", "half-typed-by-person-b")

    // Tab A writes into workspace-root data/ via its own api/ handler.
    await pageA.click("#save-btn")
    await waitForText(pageA, "#saved-items", "saved-from-page", 15_000)

    // Wait past the 1s consumer-fallback scan window to ensure neither tab reloads.
    await pageA.waitForTimeout(1_500)

    assert.equal(await pageA.evaluate(() => window.__dataSaveMarker), "same-document", `${label}: tab A reloaded after api/ write`)
    assert.equal(await pageB.evaluate(() => window.__dataSaveMarker), "same-document", `${label}: tab B reloaded after api/ write`)
    assert.equal(navsA, 0, `${label}: unexpected navigation on tab A (${navsA})`)
    assert.equal(navsB, 0, `${label}: unexpected navigation on tab B (${navsB})`)
    assert.equal(await pageA.inputValue("#draft-input"), "half-typed-by-person-a", `${label}: tab A lost typed input`)
    assert.equal(await pageB.inputValue("#draft-input"), "half-typed-by-person-b", `${label}: tab B lost typed input`)

    // Tab B fetches the newly saved data without losing its own typed draft.
    await pageB.click("#refresh-btn")
    await waitForText(pageB, "#saved-items", "saved-from-page", 15_000)
    assert.equal(await pageB.inputValue("#draft-input"), "half-typed-by-person-b", `${label}: tab B lost typed input after fetch`)

    // Editing src/ must still update both open tabs live.
    const indexPath = join(pageEntry.workspace, "src/pages/index.tsx")
    const beforeSource = await readFile(indexPath, "utf8")
    await writeFile(indexPath, beforeSource.replace("Data Save v1", "Data Save v2"), "utf8")
    await Promise.all([
      waitForText(pageA, "#data-heading", "Data Save v2", 20_000),
      waitForText(pageB, "#data-heading", "Data Save v2", 20_000)
    ])

    // Direct HTTP requests to workspace-root data/ must return 404 on both private
    // /show/ and shared /p/, while api/, public/data/, and src/data/ remain readable.
    const originUrl = new URL(origin)
    const rawGet = (rawPath) => new Promise((resolveReq, rejectReq) => {
      const req = httpRequest(
        { hostname: originUrl.hostname, port: originUrl.port, method: "GET", path: rawPath },
        (res) => {
          const chunks = []
          res.on("data", (chunk) => chunks.push(chunk))
          res.on("end", () => resolveReq({ status: res.statusCode ?? 0, body: Buffer.concat(chunks).toString("utf8") }))
        }
      )
      req.on("error", rejectReq)
      req.end()
    })
    const secretAbs = join(pageEntry.workspace, "data/notes.json").replaceAll("\\", "/").replace(/^\/+/, "")
    const deniedSuffixes = [
      "data/notes.json",
      "data/notes.json?raw",
      "data/notes.json?import",
      "data/notes.json?url",
      "Data/notes.json",
      "%64ata/notes.json",
      "data%2Fnotes.json",
      "src/../data/notes.json",
      "src/..%2Fdata/notes.json",
      `@fs/${secretAbs}`,
      ...(process.platform !== "win32" ? ["leak-data.json"] : [])
    ]
    for (const [surface, basePath] of [["show", pageEntry.showPath], ["public", pageEntry.publicPath]]) {
      for (const suffix of deniedSuffixes) {
        const res = await rawGet(`${basePath}${suffix}`)
        assert.equal(res.status, 404, `${label}:${surface}: expected 404 for ${suffix}, got ${res.status}`)
        assert(!res.body.includes("saved-from-page"), `${label}:${surface}: body leaked data for ${suffix}`)
      }
      const apiRes = await rawGet(`${basePath}api/notes`)
      assert.equal(apiRes.status, 200, `${label}:${surface}: expected 200 for api/notes`)
      assert(apiRes.body.includes("saved-from-page"), `${label}:${surface}: api/notes missing saved data`)

      const pubRes = await rawGet(`${basePath}data/pub.json`)
      assert.equal(pubRes.status, 200, `${label}:${surface}: expected 200 for public/data/pub.json`)
      assert(pubRes.body.includes("pub-data-ok"), `${label}:${surface}: public/data/pub.json mismatch`)

      const srcRes = await rawGet(`${basePath}src/data/label.ts`)
      assert.equal(srcRes.status, 200, `${label}:${surface}: expected 200 for src/data/label.ts`)
      assert(srcRes.body.includes("Data Save v1"), `${label}:${surface}: src/data/label.ts mismatch`)
    }

    assert.deepEqual(errsA, { console: [], page: [], failed: [], bad: [] }, `${label}: errors on tab A`)
    assert.deepEqual(errsB, { console: [], page: [], failed: [], bad: [] }, `${label}: errors on tab B`)
    console.log(`PASS ${label} (${url})`)
  } finally {
    await Promise.allSettled([ctxA.close(), ctxB.close()])
  }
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
  await checkApiDataSaveNoReload(chromiumBrowser, "chromium", pages.api_data_save)
  await checkRuntimeRestartOpenTabs(chromiumBrowser, "chromium", pages.restart_open)

  // WebKit: cases 1 and 6 on both /show/ and /p/.
  for (const [surface, pathKey] of [["show", "showPath"], ["public", "publicPath"]]) {
    await checkTemplate(webkitBrowser, "webkit", surface, `${origin}${pages.template[pathKey]}`)
    await checkQueryParams(webkitBrowser, "webkit", surface, `${origin}${pages.query_params[pathKey]}`)
  }

  // Case 11 navigation (direct 1-param, 2-param + reload, trailing slash) in Chromium and WebKit.
  for (const [browser, engine] of [[chromiumBrowser, "chromium"], [webkitBrowser, "webkit"]]) {
    for (const [surface, pathKey] of [["show", "showPath"], ["public", "publicPath"]]) {
      await checkOwnRouteNavigation(browser, engine, surface, `${origin}${pages.own_routes[pathKey]}`)
    }
  }

  // Case 11 fetch + Case 12 not-found window check in Chromium and WebKit.
  const routeAndNotFoundFailures = []
  for (const [browser, engine] of [[chromiumBrowser, "chromium"], [webkitBrowser, "webkit"]]) {
    for (const [surface, pathKey] of [["show", "showPath"], ["public", "publicPath"]]) {
      try {
        await checkOwnRouteFetch(browser, engine, surface, `${origin}${pages.own_routes[pathKey]}`)
      } catch (err) {
        routeAndNotFoundFailures.push(`${engine}:11-route-fetch:${surface}: ${err instanceof Error ? err.message : String(err)}`)
      }
      try {
        await checkRefusedAddressWindow(browser, engine, surface, `${origin}${pages.template[pathKey]}`)
      } catch (err) {
        routeAndNotFoundFailures.push(`${engine}:12-refused-window:${surface}: ${err instanceof Error ? err.message : String(err)}`)
      }
    }
  }
  assert.deepEqual(routeAndNotFoundFailures, [], "Route fetch or not-found window checks failed")

  // Case 13: same route openings as Case 11 with Accept: */* and the browser's
  // own Sec-Fetch headers across /show, public /p, limited /p, and signed-out /show.
  const wildcardFailures = []
  for (const [browser, engine] of [[chromiumBrowser, "chromium"], [webkitBrowser, "webkit"]]) {
    for (const [surface, pathKey] of [["show", "showPath"], ["public", "publicPath"]]) {
      try {
        await checkOwnRouteNavigation(
          browser,
          engine,
          surface,
          `${origin}${pages.own_routes[pathKey]}`,
          { wildcardAccept: true },
          "13-wildcard"
        )
      } catch (err) {
        wildcardFailures.push(`${engine}:13-wildcard:${surface}: ${err instanceof Error ? err.message : String(err)}`)
      }
    }
    try {
      await checkWildcardRedirectParity(browser, engine, "limited", `${remoteOrigin}${pages.limited_routes.publicPath}`, false)
    } catch (err) {
      wildcardFailures.push(`${engine}:13-wildcard:limited: ${err instanceof Error ? err.message : String(err)}`)
    }
    try {
      await checkWildcardRedirectParity(browser, engine, "signed-out", `${remoteOrigin}${pages.own_routes.showPath}`, true)
    } catch (err) {
      wildcardFailures.push(`${engine}:13-wildcard:signed-out: ${err instanceof Error ? err.message : String(err)}`)
    }
  }
  assert.deepEqual(wildcardFailures, [], "Wildcard Accept navigation parity checks failed")

  // Case 9: shared page /p/... left open for a minute in Chromium and WebKit in parallel.
  const stayUrl = `${origin}${pages.stay_open.publicPath}`
  await Promise.all([
    checkStayOpen(chromiumBrowser, "chromium", stayUrl),
    checkStayOpen(webkitBrowser, "webkit", stayUrl)
  ])
  console.log("All Show Page browser checks passed (Chromium 1-14, WebKit 1, 6, 9, 11-13).")
} finally {
  await Promise.allSettled([chromiumBrowser.close(), webkitBrowser.close()])
}
