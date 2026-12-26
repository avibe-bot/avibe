// SCRATCH (the Inbox to hold in the hand), not for merging. One frame file as a small static app:
// the design canvas built with only inbox/rows in it, imported statically.
// usage (from ui/): node <this file> <outDir>
import { join, resolve } from 'node:path';

import { build } from 'vite';

const uiRoot = process.cwd();
const outDir = resolve(process.argv[2]);
const GLOB = "const loaders = import.meta.glob<{ default: FrameSpec[] }>('./frames/**/*.design.tsx');";
const STATIC = [
  "import * as inboxFrames from './frames/inbox/rows.design.tsx';",
  'const loaders: Record<string, () => Promise<{ default: FrameSpec[] }>> = {',
  "  './frames/inbox/rows.design.tsx': () => Promise.resolve(inboxFrames as { default: FrameSpec[] }),",
  '};',
].join('\n');
await build({
  root: uiRoot,
  base: './',
  logLevel: 'warn',
  publicDir: false,
  plugins: [
    {
      name: 'only-inbox-rows',
      enforce: 'pre',
      transform(code, id) {
        if (!id.endsWith('/design/registry.ts')) return null;
        if (!code.includes(GLOB)) throw new Error('registry glob not found');
        return code.replace(GLOB, STATIC);
      },
    },
  ],
  build: { outDir, emptyOutDir: true, chunkSizeWarningLimit: 20000, rollupOptions: { input: join(uiRoot, 'design.html') } },
});
console.log(outDir);
