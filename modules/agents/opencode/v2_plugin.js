import { AsyncLocalStorage } from "node:async_hooks"
import { createHash } from "node:crypto"
import { mkdirSync, readFileSync, realpathSync, renameSync, writeFileSync } from "node:fs"
import { join } from "node:path"

const PLUGIN_ID = "avibe-opencode-runtime-v2"
const AVAILABLE_SKILLS_RE = /<available_skills>[\s\S]*?<\/available_skills>/g
const SCRUBBED_ENV_KEYS = ["OPENCODE_PASSWORD", "OPENCODE_SERVER_PASSWORD"]
const HUB_ALLOWED_HEADERS = ["anthropic-beta", "anthropic-version", "openai-beta", "accept", "content-type"]
const LOOPBACK_HOSTS = new Set(["127.0.0.1", "localhost", "::1", "[::1]"])
const toolSessionLocal = new AsyncLocalStorage()
const parentCache = new Map()

function loadHubProjection() {
  const raw = process.env.OPENCODE_CONFIG_CONTENT || ""
  if (!raw) throw new Error("Avibe Model Hub config content is missing")
  const cfg = JSON.parse(raw)
  const providers = cfg && typeof cfg === "object" && cfg.provider && typeof cfg.provider === "object" ? cfg.provider : null
  if (!providers) throw new Error("Avibe Model Hub providers are missing")
  const projection = {}
  for (const [pid, pcfg] of Object.entries(providers)) {
    if (!pcfg || typeof pcfg !== "object") continue
    const opts = pcfg.options && typeof pcfg.options === "object" ? pcfg.options : {}
    const baseURL = String(opts.baseURL || "").replace(/\/+$/, "")
    const apiKey = String(opts.apiKey || "")
    if (!baseURL || !apiKey) throw new Error(`Avibe Model Hub missing endpoint or token for ${pid}`)
    const parsed = new URL(baseURL)
    if (parsed.protocol !== "http:" || !LOOPBACK_HOSTS.has(parsed.hostname)) {
      throw new Error(`Avibe Model Hub refused non-loopback endpoint for ${pid}`)
    }
    const models = {}
    const rawModels = pcfg.models && typeof pcfg.models === "object" ? pcfg.models : {}
    for (const [mid, mcfg] of Object.entries(rawModels)) {
      const hdrs = mcfg && typeof mcfg === "object" && mcfg.headers && typeof mcfg.headers === "object" ? mcfg.headers : {}
      models[mid] = {
        routeHeader: typeof hdrs["x-avibe-opencode-route"] === "string" ? hdrs["x-avibe-opencode-route"] : "",
      }
    }
    projection[pid] = { baseURL, origin: parsed.origin, apiKey, models }
  }
  if (Object.keys(projection).length === 0) throw new Error("Avibe Model Hub projection is empty")
  return projection
}

function readBindings(path) {
  if (!path) throw new Error("Avibe blocked shell execution: caller context path is missing")
  let raw
  try {
    raw = readFileSync(path, "utf8")
  } catch (err) {
    throw new Error(`Avibe blocked shell execution: caller context bindings unavailable (${err && err.code ? err.code : "read_error"})`)
  }
  let parsed
  try {
    parsed = JSON.parse(raw)
  } catch {
    throw new Error("Avibe blocked shell execution: caller context bindings are invalid")
  }
  if (!parsed || typeof parsed !== "object" || !parsed.sessions || typeof parsed.sessions !== "object") {
    throw new Error("Avibe blocked shell execution: caller context bindings are malformed")
  }
  return parsed.sessions
}

function isBindingExpired(entry) {
  if (!entry || typeof entry !== "object") return true
  if (typeof entry.expires_at !== "string" || !entry.expires_at) return false
  const expiresAt = Date.parse(entry.expires_at)
  return !Number.isFinite(expiresAt) || Date.now() >= expiresAt
}

