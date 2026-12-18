import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';

import { describe, expect, it } from 'vitest';

const css = readFileSync(resolve(process.cwd(), 'src/index.css'), 'utf8');

/** Extract every `@keyframes <name> { ... }` block using brace depth so nested keyframe steps stay intact. */
function extractKeyframes(source: string): Map<string, string> {
  const blocks = new Map<string, string>();
  const header = /@keyframes\s+([a-zA-Z0-9_-]+)\s*\{/g;
  for (let match = header.exec(source); match !== null; match = header.exec(source)) {
    const name = match[1];
    let depth = 1;
    let index = header.lastIndex;
    while (index < source.length && depth > 0) {
      const ch = source[index];
      if (ch === '{') depth += 1;
      else if (ch === '}') depth -= 1;
      index += 1;
    }
    blocks.set(name, source.slice(header.lastIndex, index - 1));
  }
  return blocks;
}

/** Extract all CSS property names animated inside a `@keyframes` body. */
function animatedProperties(body: string): string[] {
  const props = new Set<string>();
  const stepRe = /\{([^}]*)\}/g;
  for (let match = stepRe.exec(body); match !== null; match = stepRe.exec(body)) {
    for (const decl of match[1].split(';')) {
      const colon = decl.indexOf(':');
      if (colon === -1) continue;
      const prop = decl.slice(0, colon).trim();
      if (prop) props.add(prop);
    }
  }
  return [...props];
}

/** Extract a balanced `{ ... }` block starting at `startIndex` (pointing at `{`). */
function extractBracedBlock(source: string, openBraceIndex: number): string {
  let depth = 1;
  let index = openBraceIndex + 1;
  while (index < source.length && depth > 0) {
    const ch = source[index];
    if (ch === '{') depth += 1;
    else if (ch === '}') depth -= 1;
    index += 1;
  }
  return source.slice(openBraceIndex + 1, index - 1);
}

describe('GPU-composited composer sweep and voice breathe animations (src/index.css)', () => {
  const keyframes = extractKeyframes(css);

  it('replaces @property --composer-sweep with a compositor-only transform rotation', () => {
    expect(css).not.toMatch(/@property\s+--composer-sweep\b/);
    expect(keyframes.has('composer-sweep')).toBe(false);

    const rotateBody = keyframes.get('composer-sweep-rotate');
    expect(rotateBody).toBeDefined();
    expect(animatedProperties(rotateBody!)).toEqual(['transform']);

    // The composer box itself must never clip MentionMenu or PressRing popups.
    const edgeIdx = css.indexOf('@utility composer-edge');
    expect(edgeIdx).toBeGreaterThan(-1);
    const edgeBlock = extractBracedBlock(css, css.indexOf('{', edgeIdx));
    expect(edgeBlock).not.toMatch(/\boverflow\s*:\s*hidden\b/);
    expect(edgeBlock).not.toContain('conic-gradient');
    expect(edgeBlock).not.toMatch(/\banimation\s*:/);

    // The sweep overlay masks out the interior so only the 1px border ring paints.
    const sweepIdx = css.indexOf('.composer-edge-sweep {');
    expect(sweepIdx).toBeGreaterThan(-1);
    const sweepBlock = extractBracedBlock(css, css.indexOf('{', sweepIdx));
    expect(sweepBlock).toContain('-webkit-mask-clip: content-box, border-box');
    expect(sweepBlock).toContain('-webkit-mask-composite: xor');
    expect(sweepBlock).toContain('mask-clip: content-box, border-box');
    expect(sweepBlock).toContain('mask-composite: exclude');
  });

  it('animates zero box-shadow declarations in @keyframes and breathes voice glows via opacity only', () => {
    for (const [name, body] of keyframes) {
      expect(animatedProperties(body), `@keyframes ${name} must not animate box-shadow`).not.toContain('box-shadow');
    }

    expect(keyframes.has('voice-box-breathe')).toBe(false);
    expect(keyframes.has('voice-avatar-breathe')).toBe(false);

    const breatheBody = keyframes.get('voice-glow-breathe');
    expect(breatheBody).toBeDefined();
    expect(animatedProperties(breatheBody!)).toEqual(['opacity']);
  });

  it('preserves reduced-motion static frames for the sweep beam and locked voice glows', () => {
    const reducedMediaRe = /@media\s*\(\s*prefers-reduced-motion\s*:\s*reduce\s*\)\s*\{/g;
    const reducedBlocks: string[] = [];
    for (let match = reducedMediaRe.exec(css); match !== null; match = reducedMediaRe.exec(css)) {
      reducedBlocks.push(extractBracedBlock(css, reducedMediaRe.lastIndex - 1));
    }
    const reducedCss = reducedBlocks.join('\n');

    expect(reducedCss).toMatch(/\.composer-edge-sweep-beam\s*\{[^}]*animation\s*:\s*none\s*!important[^}]*rotate\(200deg\)/s);
    expect(reducedCss).toMatch(
      /\.voice-box-breathe::after,\s*\.voice-avatar-breathe::after,\s*\.voice-avatar-breathe-halo\s*\{[^}]*animation\s*:\s*none\s*!important[^}]*opacity\s*:\s*1\s*!important/s,
    );
  });
});
