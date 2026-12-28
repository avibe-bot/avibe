// SCRATCH (a lab to hold in the hand), never merged. One frame file as a small static app: the design canvas built
// with only that file in it. The file is still read on demand, as on the canvas, so that the built page and the
// canvas read things in the same order (the shell's fixed clock first, then the frame).
// usage (from ui/): node <this file> <outDir> <frame file, as in a frame's id: threads/lab> [more frame files]
import { join, resolve } from 'node:path';

import { build } from 'vite';

const uiRoot = process.cwd();
const outDir = resolve(process.argv[2]);
const files = process.argv.slice(3).map((each) => `./frames/${each}.design.tsx`);
const GLOB = "const loaders = import.meta.glob<{ default: FrameSpec[] }>('./frames/**/*.design.tsx');";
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
        if (!id.endsWith('/design/registry.ts')) return null;
        if (!code.includes(GLOB)) throw new Error('registry glob not found');
        return code.replace(GLOB, ONE);
      },
    },
  ],
  build: { outDir, emptyOutDir: true, chunkSizeWarningLimit: 20000, rollupOptions: { input: join(uiRoot, 'design.html') } },
});
console.log(outDir);
// A plugin's open handle must not keep the run waiting.
process.exit(0);
