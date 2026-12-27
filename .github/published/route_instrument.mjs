#!/usr/bin/env node
// Self-contained Chromium route instrument for Show Page runtime gate runs.
// Consumes an existing fixture.json ({ origin, pages: { pictures: { showPath, publicPath } } }).
// Measures all ASCII and Chinese-named route checks across /show and shared /p
// without aborting early, and emits only neutral counts/status JSON (no URLs or bodies).
import { readFile, writeFile } from "node:fs/promises"
import { createRequire } from "node:module"
import { resolve } from "node:path"
import { parseArgs } from "node:util"

const { values } = parseArgs({
  options: {
    manifest: { type: "string" },
    "playwright-from": { type: "string" },
    out: { type: "string" },
    "timeout-ms": { type: "string", default: "15000" },
    "allow-failures": { type: "boolean", default: false }
  }
})

if (!values.manifest) throw new Error("--manifest is required")
const timeoutMs = Number(values["timeout-ms"])
const manifest = JSON.parse(await readFile(values.manifest, "utf8"))
const origin = manifest?.origin
const pictures = manifest?.pages?.pictures
if (!origin || !pictures?.showPath || !pictures?.publicPath) {
  throw new Error("manifest must contain origin, pages.pictures.showPath, and pages.pictures.publicPath")
}

async function loadPlaywright() {
  if (values["playwright-from"]) {
    const req = createRequire(resolve(values["playwright-from"]))
    return req("playwright")
  }
  try {
    const req = createRequire(resolve(process.cwd(), "ui/package.json"))
    return req("playwright")
  } catch {
    return import("playwright")
  }
}

const { chromium } = await loadPlaywright()

async function waitForVisibleTexts(page, expectations, timeout) {
  try {
    await page.waitForFunction(
      (items) =>
        items.every(([selector, expected]) => {
          const el = document.querySelector(selector)
          if (!el) return false
          const style = getComputedStyle(el)
          if (style.display === "none" || style.visibility === "hidden") return false
          const rect = el.getBoundingClientRect()
          if (rect.width <= 0 || rect.height <= 0) return false
          return Boolean(el.innerText && el.innerText.includes(expected))
        }),
      expectations,
      { timeout }
    )
    return true
  } catch {
    return false
  }
}

async function runCase(browser, spec) {
  const context = await browser.newContext()
  await context.addInitScript(() => {
    const stub = {
      writeText: async () => undefined,
      readText: async () => "",
      write: async () => undefined,
      read: async () => []
    }
    try {
      Object.defineProperty(navigator, "clipboard", { value: stub, configurable: true })
    } catch {}
    const origExec = document.execCommand?.bind(document)
    if (origExec) {
      document.execCommand = (cmd, ...rest) =>
        String(cmd).toLowerCase() === "copy" ? true : origExec(cmd, ...rest)
    }
  })

  const page = await context.newPage()
  let consoleErrorCount = 0
  let pageErrorCount = 0
  let failedRequestCount = 0
  const badResponseStatuses = []
  let ignoringReloadAbort = false

  page.on("console", (msg) => {
    if (msg.type() === "error") consoleErrorCount += 1
  })
  page.on("pageerror", () => {
    pageErrorCount += 1
  })
  page.on("requestfailed", (req) => {
    const errText = req.failure()?.errorText ?? ""
    if (ignoringReloadAbort && (errText.includes("cancelled") || errText.includes("ERR_ABORTED"))) return
    failedRequestCount += 1
  })
  page.on("response", (res) => {
    if (res.status() >= 400) badResponseStatuses.push(res.status())
  })

  let navStatus = null
  let reloadStatus = null
  let textMatched = false
  let reloadTextMatched = spec.reload ? false : null
  let fetchTextMatched = spec.fetchExpect ? false : null
  let exceptionName = null

  try {
    const response = await page.goto(spec.url, { waitUntil: "domcontentloaded", timeout: Math.max(timeoutMs, 20_000) })
    navStatus = response ? response.status() : null
    if (navStatus === 200) {
      textMatched = await waitForVisibleTexts(page, spec.expectVisible, timeoutMs)
    }
    if (spec.reload && navStatus === 200 && textMatched) {
      ignoringReloadAbort = true
      try {
        const reloadResp = await page.reload({ waitUntil: "domcontentloaded", timeout: Math.max(timeoutMs, 20_000) })
        reloadStatus = reloadResp ? reloadResp.status() : null
      } finally {
        ignoringReloadAbort = false
      }
      if (reloadStatus === 200) {
        reloadTextMatched = await waitForVisibleTexts(page, spec.expectVisible, timeoutMs)
      }
    }
    if (spec.fetchExpect && navStatus === 200 && textMatched) {
      fetchTextMatched = await waitForVisibleTexts(page, spec.fetchExpect, timeoutMs)
    }
  } catch (err) {
    exceptionName = err instanceof Error ? err.name : "Error"
  } finally {
    await context.close()
  }

  const ok =
    exceptionName === null &&
    navStatus === 200 &&
    textMatched === true &&
    (spec.reload ? reloadStatus === 200 && reloadTextMatched === true : true) &&
    (spec.fetchExpect ? fetchTextMatched === true : true) &&
    consoleErrorCount === 0 &&
    pageErrorCount === 0 &&
    failedRequestCount === 0 &&
    badResponseStatuses.length === 0

  return {
    surface: spec.surface,
    case: spec.name,
    kind: spec.kind,
    ok,
    nav_status: navStatus,
    reload_status: reloadStatus,
    text_matched: textMatched,
    reload_text_matched: reloadTextMatched,
    fetch_text_matched: fetchTextMatched,
    console_error_count: consoleErrorCount,
    page_error_count: pageErrorCount,
    failed_request_count: failedRequestCount,
    bad_response_statuses: badResponseStatuses,
    ...(exceptionName ? { error_name: exceptionName } : {})
  }
}

