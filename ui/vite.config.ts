import { fileURLToPath, URL } from 'node:url'
import react from '@vitejs/plugin-react'
import type { Plugin, ProxyOptions, Rolldown } from 'vite'
import { configDefaults, defineConfig } from 'vitest/config'

import { emojiCatalog } from './scripts/emojiCatalog.ts'
import { firstScreenPreload } from './scripts/firstScreenPreload.ts'
import { localeSurfaces } from './scripts/localeSurfaces.ts'
import { precompressAssets } from './scripts/precompressAssets.ts'

// Chat's lazy entry modules (scripts/firstScreenPreload.ts preloads both for `/chat/:id`).
// Grouping lightweight shared app helpers statically imported by Chat into one `chat-shared`
// chunk eliminates ~22 tiny 0.1–5 KiB fragments from a conversation's first load without
// pulling any heavy lazy library (Markdown/remark, @noble/hashes, Lexical) into non-chat
// consumers such as WorkbenchSidebar or VaultsPage.
const MAIN_ENTRY_ID = fileURLToPath(new URL('./src/main.tsx', import.meta.url))
const SIDEBAR_ENTRY_ID = fileURLToPath(new URL('./src/components/workbench/WorkbenchSidebar.tsx', import.meta.url))
const CHAT_ENTRY_IDS = [
  fileURLToPath(new URL('./src/components/workbench/ChatPage.tsx', import.meta.url)),
  fileURLToPath(new URL('./src/components/workbench/MentionEditor.tsx', import.meta.url)),
]

type ChatClosure = {
  chatIds: Set<string>
  sidebarIds: Set<string>
  dynamicEntries: Set<string>
  heavyLazyIds: Set<string>
}

const chatClosureCache = new WeakMap<object, ChatClosure>()

function getChatClosure(ctx: Rolldown.ChunkingContext): ChatClosure {
  const cached = chatClosureCache.get(ctx)
  if (cached) return cached

  const walk = (roots: readonly string[], trackDynamic?: Set<string>) => {
    const seen = new Set<string>()
    const visit = (id: string) => {
      if (seen.has(id)) return
      const info = ctx.getModuleInfo(id)
      if (!info) return
      seen.add(id)
      if (trackDynamic && info.dynamicImporters.length > 0) trackDynamic.add(id)
      for (const dep of info.importedIds) visit(dep)
    }
    for (const root of roots) visit(root)
    return seen
  }

  const initialIds = walk([MAIN_ENTRY_ID])
  const dynamicEntries = new Set<string>()
  const chatIds = walk(CHAT_ENTRY_IDS, dynamicEntries)
  const sidebarIds = walk([SIDEBAR_ENTRY_ID], dynamicEntries)

  // Any module whose static closure reaches a lazy non-icon third-party library
  // (e.g. unified/remark/micromark, @noble/hashes, lexical, @dnd-kit) stays out of
  // shared app chunks so other consumers of lightweight helpers never pull those
  // libraries in. Reverse-BFS over the chat + sidebar subgraph handles cycles
  // exactly without back-edge memoization hazards.
  const subgraphIds = new Set<string>([...chatIds, ...sidebarIds])
  const reverseDeps = new Map<string, string[]>()
  const heavyLazyIds = new Set<string>()
  const queue: string[] = []
  for (const id of subgraphIds) {
    if (
      /[\\/]node_modules[\\/]/.test(id)
      && !initialIds.has(id)
      && !/[\\/]node_modules[\\/]lucide-react[\\/]/.test(id)
    ) {
      heavyLazyIds.add(id)
      queue.push(id)
    }
    const info = ctx.getModuleInfo(id)
    if (!info) continue
    for (const dep of info.importedIds) {
      let importers = reverseDeps.get(dep)
      if (!importers) reverseDeps.set(dep, (importers = []))
      importers.push(id)
    }
  }
  for (let i = 0; i < queue.length; i += 1) {
    const importers = reverseDeps.get(queue[i])
    if (!importers) continue
    for (const importer of importers) {
      if (heavyLazyIds.has(importer)) continue
      heavyLazyIds.add(importer)
      queue.push(importer)
    }
  }

  const closure = { chatIds, sidebarIds, dynamicEntries, heavyLazyIds }
  chatClosureCache.set(ctx, closure)
  return closure
}

// Never proxy by default: an unconfigured dev server must not forward requests
// to a live Avibe running on this machine. Point the dev proxy at a chosen
// Avibe instance (for example an Incus regression environment or local test
// server) with VIBE_UI_BACKEND=http://127.0.0.1:15130 npm run dev.
const DEV_PROXY_OFF_NOTICE =
  'Dev proxy is off: set VIBE_UI_BACKEND=http://127.0.0.1:5100 (or another Avibe URL) to forward API requests.'