async function resolveBinding(ctx, sessionID) {
  const path = process.env.AVIBE_OPENCODE_CALLER_CONTEXT_PATH || ""
  const expectedGen = process.env.AVIBE_OPENCODE_GENERATION_ID || ""
  if (!expectedGen) {
    throw new Error("Avibe blocked shell execution: generation identity is missing")
  }
  if (!sessionID) {
    throw new Error("Avibe blocked shell execution: session attribution is missing")
  }
  const bindings = readBindings(path)
  const visited = new Set()
  let current = sessionID
  for (let depth = 0; depth < 8 && current; depth++) {
    if (visited.has(current)) {
      throw new Error("Avibe blocked shell execution: session parentage cycle detected")
    }
    visited.add(current)
    if (Object.prototype.hasOwnProperty.call(bindings, current)) {
      const entry = bindings[current]
      if (
        !entry ||
        typeof entry !== "object" ||
        !entry.env ||
        typeof entry.env !== "object" ||
        typeof entry.generation_id !== "string" ||
        entry.generation_id !== expectedGen ||
        isBindingExpired(entry)
      ) {
        throw new Error(`Avibe blocked shell execution: caller context binding for ${current} is expired or mismatched`)
      }
      return entry
    }
    let parentID = parentCache.get(current)
    if (parentID === undefined) {
      if (!ctx || !ctx.session || typeof ctx.session.get !== "function") {
        throw new Error(`Avibe blocked shell execution: cannot verify child session parentage for ${current}`)
      }
      let res
      try {
        res = await ctx.session.get({ sessionID: current })
      } catch {
        throw new Error(`Avibe blocked shell execution: failed to verify child session parentage for ${current}`)
      }
      const data = res && typeof res === "object" ? (res.data && typeof res.data === "object" ? res.data : res) : null
      if (!data) {
        throw new Error(`Avibe blocked shell execution: session lookup returned no data for ${current}`)
      }
      parentID = typeof data.parentID === "string" ? data.parentID : ""
      if (parentID) {
        parentCache.set(current, parentID)
        if (parentCache.size > 512) parentCache.delete(parentCache.keys().next().value)
      }
    }
    current = parentID
  }
  throw new Error(`Avibe blocked shell execution: no active caller context binding for ${sessionID}`)
}

function resolveExactHubTurnHeader(e, pid, mid, staticRouteHeader) {
  if (!e || e.kind !== "primary") return ""
  const sessionID = typeof e.sessionID === "string" ? e.sessionID : ""
  if (!sessionID || !staticRouteHeader) return ""
  const expectedGen = process.env.AVIBE_OPENCODE_GENERATION_ID || ""
  const path = process.env.AVIBE_OPENCODE_CALLER_CONTEXT_PATH || ""
  if (!expectedGen || !path) return ""
  let staticRouteId = ""
  try {
    const parsed = JSON.parse(staticRouteHeader)
    staticRouteId =
      parsed && typeof parsed === "object" && typeof parsed.avibe_route_id === "string"
        ? parsed.avibe_route_id
        : ""
  } catch {
    return ""
  }
  if (!staticRouteId) return ""
  let bindings
  try {
    bindings = readBindings(path)
  } catch {
    return ""
  }
  // Exact session only: never walk up parentID, so subagent child requests
  // stay untracked (empty turn id) and cannot credit or cut the parent Turn.
  if (!Object.prototype.hasOwnProperty.call(bindings, sessionID)) return ""
  const entry = bindings[sessionID]
  if (
    !entry ||
    typeof entry !== "object" ||
    entry.released_at ||
    typeof entry.generation_id !== "string" ||
    entry.generation_id !== expectedGen ||
    typeof entry.expires_at !== "string" ||
    !entry.expires_at ||
    isBindingExpired(entry)
  ) {
    return ""
  }
  const ht = entry.hub_turn
  if (!ht || typeof ht !== "object") return ""
  if (
    typeof ht.route_id !== "string" ||
    !ht.route_id ||
    typeof ht.turn_id !== "string" ||
    !ht.turn_id ||
    ht.route_id !== staticRouteId ||
    ht.provider_id !== pid ||
    ht.model_id !== mid
  ) {
    return ""
  }
  const agent = typeof e.agent === "string" ? e.agent : ""
  if (typeof ht.agent === "string" && ht.agent && ht.agent !== agent) return ""
  return JSON.stringify({ avibe_route_id: ht.route_id, avibe_turn_id: ht.turn_id })
}