const zhRoute = encodeURIComponent("页面")
const zhParam1 = encodeURIComponent("中文参数")
const zhParam2 = encodeURIComponent("中文二")

const specs = []
for (const [surface, pathKey] of [["show", "showPath"], ["shared", "publicPath"]]) {
  const baseUrl = `${origin}${pictures[pathKey]}`
  specs.push(
    {
      surface,
      name: "ascii_nav_1param",
      kind: "navigation",
      url: `${baseUrl}point?form=b`,
      expectVisible: [["#route-heading", "Own Route Point"], ["#route-form", "form=b"]],
      reload: false,
      fetchExpect: null
    },
    {
      surface,
      name: "ascii_nav_2params_reload",
      kind: "navigation",
      url: `${baseUrl}point?form=b&view=detail`,
      expectVisible: [["#route-heading", "Own Route Point"], ["#route-form", "form=b"], ["#route-view", "view=detail"]],
      reload: true,
      fetchExpect: null
    },
    {
      surface,
      name: "ascii_nav_slash",
      kind: "navigation",
      url: `${baseUrl}point/?form=c`,
      expectVisible: [["#route-heading", "Own Route Point"], ["#route-form", "form=c"]],
      reload: false,
      fetchExpect: null
    },
    {
      surface,
      name: "ascii_fetch",
      kind: "fetch",
      url: `${baseUrl}point?form=b&doFetch=1`,
      expectVisible: [["#route-heading", "Own Route Point"], ["#route-form", "form=b"]],
      reload: false,
      fetchExpect: [["#route-fetch", "fetched:200:b"]]
    },
    {
      surface,
      name: "zh_nav_reload",
      kind: "navigation",
      url: `${baseUrl}${zhRoute}?form=b&label=${zhParam1}`,
      expectVisible: [["#zh-route-heading", "中文页面路由"], ["#zh-route-form", "form=b"], ["#zh-route-label", "label=中文参数"]],
      reload: true,
      fetchExpect: null
    },
    {
      surface,
      name: "zh_nav_slash",
      kind: "navigation",
      url: `${baseUrl}${zhRoute}/?form=c&label=${zhParam2}`,
      expectVisible: [["#zh-route-heading", "中文页面路由"], ["#zh-route-form", "form=c"], ["#zh-route-label", "label=中文二"]],
      reload: false,
      fetchExpect: null
    },
    {
      surface,
      name: "zh_fetch",
      kind: "fetch",
      url: `${baseUrl}${zhRoute}?form=b&label=${zhParam1}&doFetch=1`,
      expectVisible: [["#zh-route-heading", "中文页面路由"], ["#zh-route-form", "form=b"], ["#zh-route-label", "label=中文参数"]],
      reload: false,
      fetchExpect: [["#zh-route-fetch", "fetched:200:b:中文参数"]]
    }
  )
}

const browser = await chromium.launch()
const cases = []
try {
  for (const spec of specs) {
    cases.push(await runCase(browser, spec))
  }
} finally {
  await browser.close()
}

const navCases = cases.filter((c) => c.kind === "navigation")
const fetchCases = cases.filter((c) => c.kind === "fetch")
const passed = cases.filter((c) => c.ok).length
const failed = cases.length - passed
const report = {
  engine: "chromium",
  total: cases.length,
  passed,
  failed,
  navigation_passed: navCases.filter((c) => c.ok).length,
  navigation_total: navCases.length,
  fetch_passed: fetchCases.filter((c) => c.ok).length,
  fetch_total: fetchCases.length,
  cases
}

const serialized = JSON.stringify(report, null, 2)
if (values.out) {
  await writeFile(values.out, `${serialized}\n`, "utf8")
}
console.log(serialized)
if (failed > 0 && !values["allow-failures"]) {
  process.exitCode = 1
}
