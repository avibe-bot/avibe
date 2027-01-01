// @vitest-environment node
// What a conversation loads on demand must not come back into its first load by one static import: a hold's three-line
// question to the App brought the whole recording of a take along for a week (docs/plans/web-ui-first-load.md).
import { existsSync, readFileSync } from 'node:fs';
import { dirname, join, resolve } from 'node:path';
import { expect, it } from 'vitest';

const SRC = resolve(__dirname, '..');
const STATIC_IMPORT = /^(?:import|export)\s+(?!type\b)(?:[^'";]*?\sfrom\s+)?['"]([^'"]+)['"]/gm;

const fileOf = (from: string, specifier: string): string | undefined => {
  const base = specifier.startsWith('@/') ? join(SRC, specifier.slice(2)) : specifier.startsWith('.') ? resolve(dirname(from), specifier) : undefined;
  return base && ['', '.ts', '.tsx', '/index.ts', '/index.tsx'].map((end) => base + end).find((file) => /\.tsx?$/.test(file) && existsSync(file));
};

/** Without comments: a quote in one inside the braces would hide the import. In one pass, for a line may say `a/b/*`. */
const codeOf = (file: string) => readFileSync(file, 'utf8').replace(/\/\*[\s\S]*?\*\/|(^|\s)\/\/.*$/gm, '$1');

/** How each module the page loads at once is reached. */
const firstLoad = (root: string) => {
  const via = new Map<string, string | null>([[join(SRC, root), null]]);
  for (const file of via.keys()) {
    for (const [, specifier] of codeOf(file).matchAll(STATIC_IMPORT)) {
      const next = fileOf(file, specifier);
      if (next && !via.has(next)) via.set(next, file);
    }
  }
  return via;
};

it.each([
  ['main.tsx', 300],
  ['components/workbench/ChatPage.tsx', 300],
  ['components/workbench/MentionEditor.tsx', 20],
])('%s loads on demand what its first screen does not draw', (root, atLeast) => {
  const via = firstLoad(root);
  expect(via.size).toBeGreaterThan(atLeast);
  const late = ['lib/voiceRecording.ts', 'lib/voiceTranscription.ts', 'components/workbench/HostedToolRow.tsx', 'components/workbench/todo/TodoTab.tsx'];
  expect(late.filter((file) => existsSync(join(SRC, file)))).toEqual(late);
  const back = late.filter((file) => via.has(join(SRC, file))).map((file) => `${file} by ${via.get(join(SRC, file))?.slice(SRC.length + 1)}`);
  expect(back).toEqual([]);
});
