// @vitest-environment jsdom
import { createRequire } from 'node:module';
import path from 'node:path';
import React from 'react';
import { render, cleanup } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';
import { Markdown } from '../components/ui/markdown';

const require = createRequire(import.meta.url);
const guardPath = path.resolve(process.cwd(), '../ios/Avibe/Resources/SelectionEndGuard.js');

interface GuardController {
  onTouchStart(sel: Selection | null, touches: Array<{ clientX: number; clientY: number }>): void;
  onNativeTouch(sel: Selection | null, seq: number, phase: string, x: number, y: number, downX?: number, downY?: number): void;
  onSelectionChange(sel: Selection | null): void;
}

const guardMod = require(guardPath) as {
  createCoarseSelectionGuard(opts: {
    onRequestFollow: (seq: number, mode?: string) => void;
    setTimer?: (fn: () => void, ms: number) => number;
    clearTimer?: (id: number) => void;
  }): GuardController;
};

type CharBox = { l: number; r: number; t: number; b: number };
const BLOCK_TAGS = new Set(['P', 'LI', 'H1', 'H2', 'H3', 'H4', 'H5', 'H6', 'BLOCKQUOTE', 'PRE', 'UL', 'OL', 'TABLE']);

function layoutBubble(bubble: HTMLElement, maxRight = 338): Map<Text, CharBox[]> {
  const map = new Map<Text, CharBox[]>();
  let x = 30;
  let y = 200;
  const nl = (gap = 0) => { x = 30; y += 23 + gap; };
  const walk = (node: Node) => {
    if (node.nodeType === 3) {
      const text = node as Text;
      const data = text.data;
      const rects: CharBox[] = new Array(data.length);
      let i = 0;
      while (i < data.length) {
        const ch = data[i];
        if (ch === '\n') {
          rects[i] = { l: x, r: x, t: y, b: y + 18 };
          i += 1;
          continue;
        }
        // Keep contiguous ASCII word tokens together when wrapping, matching browser CSS word-wrap.
        let j = i + 1;
        if (/[A-Za-z0-9]/.test(ch)) {
          while (j < data.length && /[A-Za-z0-9]/.test(data[j])) j += 1;
        }
        const cw = /[A-Za-z0-9]/.test(ch) ? 9 : 14;
        if (x > 30 && x + (j - i) * cw > maxRight) nl();
        for (let k = i; k < j; k += 1) {
          rects[k] = { l: x, r: x + cw, t: y, b: y + 18 };
          x += cw;
        }
        i = j;
      }
      map.set(text, rects);
      return;
    }
    if (node.nodeType === 1) {
      const el = node as HTMLElement;
      if (el.tagName === 'BR') { nl(); return; }
      const isBlock = BLOCK_TAGS.has(el.tagName);
      if (isBlock && x > 30) nl(8);
      for (const child of Array.from(el.childNodes)) walk(child);
      if (isBlock && x > 30) nl(8);
    }
  };
  walk(bubble);
  return map;
}