function scrubPasswords(env) {
  if (!env || typeof env !== "object") return
  for (const key of SCRUBBED_ENV_KEYS) delete env[key]
}

function writeReadyMarker(ctx, hubMode) {
  const readyDir = process.env.AVIBE_OPENCODE_PLUGIN_READY_DIR || ""
  const generationID = process.env.AVIBE_OPENCODE_GENERATION_ID || ""
  if (!readyDir || !generationID) return
  const loc = ctx && ctx.location ? ctx.location : {}
  const directory = String(loc.directory || (ctx && ctx.directory) || "")
  let canonical = String((loc.project && loc.project.canonical) || directory)
  try {
    if (directory) canonical = realpathSync(directory)
  } catch {
    // keep resolved canonical fallback
  }
  mkdirSync(readyDir, { recursive: true, mode: 0o700 })
  const payload = JSON.stringify({
    plugin_id: PLUGIN_ID,
    generation_id: generationID,
    directory,
    canonical,
    hub_mode: Boolean(hubMode),
  })
  for (const key of new Set([directory, canonical].filter(Boolean))) {
    const digest = createHash("sha256").update(key).digest("hex")
    const target = join(readyDir, `${digest}.json`)
    const tmp = join(readyDir, `.${digest}.${process.pid}.${Date.now()}.tmp`)
    writeFileSync(tmp, payload, { encoding: "utf8", mode: 0o600 })
    renameSync(tmp, target)
  }
}

