// SCRATCH (the read-aloud lab), never merged. One frame file as a small static app: the design canvas built with
// only aloud/lab in it, imported statically, so that what its first screen needs lands in few files.
// usage (from ui/): node <this file> <outDir>
import { join, resolve } from 'node:path';

import { build } from 'vite';

const uiRoot = process.cwd();
const outDir = resolve(process.argv[2]);
const GLOB = "const loaders = import.meta.glob<{ default: FrameSpec[] }>('./frames/**/*.design.tsx');";
const STATIC = [
  "import * as labFrames from './frames/aloud/lab.design.tsx';",
  'const loaders: Record<string, () => Promise<{ default: FrameSpec[] }>> = {',
  "  './frames/aloud/lab.design.tsx': () => Promise.resolve(labFrames as { default: FrameSpec[] }),",
  '};',
].join('\n');
await build({
  root: uiRoot,
  base: './',
  logLevel: 'warn',
  publicDir: false,
  plugins: [
    {
      name: 'only-aloud-lab',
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
// A plugin's open handle must not keep the run waiting.
process.exit(0);
