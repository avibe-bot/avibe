import assert from 'node:assert/strict';
import fs from 'node:fs';
import { createRequire } from 'node:module';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath, pathToFileURL } from 'node:url';

const here = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.resolve(here, '../..');
const uiDir = path.join(repoRoot, 'ui');
const guardPath = process.env.GUARD_PATH || path.join(repoRoot, 'ios/Avibe/Resources/SelectionEndGuard.js');
const hasUiDeps = fs.existsSync(path.join(uiDir, 'node_modules/react-markdown/package.json'))
  && fs.existsSync(path.join(uiDir, 'node_modules/jsdom/package.json'));

async function loadMarkdownPipeline() {
  const uiReq = createRequire(path.join(uiDir, 'package.json'));
  const { JSDOM } = uiReq('jsdom');
  const React = uiReq('react');
  const loadEsm = async (pkg) => {
    const p = JSON.parse(fs.readFileSync(path.join(uiDir, 'node_modules', pkg, 'package.json'), 'utf8'));
    const exp = typeof p.exports === 'string'
      ? p.exports
      : (p.exports?.default || p.exports?.['.']?.default || p.exports?.['.'] || p.main);
    return (await import(pathToFileURL(path.join(uiDir, 'node_modules', pkg, exp)).href)).default;
  };
  const ReactMarkdown = await loadEsm('react-markdown');
  const remarkGfm = await loadEsm('remark-gfm');
  const remarkBreaks = await loadEsm('remark-breaks');
  return { JSDOM, React, ReactMarkdown, remarkGfm, remarkBreaks };
}