const backendProxy = (target: string): ProxyOptions => ({
  target,
  changeOrigin: true,
  ws: true,
  configure(proxy) {
    // Codex's in-app browser maps the Vite port to a temporary localhost
    // origin. Rewrite the development proxy headers so Avibe's same-origin
    // CSRF validation sees the isolated backend origin, while production keeps
    // using the normal browser origin unchanged.
    const origin = new URL(target).origin
    const rewriteOrigin = (proxyReq: { setHeader: (name: string, value: string) => void }) => {
      proxyReq.setHeader('origin', origin)
      proxyReq.setHeader('referer', `${origin}/`)
    }
    proxy.on('proxyReq', rewriteOrigin)
    proxy.on('proxyReqWs', rewriteOrigin)
  },
})

const backendProxies = (target: string): Record<string, ProxyOptions> => ({
  '/config': backendProxy(target),
  '/session': backendProxy(target),
  '/status': backendProxy(target),
  '/settings': backendProxy(target),
  '/logs': backendProxy(target),
  '/doctor': backendProxy(target),
  '/remote-access': backendProxy(target),
  '/control': backendProxy(target),
  '/upgrade': backendProxy(target),
  '/api': backendProxy(target),
})

const devProxyOffNotice = (): Plugin => ({
  name: 'avibe-dev-proxy-off-notice',
  apply: 'serve',
  configureServer(server) {
    server.httpServer?.once('listening', () => {
      server.config.logger.info(DEV_PROXY_OFF_NOTICE)
    })
  },
})

