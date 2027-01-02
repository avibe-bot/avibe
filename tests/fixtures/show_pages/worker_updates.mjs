// The server observes the script check; a page fetch or a 200 alone cannot prove activation.
import assert from "node:assert/strict"
import { createRequire } from "node:module"
import { join } from "node:path"
import { setTimeout as sleep } from "node:timers/promises"

const { chromium, webkit } = createRequire(new URL("../../../ui/package.json", import.meta.url))("playwright")
const [, , origin, profiles] = process.argv
const gone = "/show/sesgone/"
const stranger = "/show/sesstranger/"
const live = "/show/seslive/"
const observations = async () => (await fetch(origin + "/observed")).json()

async function register(page, scope) {
  await page.evaluate(async scope => {
    await navigator.serviceWorker.register(scope + "worker.js", { scope, updateViaCache: "none" })
  }, scope)
  await page.waitForFunction(async scope =>
    (await navigator.serviceWorker.getRegistration(scope))?.active?.state === "activated", scope, { polling: 100 })
}

async function freshLoad(context, path, status) {
  const page = await context.newPage()
  const response = await page.goto(origin + path)
  assert.equal(response.status(), status)
  return page
}

async function reachesB(context, phase) {
  // A retiring controller can outlive its registration while old clients
  // remain. Check the fresh request at the server, not disposal of that object.
  const probe = gone + "fresh-" + phase
  const page = await freshLoad(context, probe, 404)
  assert.ok((await observations()).some(([path, , status]) => path === probe && status === 404))
  assert.equal(await page.evaluate(() => localStorage.getItem("profile")), "A")
  // A browser started again on its profile can still list the registration
  // for a moment after B has answered (seen once in WebKit). Wait as the first
  // phase does; one that stays is a failure, printed with what it still holds.
  const listed = () => page.evaluate(async () => {
    const registration = await navigator.serviceWorker.getRegistration()
    const state = worker => worker ? [worker.scriptURL, worker.state] : null
    return registration ? {
      active: state(registration.active), waiting: state(registration.waiting),
      installing: state(registration.installing), controlled: !!navigator.serviceWorker.controller,
    } : null
  })
  let still = await listed()
  for (let i = 0; i < 100 && still; i++) {
    await sleep(100)
    still = await listed()
  }
  if (still) {
    const updated = await page.evaluate(async () => {
      const registration = await navigator.serviceWorker.getRegistration()
      return registration ? registration.update().then(() => "checked", error => String(error)) : "gone"
    })
    await sleep(1000)
    console.error(phase, "registration still listed after 10 s", still, "update:", updated, "then:", await listed())
  }
  assert.equal(still, null)
  console.log(phase, "registration gone, B received", probe)
  await page.close()
}

async function checkEngine(engine) {
  const launch = () => engine.launchPersistentContext(join(profiles, engine.name()), { headless: true })
  await fetch(origin + "/A")
  let context = await launch()
  try {
    const seed = await freshLoad(context, "/seed", 200)
    await seed.evaluate(() => localStorage.setItem("profile", "A"))
    await register(seed, gone)
    await register(seed, stranger)
    const oldTab = await freshLoad(context, gone, 200)
    assert.equal(await oldTab.locator("body").innerText(), "old A")

    await fetch(origin + "/B")
    const first = await context.newPage()
    const firstResponse = await first.goto(origin + gone)
    const text = await first.locator("body").innerText()
    console.log(engine.name(), "first navigation", firstResponse.status(), text.slice(0, 60))
    assert.ok(text === "old A" || firstResponse.status() === 404)
    const checked = async () => (await observations()).some(([path]) => path === gone + "worker.js")
    for (let i = 0; i < 30 && !await checked(); i++) await sleep(100)
    const natural = await checked()
    if (!natural) {
      // Force only if no natural check arrived. This proves the mechanism, not its timing.
      await seed.evaluate(async scope => (await navigator.serviceWorker.getRegistration(scope))?.update(), gone)
    }
    const seen = await observations()
    console.log(engine.name(), natural ? "natural check" : "requested update", seen)
    assert.ok(seen.some(([path, header, status]) => path === gone + "worker.js" && header === "script" && status === 200))
    await seed.waitForFunction(async scope => !(await navigator.serviceWorker.getRegistration(scope)), gone, { polling: 100 })
    await reachesB(context, "tab-open")
    assert.equal(await oldTab.locator("body").innerText(), "old A")

    await seed.evaluate(async scope => {
      const registration = await navigator.serviceWorker.getRegistration(scope)
      await registration.update().catch(() => {}) // The 401 is checked at the server below.
    }, stranger)
    assert.ok((await observations()).some(([path, header, status]) =>
      path === stranger + "worker.js" && header === "script" && status === 401))
    const denied = await freshLoad(context, stranger, 200)
    assert.equal(await denied.locator("body").innerText(), "old A")
    await register(seed, live)
    const served = await freshLoad(context, live, 200)
    assert.equal(await served.locator("body").innerText(), "live B")
  } finally {
    await context.close()
  }
  context = await launch()
  try {
    await reachesB(context, "reopened")
    const served = await freshLoad(context, live, 200)
    assert.equal(await served.locator("body").innerText(), "live B")
    console.log(engine.name(), "retired with old tab open and after reopen; live worker retained")
  } finally {
    await context.close()
  }
}

for (const engine of [chromium, webkit]) {
  try {
    await checkEngine(engine)
  } catch (error) {
    console.error(engine.name(), error, await observations())
    process.exitCode = 1
  }
}