function runRealMarkdownCase(opts: {
  markdown: string;
  softBreaks?: boolean;
  systemWord: string;
  finger: (wordTop: number) => [number, number];
  maxRight?: number;
}): string {
  const { container } = render(
    React.createElement(
      'div',
      { 'data-message-bubble': '' },
      React.createElement(Markdown, { content: opts.markdown, softBreaks: opts.softBreaks }),
    ),
  );
  const bubble = container.querySelector('[data-message-bubble]') as HTMLElement;
  const rectsMap = layoutBubble(bubble, opts.maxRight ?? 338);
  const origGetRect = Range.prototype.getBoundingClientRect;
  Range.prototype.getBoundingClientRect = function getBoundingClientRect() {
    const arr = rectsMap.get(this.startContainer as Text);
    if (!arr) return new DOMRect(0, 0, 0, 0);
    const slice = arr.slice(this.startOffset, this.endOffset);
    if (!slice.length) return new DOMRect(0, 0, 0, 0);
    const l = Math.min(...slice.map((c) => c.l));
    const r = Math.max(...slice.map((c) => c.r));
    const t = slice[0].t;
    const b = slice[0].b;
    return new DOMRect(l, t, r - l, b - t);
  };

  try {
    const walker = document.createTreeWalker(bubble, NodeFilter.SHOW_TEXT);
    const textNodes: Text[] = [];
    for (let n: Node | null; (n = walker.nextNode()); ) textNodes.push(n as Text);
    const startNode = textNodes.find((n) => n.data.trim().length > 0)!;
    const endNode = textNodes.find((n) => n.data.includes(opts.systemWord) && n !== startNode)
      || textNodes.find((n) => n.data.includes(opts.systemWord))!;
    const endOff = endNode.data.indexOf(opts.systemWord) + opts.systemWord.length;

    let cur: [Node, number, Node, number] | null = null;
    const sel = {
      get rangeCount() { return cur ? 1 : 0; },
      get isCollapsed() { return !cur || (cur[0] === cur[2] && cur[1] === cur[3]); },
      getRangeAt() {
        const r = document.createRange();
        r.setStart(cur![0], cur![1]);
        r.setEnd(cur![2], cur![3]);
        return r;
      },
      setBaseAndExtent(an: Node, ao: number, fn: Node, fo: number) {
        cur = [an, ao, fn, fo];
      },
    } as unknown as Selection;

    let followSeq = 0;
    const ctrl = guardMod.createCoarseSelectionGuard({
      onRequestFollow: (seq) => { followSeq = seq; },
      setTimer: () => 0,
      clearTimer: () => {},
    });
    const sBox = rectsMap.get(startNode)![0];
    ctrl.onTouchStart(sel, [{ clientX: sBox.l + 7, clientY: sBox.t + 9 }]);
    cur = [startNode, 0, startNode, Math.min(2, startNode.data.length)];
    ctrl.onSelectionChange(sel);
    ctrl.onNativeTouch(sel, followSeq, 'start', sBox.l + 7, sBox.t + 9, sBox.l + 7, sBox.t + 9);

    const wTop = rectsMap.get(endNode)![endOff - 1].t;
    const [fx, fy] = opts.finger(wTop);
    ctrl.onNativeTouch(sel, followSeq, 'move', fx, fy);
    cur = [startNode, 0, endNode, endOff];
    ctrl.onSelectionChange(sel);

    const out = document.createRange();
    out.setStart(cur[0], cur[1]);
    out.setEnd(cur[2], cur[3]);
    return out.toString();
  } finally {
    Range.prototype.getBoundingClientRect = origGetRect;
  }
}

afterEach(() => { cleanup(); });

describe('iOS SelectionEndGuard against real react-markdown / remark-gfm / remark-breaks DOM', () => {
  const M = '我们明天上午出发去上海开会讨论新计划，';

  it('1) inline <code> right behind a mark stays protected on same line, and <code> after first word still counts as more text', () => {
    const same1 = runRealMarkdownCase({
      markdown: '请安装好了，`npm`的版本',
      systemWord: 'npm',
      finger: () => [112, 209],
    });
    expect(same1).toBe('请安装好了，');

    const same2 = runRealMarkdownCase({
      markdown: '改好了，`修复`然后再看',
      systemWord: '修复',
      finger: () => [84, 209],
    });
    expect(same2).toBe('改好了，');

    const cross = runRealMarkdownCase({
      markdown: `${M}\n\n准备 \`npm\` 然后出发`,
      systemWord: '准备',
      finger: (wTop) => [330, wTop + 18 + 15],
    });
    expect(cross).toBe(M);
  });

  it('2) real <br> + "\\n" hard break (agent) and softBreaks single newline (own bubble) count as one border', () => {
    const hardBreak = runRealMarkdownCase({
      markdown: `${M}  \n准备出发去机场`,
      softBreaks: false,
      systemWord: '准备',
      finger: (wTop) => [330, wTop + 18 + 15],
    });
    expect(hardBreak).toBe(M);

    const softBreak = runRealMarkdownCase({
      markdown: `${M}\n准备出发去机场`,
      softBreaks: true,
      systemWord: '准备',
      finger: (wTop) => [330, wTop + 18 + 15],
    });
    expect(softBreak).toBe(M);
  });

  it('3) quick drag along line 2: multi-word system selection is never pulled back to line 1', () => {
    const dragged = runRealMarkdownCase({
      markdown: `${M}准备出发去机场然后一起吃晚饭`,
      systemWord: '准备出发去机场',
      finger: (wTop) => [330, wTop + 18 + 26],
      maxRight: 300,
    });
    expect(dragged).toBe(`${M}准备出发去机场`);
  });

  it('4) one-word heading below mark keeps heading when finger is on it; long first word on plain wrap still stops at mark height', () => {
    const heading = runRealMarkdownCase({
      markdown: '好的。\n\n## 总结',
      systemWord: '总结',
      finger: () => [50, 200 + 18 + 30],
    });
    expect(heading).toBe('好的。\n总结');

    const longWord = runRealMarkdownCase({
      markdown: '我们明天出发，notifications123的设置项',
      systemWord: 'notifications123',
      finger: () => [124, 209],
      maxRight: 200,
    });
    expect(longWord).toBe('我们明天出发，');
  });
});
