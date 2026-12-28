// SCRATCH (a lab to hold in the hand), never merged. One frame file as a small static app: the design canvas built
// with only that file in it. The file is still read on demand, as on the canvas, so that the built page and the
// canvas read things in the same order (the shell's fixed clock first, then the frame).
// usage (from ui/): node <this file> <outDir> <frame file, as in a frame's id: threads/lab> [more frame files]
import { readFileSync, writeFileSync } from 'node:fs';
import { join, resolve } from 'node:path';

import { build } from 'vite';

const uiRoot = process.cwd();
const outDir = resolve(process.argv[2]);
const files = process.argv.slice(3).map((each) => `./frames/${each}.design.tsx`);
const GLOB = "const loaders = import.meta.glob<{ default: FrameSpec[] }>('./frames/**/*.design.tsx');";
const AWAITED = 'await loadDeferredParts();';
const ONE = [
  'const loaders: Record<string, () => Promise<{ default: FrameSpec[] }>> = {',
  ...files.map((file) => `  '${file}': () => import('${file}'),`),
  '};',
].join('\n');
await build({
  root: uiRoot,
  base: './',
  logLevel: 'warn',
  publicDir: false,
  plugins: [
    {
      name: 'only-one-lab',
      enforce: 'pre',
      transform(code, id) {
        // The page is drawn without waiting for the parts the product fetches beside its chat page
        // (the editor, Markdown, the Vault's dialogs): they come right after, as in the product.
        if (id.endsWith('/design/main.tsx')) {
          if (!code.includes(AWAITED)) throw new Error('main.tsx: the awaited parts not found');
          return code.replace(AWAITED, 'void loadDeferredParts();');
        }
        if (!id.endsWith('/design/registry.ts')) return null;
        if (!code.includes(GLOB)) throw new Error('registry glob not found');
        return code.replace(GLOB, ONE);
      },
    },
  ],
  build: { outDir, emptyOutDir: true, chunkSizeWarningLimit: 20000, rollupOptions: { input: join(uiRoot, 'design.html') } },
});
// The first seconds, for somebody who opens the page cold through a tunnel:
// 1. a sign that it is opening stands in the page's own HTML, until the product draws over it;
// 2. everything the first frame file needs is asked for at once, not wave after wave.
// Colours: the product's own background and mint, light and dark (the stylesheet is not there yet).
try {
  const htmlPath = join(outDir, 'design.html');
  let html = readFileSync(htmlPath, 'utf8');
  const entry = /<script type="module"[^>]*src="\.\/(assets\/[^"]+\.js)"/.exec(html)?.[1];
  const preload = [];
  if (entry) {
    const code = readFileSync(join(outDir, entry), 'utf8');
    const listed = /m\.f\|\|\(m\.f=\[([^\]]+)\]\)/.exec(code)?.[1];
    const names = listed ? listed.split(',').map((each) => each.replace(/["'`]/g, '').replace(/^\.\//, '')) : [];
    const first = files[0].replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
    const wanted = new RegExp(`"${first}":\\(\\)=>\\w+\\(\\(\\)=>import\\(\`\\./([^\`]+)\`\\),__vite__mapDeps\\(\\[([\\d,]*)\\]\\)`).exec(code);
    if (wanted) {
      const already = new Set([...html.matchAll(/(?:src|href)="\.\/assets\/([^"]+)"/g)].map((each) => each[1]));
      for (const name of [wanted[1], ...wanted[2].split(',').filter(Boolean).map((index) => names[Number(index)])]) {
        if (name && name.endsWith('.js') && !already.has(name)) {
          already.add(name);
          preload.push(`    <link rel="modulepreload" crossorigin href="./assets/${name}">`);
        }
      }
    }
  }
  const sign = [
    '    <style>',
    '      :root { --lab-ground: #f4f6fb; --lab-track: rgba(16, 185, 129, 0.2); --lab-mint: #10b981; }',
    '      @media (prefers-color-scheme: dark) { :root:not([data-lab-theme="light"]) { --lab-ground: #080812; --lab-track: rgba(91, 255, 160, 0.18); --lab-mint: #5bffa0; } }',
    '      :root[data-lab-theme="dark"] { --lab-ground: #080812; --lab-track: rgba(91, 255, 160, 0.18); --lab-mint: #5bffa0; }',
    '      [data-lab-opening] { position: fixed; inset: 0; display: grid; place-items: center; background: var(--lab-ground); }',
    '      [data-lab-opening] > span { width: 22px; height: 22px; border-radius: 50%; border: 2px solid var(--lab-track); border-top-color: var(--lab-mint); animation: lab-turn 0.8s linear infinite; }',
    '      @keyframes lab-turn { to { transform: rotate(360deg); } }',
    '    </style>',
    '    <script>',
    "      document.documentElement.setAttribute('data-lab-theme', new URLSearchParams(location.search).get('theme') === 'dark' ? 'dark' : 'light');",
    '    </script>',
  ];
  if (!html.includes('</head>') || !html.includes('<div id="root"></div>')) throw new Error('design.html has another shape');
  html = html.replace('</head>', `${[...preload, ...sign].join('\n')}\n  </head>`);
  html = html.replace('<div id="root"></div>', '<div id="root"><div data-lab-opening role="status" aria-label="Opening"><span></span></div></div>');
  writeFileSync(htmlPath, html);
  console.log(`first seconds: ${preload.length} files asked for at once, a sign while it opens`);
} catch (error) {
  console.warn(`first seconds: left as built (${String(error)})`);
}
console.log(outDir);
// A plugin's open handle must not keep the run waiting.
process.exit(0);
