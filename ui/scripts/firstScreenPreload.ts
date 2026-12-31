// What the first screen needs beyond the entry starts downloading with it
// (docs/plans/web-ui-first-load.md). The reader's locale is its own chunk
// (src/i18n/app.ts) and a conversation's page is a lazy route
// (src/routePages.ts); without this, each would be requested only once the
// entry has downloaded and run, one round trip after it.
//
// index.html gets one small inline script, placed before anything that could
// hold it back (a stylesheet blocks a later inline script), that adds a
// `modulepreload` for each file the page will ask for:
//
// - the locale chunk, by the language detector's own order: the stored pick,
//   then the browser's first language (src/i18n/options.ts);
// - a conversation's page and its composer's editor, when the page opened on
//   is a conversation, or when an installed iPhone app launching at `/` will
//   restore one (src/lib/pwaRouteMemory.ts keeps the page it restores).
//
// A wrong guess only costs that download later, or one that goes unused.
//
// The script also undoes a preload that failed, these and the ones Vite adds for
// a lazy page. WebKit keeps the failure for as long as the tab lives and answers
// every later import of the file with it, across reloads, without asking the
// server; fetching the file once, whatever comes back, clears it. Leaving the page
// also ends its preloads with an error, right after `beforeunload`: nothing to undo.
import type { Plugin, Rolldown } from 'vite';

// The first screen's copy in each language (scripts/localeSurfaces.ts).
const LOCALES = { en: 'virtual:avibe-copy/en/first', zh: 'virtual:avibe-copy/zh/first' } as const;
const CHAT_MODULES = ['/src/components/workbench/ChatPage.tsx', '/src/components/workbench/MentionEditor.tsx'];
// Desktop-only sidebar shell chunks and their copy, preloaded in parallel with the
// entry only on desktop viewports (`>= 768px`, matching Tailwind's `md` breakpoint)
// so phones download zero desktop sidebar code while desktop pays zero extra RTT.
const DESKTOP_MODULES = [
  '/src/components/workbench/WorkbenchSidebar.tsx',
  '/src/components/SidebarResizer.tsx',
  '/src/components/VersionBadge.tsx',
  '/src/desktop/DesktopAccountRow.tsx',
];
const DESKTOP_LOCALES = {
  en: ['virtual:avibe-copy/en/sidebar', 'virtual:avibe-copy/en/sidebarProjects'],
  zh: ['virtual:avibe-copy/zh/sidebar', 'virtual:avibe-copy/zh/sidebarProjects'],
} as const;
// The key src/lib/pwaRouteMemory.ts stores the restorable page under.
const PWA_LAST_ROUTE_KEY = 'avibe.pwa.last-route.v1';

export function firstScreenPreload(): Plugin {
  return {
    name: 'avibe-first-screen-preload',
    apply: 'build',
    transformIndexHtml: {
      order: 'post',
      handler(html, ctx) {
        const { bundle, chunk: entry } = ctx;
        // Only the Web UI's page: other pages built with this config (the design
        // canvas, design.html) bundle both locales and need nothing preloaded.
        if (!bundle || !entry || ctx.path !== '/index.html') return html;
        const chunks = Object.values(bundle).filter(
          (output): output is Rolldown.OutputChunk => output.type === 'chunk',
        );
        const byFile = new Map(chunks.map((chunk) => [chunk.fileName, chunk]));
        const closure = (roots: string[]) => {
          const seen = new Set<string>();
          const pending = [...roots];
          while (pending.length) {
            const file = pending.pop()!;
            if (seen.has(file)) continue;
            seen.add(file);
            pending.push(...(byFile.get(file)?.imports ?? []));
          }
          return seen;
        };
        // index.html already loads the entry and everything it imports.
        const loaded = closure([entry.fileName]);
        const files = (modules: readonly string[], options?: { optional?: boolean; allowShared?: boolean }) => {
          const roots: string[] = [];
          for (const id of modules) {
            const chunk = chunks.find((candidate) => candidate.facadeModuleId?.endsWith(id))
              ?? (options?.allowShared
                ? chunks.find((candidate) => candidate.moduleIds.some((moduleId) => moduleId.endsWith(id)))
                : undefined);
            if (!chunk) {
              if (options?.optional) continue;
              throw new Error(`avibe-first-screen-preload: no chunk for ${id}`);
            }
            roots.push(chunk.fileName);
          }
          return [...closure(roots)].filter((file) => !loaded.has(file)).map((file) => `/${file}`);
        };
        // `L` (the locale files) and `C` (a conversation's) are also what
        // scripts/check-first-load-budget.mjs reads the first screen from.
        const locales = JSON.stringify({ en: files([LOCALES.en]), zh: files([LOCALES.zh]) });
        const chat = JSON.stringify(files(CHAT_MODULES));
        const desktop = JSON.stringify(files(DESKTOP_MODULES, { allowShared: true }));
        const desktopLocales = JSON.stringify({
          en: files(DESKTOP_LOCALES.en, { optional: true }),
          zh: files(DESKTOP_LOCALES.zh, { optional: true }),
        });
        const script = `(function(){var L=${locales},C=${chat},d=document,D=${desktop},S=${desktopLocales},p=location.pathname,l='';`
          + `var g=0;addEventListener('beforeunload',function(){g=Date.now()});`
          + `addEventListener('error',function(e){var t=e.target;if(t&&t.rel==='modulepreload'&&Date.now()-g>1e3)fetch(t.href).catch(function(){})},true);`
          + `try{l=localStorage.getItem('i18nextLng')||'';`
          + `if(p==='/'&&navigator.standalone)p=localStorage.getItem(${JSON.stringify(PWA_LAST_ROUTE_KEY)})||p}catch(e){}`
          + `if(!l){var n=navigator.languages;l=(n&&n[0])||navigator.language||''}`
          + `var z=/^zh/i.test(l),f=z?L.zh:L.en;if(/^\\/chat\\/[^/]+$/.test(p))f=f.concat(C);`
          + `if(window.matchMedia&&matchMedia('(min-width:768px)').matches)f=f.concat(D,z?S.zh:S.en);`
          + `var u={};f.forEach(function(h){if(u[h])return;u[h]=1;var k=d.createElement('link');k.rel='modulepreload';k.crossOrigin='';k.href=h;d.head.appendChild(k)})})()`;
        const charset = /<meta charset="[^"]*"\s*\/?>/i;
        if (!charset.test(html)) throw new Error('avibe-first-screen-preload: index.html has no <meta charset>');
        return html.replace(charset, (tag) => `${tag}\n    <script>${script}</script>`);
      },
    },
  };
}
