import { execFileSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';

const cwd = fileURLToPath(new URL('../noise/', import.meta.url));
execFileSync('cargo', ['build', '--locked', '--release', '--target', 'wasm32-unknown-unknown'], { cwd, stdio: 'inherit' });
execFileSync('wasm-bindgen', [
  '--target', 'web', '--out-dir', 'generated', '--out-name', 'noise',
  'target/wasm32-unknown-unknown/release/avibe_browser_noise.wasm',
], { cwd, stdio: 'inherit' });