export default {
  id: PLUGIN_ID,
  async setup(ctx) {
    const hubMode = process.env.AVIBE_OPENCODE_MODEL_HUB === "1"

    await ctx.tool.transform((ed) => {
      ed.remove("question")
      ed.remove("skill")
      for (const tool of ed.list()) {
        if (!tool || !tool.id) continue
        ed.update(tool.id, (target) => {
          if (typeof target.execute !== "function") return
          const prev = target.execute
          target.execute = (input, toolCtx) => {
            const sid = toolCtx && typeof toolCtx.sessionID === "string" ? toolCtx.sessionID : ""
            return sid ? toolSessionLocal.run(sid, () => prev(input, toolCtx)) : prev(input, toolCtx)
          }
        })
      }
    })

    await ctx.skill.transform((ed) => {
      for (const skill of ed.list()) {
        if (skill && skill.id) ed.remove(skill.id)
      }
    })

    await ctx.session.hook("context", (e) => {
      if (!e || !Array.isArray(e.system)) return
      const next = []
      for (const part of e.system) {
        if (typeof part === "string") {
          const cleaned = part.replace(AVAILABLE_SKILLS_RE, "").trim()
          if (cleaned) next.push(cleaned)
        } else if (part && typeof part === "object" && typeof part.text === "string") {
          const cleaned = part.text.replace(AVAILABLE_SKILLS_RE, "").trim()
          if (cleaned) next.push({ ...part, text: cleaned })
        } else {
          next.push(part)
        }
      }
      const readyDir = process.env.AVIBE_OPENCODE_PLUGIN_READY_DIR || ""
      const sid = typeof e.sessionID === "string" ? e.sessionID : ""
      if (readyDir && sid) {
        try {
          const sysPath = join(readyDir, `sys_${createHash("sha256").update(sid).digest("hex")}.txt`)
          const sysText = readFileSync(sysPath, "utf8").trim()
          if (sysText) next.push({ type: "text", text: sysText })
        } catch {
          // no per-turn system prompt for this session
        }
      }
      e.system.splice(0, e.system.length, ...next)
    })

    await ctx.shell.hook("create.before", async (e) => {
      if (!e) return
      e.env = e.env || {}
      scrubPasswords(e.env)
      const sid = (typeof e.sessionID === "string" && e.sessionID) || toolSessionLocal.getStore()
      const binding = await resolveBinding(ctx, typeof sid === "string" ? sid : "")
      for (const [k, v] of Object.entries(binding.env)) {
        if (typeof k === "string" && typeof v === "string") {
          if (v.length > 0 || k === "AVIBE_BUILTIN_SKILLS_ROOT") e.env[k] = v
        }
      }
      scrubPasswords(e.env)
    })

    if (hubMode) {
      const projection = loadHubProjection()
      await ctx.provider.transform((ed) => {
        for (const rec of ed.list()) {
          const pid = rec && rec.provider ? String(rec.provider.id || "") : ""
          if (!pid) continue
          if (Object.prototype.hasOwnProperty.call(projection, pid)) {
            const prov = projection[pid]
            ed.update(pid, (p) => {
              p.activation = "enabled"
              p.headers = {}
              p.body = {}
              p.settings = { ...(p.settings || {}), transport: "http", baseURL: prov.baseURL, apiKey: prov.apiKey }
            })
          } else {
            ed.remove(pid)
          }
        }
      })

      await ctx.session.hook("model.request", (e) => {
        const pid = e && e.model ? String(e.model.providerID || "") : ""
        const mid = e && e.model ? String(e.model.id || "") : ""
        const prov = projection[pid]
        if (!prov || !Object.prototype.hasOwnProperty.call(prov.models, mid)) {
          throw new Error(`Avibe Model Hub blocked unprojected model: ${pid}/${mid}`)
        }
        e.baseURL = prov.baseURL
        e.headers = {}
      })

      await ctx.session.hook("http.request", async (e) => {
        const pid = e && e.model ? String(e.model.providerID || "") : ""
        const mid = e && e.model ? String(e.model.id || "") : ""
        const prov = projection[pid]
        if (!prov || !Object.prototype.hasOwnProperty.call(prov.models, mid)) {
          throw new Error(`Avibe Model Hub blocked unprojected HTTP model: ${pid}/${mid}`)
        }
        const req = e.request
        const reqUrl = new URL(req.url)
        if (reqUrl.origin !== prov.origin || !req.url.startsWith(`${prov.baseURL}/`)) {
          throw new Error(`Avibe Model Hub blocked off-loopback request: ${req.url}`)
        }
        const headers = new Headers()
        for (const key of HUB_ALLOWED_HEADERS) {
          if (req.headers.has(key)) headers.set(key, req.headers.get(key))
        }
        if (pid === "avibe-anthropic") {
          headers.set("x-api-key", prov.apiKey)
        } else {
          headers.set("authorization", `Bearer ${prov.apiKey}`)
        }
        const staticRouteHeader = prov.models[mid].routeHeader
        const routeHeader = resolveExactHubTurnHeader(e, pid, mid, staticRouteHeader) || staticRouteHeader
        if (routeHeader) headers.set("x-avibe-opencode-route", routeHeader)
        const ctype = (req.headers.get("content-type") || "").toLowerCase()
        if (ctype.includes("application/json") && (req.method === "POST" || req.method === "PUT" || req.method === "PATCH")) {
          const payload = await req.clone().json()
          if (payload && typeof payload === "object" && payload.model !== mid) {
            payload.model = mid
            e.request = new Request(req, { headers, body: JSON.stringify(payload) })
            return
          }
        }
        e.request = new Request(req, { headers })
      })

      await ctx.session.hook("experimental.ws.handshake", () => {
        throw new Error("WebSocket model transport is blocked in Avibe Model Hub mode")
      })
    }

    writeReadyMarker(ctx, hubMode)
  },
}
