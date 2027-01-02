// A real Show Page of a real Avibe, behind a line that is cut. node show-line-cut.mjs chromium|webkit
import { execFileSync } from "node:child_process"
import { mkdirSync, rmSync, writeFileSync } from "node:fs"
import net from "node:net"
import { dirname, join, resolve } from "node:path"
import * as playwright from "@playwright/test"

const engine = process.argv[2]
const vibe = (...args) => execFileSync(process.env.VIBE, args, { encoding: "utf8", stdio: ["ignore", "pipe", "inherit"] })
const sid = execFileSync(join(dirname(process.env.VIBE), "python"), [resolve("show-session.py")], { encoding: "utf8", stdio: ["ignore", "pipe", "inherit"] }).trim().split("\n").at(-1)
console.log(vibe("show", "path", "--session-id", sid).slice(0, 600))
const root = join(process.env.AVIBE_HOME, "show", sid)
rmSync(join(root, "src"), { recursive: true, force: true })
mkdirSync(join(root, "src"), { recursive: true })
writeFileSync(join(root, "index.html"), '<!doctype html><html><head></head><body><div id="root"></div><script type="module" src="/src/main.tsx"></script></body></html>')
writeFileSync(join(root, "src/main.tsx"), 'import { createRoot } from "react-dom/client"\nimport App from "./App"\ncreateRoot(document.getElementById("root")!).render(<App />)\n')
const app = (word) => writeFileSync(join(root, "src/App.tsx"), `import { useState } from "react"\nexport default function App() {\n  const [text, setText] = useState("")\n  return <main style={{ height: 4000 }}><h1 id="word">${word}</h1><textarea id="his" value={text} onChange={(e) => setText(e.target.value)} /></main>\n}\n`)
app("one")

let down = false
const lines = new Set()
const proxy = net.createServer((near) => {
  if (down) return near.destroy()
  const far = net.connect(5123, "127.0.0.1")
  near.pipe(far).pipe(near)
  for (const s of [near, far]) { lines.add(s); s.on("error", () => {}); s.on("close", () => { lines.delete(s); near.destroy(); far.destroy() }) }
})
await new Promise((done) => proxy.listen(0, "127.0.0.1", done))
const url = `http://127.0.0.1:${proxy.address().port}/show/${sid}/`

const browser = await playwright[engine].launch()
const page = await browser.newPage()
let loads = 0
page.on("load", () => { loads += 1 })
const sockets = []
page.on("websocket", (ws) => { if (ws.url().includes("__vite_hmr")) sockets.push(ws) })
const wait = (ms) => new Promise((done) => setTimeout(done, ms))
const cut = async (ms, meanwhile) => { down = true; for (const s of lines) s.destroy(); await meanwhile?.(); await wait(ms); down = false }
const failures = []
const hold = async (name, want) => {
  const got = { loads, text: await page.locator("#his").inputValue(), title: await page.locator("#word").innerText(), y: await page.evaluate(() => Math.round(scrollY)), sockets: sockets.length, open: sockets.filter((s) => !s.isClosed()).length }
  const ok = Object.entries(want).every(([k, v]) => got[k] === v)
  console.log(`${ok ? "ok  " : "RED "} ${engine} ${name}`, JSON.stringify(got), ok ? "" : `wanted ${JSON.stringify(want)}`)
  if (!ok) failures.push(name)
}
let telling = false
const t0 = Date.now()
const tell = (...words) => { if (telling) console.log("   ", ((Date.now() - t0) / 1000).toFixed(1), ...words) }
page.on("response", async (answer) => {
  const path = new URL(answer.url()).pathname
  if (!telling || !(path === `/show/${sid}/` || path.endsWith("/@vite/client"))) return
  const body = await answer.text().catch(() => "")
  tell("answer", answer.request().resourceType(), path.slice(-14), answer.status(), "recovery", answer.headers()["x-avibe-show-recovery"] ?? "-", "stamp", /"contentStamp":"([^"]*)"/.exec(body)?.[1] ?? "-", "token", /const wsToken = "([^"]+)"/.exec(body)?.[1] ?? "-", "is now", await page.evaluate(() => window.__AVIBE_SHOW__?.contentStamp).catch(() => "?"))
})
page.on("websocket", (ws) => {
  if (!ws.url().includes("__vite_hmr")) return
  tell("socket", ws.url().slice(-22))
  ws.on("framereceived", ({ payload }) => tell("message", String(payload).slice(0, 220)))
  ws.on("close", () => tell("socket closed", ws.url().slice(-22)))
})
page.on("load", () => tell("LOAD"))
page.on("console", (m) => tell("console", m.text().slice(0, 200)))
await page.goto(url, { waitUntil: "load", timeout: 90_000 })
await page.locator("#his").fill("what he typed", { timeout: 60_000 })
await page.evaluate(() => scrollTo(0, 900))
await wait(3_000)
loads = 1
console.log(`the repaired script is ${(await page.content()).includes("function renewToken(run)") ? "IN" : "not in"} the page; stamp ${await page.evaluate(() => window.__AVIBE_SHOW__?.contentStamp)}`)
const kept = { loads: 1, text: "what he typed", y: 900, open: 1 }
await hold("before", { ...kept, title: "one" })
await cut(100); await wait(6_000)
await hold("cut for a blink", { ...kept, title: "one" })
await cut(8_000); await wait(18_000)
await hold("cut for eight seconds", { ...kept, title: "one" })
app("two"); await wait(6_000)
await hold("an edit comes hot, over the new socket", { ...kept, title: "two" })
await cut(3_000); await wait(12_000)
await hold("cut again after the hot edit", { ...kept, title: "two" })
const files = () => execFileSync("sh", ["-c", `cd ${root} && find index.html src -exec stat -c '%y %s %n' {} +`], { encoding: "utf8" })
const earlier = files()
telling = true
await cut(500, async () => { console.log(vibe("restart").slice(0, 200)) }); await wait(75_000)
telling = false
console.log(earlier === files() ? "the files are the same" : `FILES BEFORE\n${earlier}AFTER\n${files()}`)
await hold("Avibe was started again", { ...kept, title: "two" })
app("three"); await wait(8_000)
await hold("an edit comes hot after that too", { ...kept, title: "three" })
await cut(3_000, () => app("four")); await wait(15_000)
await hold("an edit made while the line was cut is there", { loads: 2, title: "four" })
await browser.close(); proxy.close()
console.log(failures.length ? `RED: ${failures.join("; ")}` : "ALL AS WANTED")
process.exit(failures.length ? 1 : 0)