// https://vite.dev/config/
export default defineConfig(() => {
  const backendTarget = process.env.VIBE_UI_BACKEND?.trim() || undefined
  return {
    // Vitest's default `include` is `**/*.{test,spec}.?(c|m)[jt]s?(x)`, which
    // matches `e2e/*.spec.ts` as readily as `src/*.test.tsx`. Those files are
    // Playwright's, and calling `test.describe()` under Vitest throws
    // ("Playwright Test did not expect test.describe() to be called here"), so
    // without this the unit suite fails on files it was never meant to collect.
    // Excluding the directory — rather than renaming the specs — keeps the trap
    // disarmed for every Playwright file added later.
    test: {
      exclude: [...configDefaults.exclude, 'e2e/**'],
      // Leave browser storage to jsdom, not Node's process-wide Web Storage.
      execArgv: process.allowedNodeEnvironmentFlags.has('--no-experimental-webstorage')
        ? ['--no-experimental-webstorage'] : [],
    },
    plugins: [
      react(),
      emojiCatalog(),
      localeSurfaces(),
      firstScreenPreload(),
      precompressAssets(),
      ...(backendTarget ? [] : [devProxyOffNotice()]),
    ],
  build: {
    rolldownOptions: {
      output: {
        // A `lib` chunk is named after the pages that share it (`lib~ChatPage~…`);
        // its file is named by content alone, in the characters the previous-build
        // archive serves (vibe/ui_asset_archive.py).
        chunkFileNames: (chunk) => (chunk.name.startsWith('lib~') ? 'assets/lib-[hash].js' : 'assets/[name]-[hash].js'),
        assetFileNames: (asset) => (asset.names.some((name) => name.startsWith('lib~'))
          ? 'assets/lib-[hash][extname]'
          : 'assets/[name]-[hash][extname]'),
        // docs/plans/web-ui-first-load.md section 3.
        codeSplitting: {
          groups: [
            // What the first screen loads (`$initial`: the entry's static
            // imports) is two files rather than a spray of shared fragments:
            // the libraries, which change only with a dependency update and so
            // stay cached across releases, and the app shell. Vite's preload
            // helper rides with the libraries, so a lazy chunk that loads
            // another does not import the shell for it.
            { name: 'vendor', test: /[\\/]node_modules[\\/]|^\0vite\/preload-helper/, tags: ['$initial'], priority: 5 },
            { name: 'shell', tags: ['$initial'], priority: 4 },
            // Lazy `lucide-react` icons live in one small cacheable library chunk
            // instead of dozens of 0.2–1 KiB `lib-*` fragments split per entry subset.
            // It imports only `vendor`, so app-code releases leave it cached.
            { name: 'lib-icons', test: /[\\/]node_modules[\\/]lucide-react[\\/]/, priority: 3 },
            // Libraries only lazy pages use, grouped by the pages that use them.
            // They import only other libraries, so a release that changes app
            // code leaves them cached.
            { name: 'lib', test: /[\\/]node_modules[\\/]/, entriesAware: true, priority: 2 },
            // Lightweight shared app helpers statically imported by the desktop
            // sidebar (excluding chat-shared helpers, dynamic entries, and heavy
            // lazy libs like @dnd-kit) fold into one chunk so desktop `/home` stays
            // lean and Chat never pulls in sidebar-only motion helpers.
            {
              debugName: 'sidebar-shared',
              name: (id, ctx) => {
                if (/[\\/]node_modules[\\/]/.test(id) || id.startsWith('\0')) return null
                const { chatIds, sidebarIds, dynamicEntries, heavyLazyIds } = getChatClosure(ctx)
                if (!sidebarIds.has(id) || chatIds.has(id) || dynamicEntries.has(id) || heavyLazyIds.has(id)) return null
                return 'sidebar-shared'
              },
              minShareCount: 2,
              includeDependenciesRecursively: false,
              priority: 1,
            },
            // Lightweight shared app helpers statically imported by BOTH Chat and
            // the desktop sidebar (excluding dynamic entries and heavy lazy libs)
            // fold into one chunk instead of tiny 0.5–4 KiB fragments.
            {
              debugName: 'workbench-shared',
              name: (id, ctx) => {
                if (/[\\/]node_modules[\\/]/.test(id) || id.startsWith('\0')) return null
                const { chatIds, sidebarIds, dynamicEntries, heavyLazyIds } = getChatClosure(ctx)
                if (!chatIds.has(id) || !sidebarIds.has(id) || dynamicEntries.has(id) || heavyLazyIds.has(id)) return null
                return 'workbench-shared'
              },
              minShareCount: 2,
              includeDependenciesRecursively: false,
              priority: 1,
            },
            // Lightweight shared app helpers statically imported by Chat (excluding
            // dynamic entry modules, sidebar helpers, and anything pulling in heavy
            // lazy libraries like Markdown/remark or @noble/hashes) fold into one
            // chunk instead of ~22 tiny per-subset fragments.
            {
              debugName: 'chat-shared',
              name: (id, ctx) => {
                if (/[\\/]node_modules[\\/]/.test(id) || id.startsWith('\0')) return null
                const { chatIds, sidebarIds, dynamicEntries, heavyLazyIds } = getChatClosure(ctx)
                if (!chatIds.has(id) || sidebarIds.has(id) || dynamicEntries.has(id) || heavyLazyIds.has(id)) return null
                return 'chat-shared'
              },
              minShareCount: 2,
              includeDependenciesRecursively: false,
              priority: 0,
            },
          ],
        },
      },
    },
  },
  resolve: {
    alias: {
      '@': fileURLToPath(new URL('./src', import.meta.url)),
      // Monaco copies DOMPurify into its package; an npm override does not
      // replace that file. Route its exact ESM import to our patched dependency
      // in both dependency prebundling and production builds.
      './dompurify/dompurify.js': fileURLToPath(new URL('./node_modules/dompurify/dist/purify.es.mjs', import.meta.url)),
    },
  },
  server: {
    fs: {
      // Two shipped catalogs are read by both the Web UI and a Python module, from
      // one tracked file each rather than from a copy per reader:
      // ``src/lib/messageTypes.ts`` imports ``vibe/message_types.json``, and
      // ``src/components/settings/models/apiKeyVendors.ts`` imports
      // ``vibe/data/api_key_vendors.json``, and ``vibe/data/media_types.json``, and
      // ``src/lib/atHand.ts`` imports ``vibe/data/reaction_emojis.json``.
      // ``ui/package-lock.json`` makes Vite infer ``ui/`` as the workspace root, which
      // would put both files outside the dev server's default allow list; production
      // builds inline the JSON and are unaffected. Allow the UI root plus those exact
      // files — not their common ancestor, which would serve the rest of the checkout
      // over ``/@fs/`` to anything that can reach the dev server.
      allow: [
        fileURLToPath(new URL('.', import.meta.url)),
        fileURLToPath(new URL('../vibe/message_types.json', import.meta.url)),
        fileURLToPath(new URL('../vibe/data/api_key_vendors.json', import.meta.url)),
        fileURLToPath(new URL('../vibe/data/media_types.json', import.meta.url)),
        fileURLToPath(new URL('../vibe/data/reaction_emojis.json', import.meta.url)),
        fileURLToPath(new URL('../vibe/data/vault_sandbox_release.json', import.meta.url)),
      ],
    },
    ...(backendTarget ? { proxy: backendProxies(backendTarget) } : {}),
  },
  }
})