test('real react-markdown + remark-gfm + remark-breaks DOM covers all four 30917 cases', { skip: !hasUiDeps }, async () => {
  const { JSDOM, React, ReactMarkdown, remarkGfm, remarkBreaks } = await loadMarkdownPipeline();
  const dom = new JSDOM('<div id="root"></div>');
  Object.assign(globalThis, { document: dom.window.document, NodeFilter: dom.window.NodeFilter, Event: dom.window.Event });
  globalThis.window = undefined;

  const req = createRequire(import.meta.url);
  delete req.cache[req.resolve(guardPath)];
  const Guard = req(guardPath);

  const BLOCK = new Set(['P', 'LI', 'H1', 'H2', 'H3', 'H4', 'H5', 'H6', 'BLOCKQUOTE', 'PRE', 'UL', 'OL', 'TABLE']);

  function buildBubble(md, softBreaks) {
    const tree = ReactMarkdown({ children: md, remarkPlugins: softBreaks ? [remarkGfm, remarkBreaks] : [remarkGfm] });
    const mount = (el, parent) => {
      if (el == null || el === false) return;
      if (Array.isArray(el)) return el.forEach((c) => mount(c, parent));
      if (typeof el === 'string' || typeof el === 'number') {
        parent.appendChild(document.createTextNode(String(el)));
        return;
      }
      if (el.type === React.Fragment || el.type === Symbol.for('react.fragment')) return mount(el.props.children, parent);
      const node = document.createElement(el.type);
      parent.appendChild(node);
      mount(el.props.children, node);
    };
    const bubble = document.createElement('div');
    bubble.setAttribute('data-message-bubble', '');
    const inner = document.createElement('div');
    bubble.appendChild(inner);
    document.body.replaceChildren(bubble);
    mount(tree, inner);
    return bubble;
  }

  function layout(bubble, maxRight = 338) {
    const map = new Map();
    let x = 30, y = 200;
    const nl = (gap = 0) => { x = 30; y += 23 + gap; };
    const go = (n) => {
      if (n.nodeType === 3) {
        const data = n.data;
        const rects = new Array(data.length);
        let i = 0;
        while (i < data.length) {
          const ch = data[i];
          if (ch === '\n') { rects[i] = [x, x, y]; i += 1; continue; }
          let j = i + 1;
          if (/[A-Za-z0-9]/.test(ch)) while (j < data.length && /[A-Za-z0-9]/.test(data[j])) j += 1;
          const cw = /[A-Za-z0-9]/.test(ch) ? 9 : 14;
          if (x > 30 && x + (j - i) * cw > maxRight) nl();
          for (let k = i; k < j; k += 1) { rects[k] = [x, x + cw, y]; x += cw; }
          i = j;
        }
        map.set(n, rects);
        return;
      }
      if (n.tagName === 'BR') return nl();
      const isBlock = BLOCK.has(n.tagName);
      if (isBlock && x > 30) nl(8);
      [...n.childNodes].forEach(go);
      if (isBlock && x > 30) nl(8);
    };
    go(bubble);
    return map;
  }

  function run(md, { softBreaks = false, word, finger, maxRight = 338 }) {
    const bubble = buildBubble(md, softBreaks);
    const map = layout(bubble, maxRight);
    const tw = document.createTreeWalker(bubble, 4);
    const texts = [];
    while (tw.nextNode()) texts.push(tw.currentNode);
    dom.window.Range.prototype.getBoundingClientRect = function () {
      const slice = map.get(this.startContainer).slice(this.startOffset, this.endOffset);
      const l = Math.min(...slice.map((a) => a[0]));
      const r = Math.max(...slice.map((a) => a[1]));
      const t = slice[0][2];
      return { left: l, right: r, top: t, bottom: t + 18, width: r - l, height: 18 };
    };
    let cur = null;
    const sel = {
      get rangeCount() { return cur ? 1 : 0; },
      get isCollapsed() { return !cur; },
      getRangeAt() {
        const r = document.createRange();
        r.setStart(cur[0], cur[1]);
        r.setEnd(cur[2], cur[3]);
        return r;
      },
      setBaseAndExtent(a, b, c, d) { cur = [a, b, c, d]; },
    };
    let seq = 0;
    const c = Guard.createCoarseSelectionGuard({ onRequestFollow: (s) => { seq = s; }, setTimer: () => 0, clearTimer: () => {} });
    const s = texts.find((n) => n.data.trim());
    const e = texts.find((n) => n.data.includes(word) && n !== s) || s;
    const off = e.data.indexOf(word) + word.length;
    c.onTouchStart(sel, [{ clientX: 37, clientY: 209 }]);
    cur = [s, 0, s, Math.min(2, s.data.length)];
    c.onSelectionChange(sel);
    c.onNativeTouch(sel, seq, 'start', 37, 209, 37, 209);
    const wTop = map.get(e)[off - 1][2];
    const [fx, fy] = typeof finger === 'function' ? finger(wTop) : finger;
    c.onNativeTouch(sel, seq, 'move', fx, fy);
    cur = [s, 0, e, off];
    c.onSelectionChange(sel);
    const r = document.createRange();
    r.setStart(cur[0], cur[1]);
    r.setEnd(cur[2], cur[3]);
    return r.toString();
  }

  const M = '我们明天上午出发去上海开会讨论新计划，';
  const far = (y) => [330, y + 33];

  // 1) inline <code> right behind mark (same line) + next paragraph first word followed by <code>
  assert.equal(run('请安装好了，`npm`的版本', { word: 'npm', finger: [112, 209] }), '请安装好了，');
  assert.equal(run('改好了，`修复`然后再看', { word: '修复', finger: [84, 209] }), '改好了，');
  assert.equal(run(`${M}\n\n准备 \`npm\` 然后出发`, { word: '准备', finger: far }), M);

  // 2) real <br> + "\n" hard break (agent) & softBreaks single newline (own bubble)
  assert.equal(run(`${M}  \n准备出发去机场`, { softBreaks: false, word: '准备', finger: far }), M);
  assert.equal(run(`${M}\n准备出发去机场`, { softBreaks: true, word: '准备', finger: far }), M);

  // 3) quick drag along line 2: multi-word system selection kept
  assert.equal(run(`${M}准备出发去机场然后一起吃晚饭`, { word: '准备出发去机场', finger: (y) => [330, y + 44], maxRight: 300 }), `${M}准备出发去机场`);

  // 4) one-word heading below mark with finger on it + long first word on plain wrap
  assert.equal(run('好的。\n\n## 总结', { word: '总结', finger: [50, 248] }), '好的。\n总结');
  assert.equal(run('我们明天出发，notifications123的设置项', { word: 'notifications123', finger: [124, 209], maxRight: 200 }), '我们明天出发，');
});
