import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import test from 'node:test';

const require = createRequire(import.meta.url);
const {
  isProtectedPunctuationBoundary,
  graphemeTokens,
  classifyTouchGesture,
  shouldTakeCandidateByRects,
  createCoarseSelectionGuard,
} = require('../Avibe/Resources/SelectionEndGuard.js');

function lineRects(text, startX, top, charW = 14, lineH = 22) {
  const out = new Array(text.length).fill(null);
  let x = startX;
  for (const tok of graphemeTokens(text)) {
    const r = { left: x, right: x + charW, top, bottom: top + lineH };
    for (let i = tok.start; i < tok.end; i++) {
      out[i] = r;
    }
    x += charW;
  }
  return out;
}

function makeRectDOM({ bubbles, scrollY = 0 }) {
  let currentScrollY = scrollY;
  const allTextNodes = [];

  for (const b of bubbles) {
    const bubbleEl = {
      nodeType: 1,
      tagName: 'DIV',
      id: b.id,
      isContentEditable: false,
      parentElement: null,
      matches: (sel) => sel.includes('div'),
    };
    bubbleEl.closest = (sel) => (b.inBubble === false ? null : sel.includes('data-message-bubble') ? bubbleEl : null);
    b.el = bubbleEl;
    b.nodes = [];
    for (const seg of b.segments) {
      const blockEl = seg.blockEl || {
        nodeType: 1,
        tagName: seg.blockTag || 'P',
        isContentEditable: Boolean(seg.editable),
        parentElement: bubbleEl,
        matches: (sel) => sel.includes((seg.blockTag || 'p').toLowerCase()),
        closest: (sel) => bubbleEl.closest(sel),
      };
      const parentEl = seg.inlineTag
        ? {
            nodeType: 1,
            tagName: seg.inlineTag,
            isContentEditable: Boolean(seg.editable),
            parentElement: blockEl,
            matches: (sel) => sel.includes(seg.inlineTag.toLowerCase()),
            closest: (sel) => bubbleEl.closest(sel),
          }
        : blockEl;
      const node = {
        nodeType: 3,
        data: seg.text,
        parentElement: parentEl,
        _bubble: bubbleEl,
        _rects: seg.rects,
      };
      b.nodes.push(node);
      allTextNodes.push(node);
    }
  }

  function shiftedRect(r) {
    return {
      left: r.left,
      right: r.right,
      top: r.top - currentScrollY,
      bottom: r.bottom - currentScrollY,
      width: r.right - r.left,
      height: r.bottom - r.top,
    };
  }

  function nodeIndex(node) {
    return allTextNodes.indexOf(node);
  }

  function makeRange(sn, so, en, eo) {
    return {
      startContainer: sn,
      startOffset: so,
      endContainer: en,
      endOffset: eo,
      setStart(n, o) { this.startContainer = n; this.startOffset = o; },
      setEnd(n, o) { this.endContainer = n; this.endOffset = o; },
      getClientRects() {
        const out = [];
        const a = nodeIndex(this.startContainer);
        const b = nodeIndex(this.endContainer);
        for (let ni = a; ni <= b; ni++) {
          const n = allTextNodes[ni];
          const from = ni === a ? this.startOffset : 0;
          const to = ni === b ? this.endOffset : n.data.length;
          for (let i = from; i < to; i++) {
            const r = n._rects[i];
            if (r) out.push(shiftedRect(r));
          }
        }
        return out;
      },
      getBoundingClientRect() {
        const rs = this.getClientRects();
        if (rs.length === 0) return { left: 0, right: 0, top: 0, bottom: 0, width: 0, height: 0 };
        const left = Math.min(...rs.map((r) => r.left));
        const right = Math.max(...rs.map((r) => r.right));
        const top = Math.min(...rs.map((r) => r.top));
        const bottom = Math.max(...rs.map((r) => r.bottom));
        return { left, right, top, bottom, width: right - left, height: bottom - top };
      },
    };
  }

  globalThis.NodeFilter = { SHOW_TEXT: 4 };
  globalThis.document = {
    activeElement: null,
    createRange: () => makeRange(allTextNodes[0], 0, allTextNodes[0], 0),
    createTreeWalker: (root) => {
      const list = allTextNodes.filter((n) => n._bubble === root);
      let idx = 0;
      return {
        get currentNode() { return list[idx] || null; },
        set currentNode(n) { idx = list.indexOf(n); },
        previousNode() { if (idx > 0) { idx -= 1; return list[idx]; } return null; },
        nextNode() { if (idx >= 0 && idx + 1 < list.length) { idx += 1; return list[idx]; } return null; },
      };
    },
  };

  let curRange = null;
  const writes = [];
  const timers = [];
  let now = 1000;

  const sel = {
    get rangeCount() { return curRange ? 1 : 0; },
    get isCollapsed() {
      return !curRange || (curRange.startContainer === curRange.endContainer && curRange.startOffset === curRange.endOffset);
    },
    getRangeAt: () => curRange,
    setBaseAndExtent(sn, so, en, eo) {
      curRange = makeRange(sn, so, en, eo);
      writes.push({ sn, so, en, eo });
    },
  };

  const controller = createCoarseSelectionGuard({
    nowFn: () => now,
    setTimer: (fn) => { timers.push(fn); return timers.length - 1; },
    clearTimer: (id) => { timers[id] = null; },
    postLiftFallbackMs: 35,
  });

  return {
    bubbles,
    sel,
    controller,
    writes,
    setRange(sn, so, en, eo) { curRange = sn ? makeRange(sn, so, en, eo) : null; },
    getOffsets() { return curRange ? [curRange.startOffset, curRange.endOffset] : null; },
    getNodes() { return curRange ? [curRange.startContainer, curRange.endContainer] : null; },
    setScrollY(y) { currentScrollY = y; },
    advance(ms) { now += ms; },
    runTimers() {
      for (let i = 0; i < timers.length; i++) {
        const fn = timers[i];
        timers[i] = null;
        if (fn) fn();
      }
    },
  };
}

test('isProtectedPunctuationBoundary table', () => {
  const cases = [
    ['ZH question end after mark', '？', '晚', 'end', true],
    ['ZH question start before mark', '天', '？', 'start', true],
    ['ZH comma end', '，', '准', 'end', true],
    ['ZH period end', '。', '下', 'end', true],
    ['ZH bang followed by ASCII digit', '！', '3', 'end', true],
    ['EN word beside ZH comma', 'e', '，', 'end', true],
    ['ZH comma beside ZH char', '，', '查', 'end', true],
    ['JP kana + ideographic comma', '、', 'あ', 'end', true],
    ['JP katakana + full-width period', '。', 'ア', 'end', true],
    ['KR hangul + half-width question mark', '?', '확', 'end', true],
    ['KR hangul + half-width comma', '정', ',', 'start', true],
    ['ZH quotes', '「', '回', 'start', true],
    ['ZH closing quote', '」', '说', 'end', true],
    ['Ellipsis beside ZH char', '…', '明', 'end', true],
    ['Full-width mark followed by emoji', '？', '😀', 'end', true],
    // Must NOT protect:
    ['ZH middle of word without punctuation', '明', '天', 'end', false],
    ['ZH middle of word start without punctuation', '明', '天', 'start', false],
    ['EN middle of word', 'a', 't', 'end', false],
    ['EN half-width comma + space', ',', ' ', 'end', false],
    ['EN apostrophe inside Latin word', "'", 't', 'end', false],
    ['EN period + space', '.', ' ', 'end', false],
    ['Space on inside edge (end)', ' ', '晚', 'end', false],
    ['Space on inside edge (start)', '？', ' ', 'start', false],
    ['Empty both sides', '', '', 'end', false],
  ];
  for (const [name, left, right, side, expected] of cases) {
    assert.equal(isProtectedPunctuationBoundary(left, right, side), expected, name);
  }
});

test('graphemeTokens keeps surrogate pairs, skin tones, and ZWJ emojis intact', () => {
  assert.deepEqual(
    graphemeTokens('回😀晚').map((t) => [t.text, t.start, t.end]),
    [['回', 0, 1], ['😀', 1, 3], ['晚', 3, 4]],
  );
  assert.deepEqual(
    graphemeTokens('好👍🏽？').map((t) => [t.text, t.start, t.end]),
    [['好', 0, 1], ['👍🏽', 1, 5], ['？', 5, 6]],
  );
  const zwj = '？👨‍👩‍👧‍👦晚';
  const toks = graphemeTokens(zwj);
  assert.equal(toks.length, 3);
  assert.equal(toks[1].text, '👨‍👩‍👧‍👦');
});

test('classifyTouchGesture table', () => {
  assert.equal(
    classifyTouchGesture({ hadSelectionOnTouchDown: false, nearHandleOnTouchDown: false, selectionAppearedDuringTouch: true }),
    'coarse_long_press',
  );
  assert.equal(
    classifyTouchGesture({ hadSelectionOnTouchDown: true, nearHandleOnTouchDown: true, selectionAppearedDuringTouch: false }),
    'handle_drag',
  );
  assert.equal(
    classifyTouchGesture({ hadSelectionOnTouchDown: true, nearHandleOnTouchDown: false, selectionAppearedDuringTouch: false }),
    'other',
  );
  assert.equal(
    classifyTouchGesture({ hadSelectionOnTouchDown: false, nearHandleOnTouchDown: false, selectionAppearedDuringTouch: false }),
    'other',
  );
});

test('shouldTakeCandidateByRects: same line, wrapped line, x tie-break by y', () => {
  const m1 = { left: 86, right: 100, top: 200, bottom: 222, width: 14, height: 22 };
  const wSame = { left: 100, right: 114, top: 200, bottom: 222, width: 14, height: 22 };
  assert.equal(shouldTakeCandidateByRects({ side: 'end', markRect: m1, wordRect: wSame, edgeRect: wSame, fingerX: 100, fingerY: 211 }), true);
  assert.equal(shouldTakeCandidateByRects({ side: 'end', markRect: m1, wordRect: wSame, edgeRect: wSame, fingerX: 107, fingerY: 211 }), true);
  assert.equal(shouldTakeCandidateByRects({ side: 'end', markRect: m1, wordRect: wSame, edgeRect: wSame, fingerX: 108, fingerY: 211 }), false);

  // Wrapped line: mark ends line 1 (right=100), word begins line 2 (left=30, mid=37)
  const wNext = { left: 30, right: 44, top: 223, bottom: 245, width: 14, height: 22 };
  assert.equal(shouldTakeCandidateByRects({ side: 'end', markRect: m1, wordRect: wNext, edgeRect: wNext, fingerX: 100, fingerY: 231 }), true);
  assert.equal(shouldTakeCandidateByRects({ side: 'end', markRect: m1, wordRect: wNext, edgeRect: wNext, fingerX: 37, fingerY: 234 }), false);

  // X tie-break by Y when markEdgeX ≈ wordMidX (narrow bubble):
  const mNarrow = { left: 23, right: 37, top: 200, bottom: 222, width: 14, height: 22 };
  assert.equal(shouldTakeCandidateByRects({ side: 'end', markRect: mNarrow, wordRect: wNext, edgeRect: wNext, fingerX: 37, fingerY: 212 }), true);
  assert.equal(shouldTakeCandidateByRects({ side: 'end', markRect: mNarrow, wordRect: wNext, edgeRect: wNext, fingerX: 37, fingerY: 234 }), false);
});

test('lift while moving at 400 pt/s: last move over mark, lifts 3 words later -> keeps committed range', () => {
  const text = '回程哪天？晚两天走';
  const env = makeRectDOM({
    bubbles: [{ id: 'b1', segments: [{ text, rects: lineRects(text, 30, 200) }] }],
  });
  const n = env.bubbles[0].nodes[0];

  env.controller.onNativeTouch(env.sel, 'touchesBegan', 37, 211);
  env.setRange(n, 0, n, 2);
  env.controller.onSelectionChange(env.sel);
  env.setRange(n, 0, n, 4);
  env.controller.onSelectionChange(env.sel);

  env.controller.onNativeTouch(env.sel, 'touchesMoved', 100, 211);
  env.setRange(n, 0, n, 6);
  env.controller.onSelectionChange(env.sel);
  assert.deepEqual(env.getOffsets(), [0, 5]);

  // Finger keeps moving at 400 pt/s for 18 ms and lifts at "走" (x=152).
  env.advance(18);
  env.controller.onNativeTouch(env.sel, 'touchesEnded', 152, 211);
  env.advance(4);
  env.setRange(n, 0, n, 9);
  env.controller.onSelectionChange(env.sel);
  env.runTimers();

  assert.deepEqual(env.getOffsets(), [0, 9]);
});

test('straight down from under "，" on line 1 to line 2 stays on line 2 (both mid-line and end-of-line mark)', () => {
  // Case A: mark mid-line 1 ("明天上午，准备" on line 1, "出发下午到达" on line 2)
  {
    const text = '明天上午，准备出发下午到达';
    const rects = [...lineRects('明天上午，准备', 30, 200), ...lineRects('出发下午到达', 30, 223)];
    const env = makeRectDOM({ bubbles: [{ id: 'b1', segments: [{ text, rects }] }] });
    const n = env.bubbles[0].nodes[0];
    env.controller.onNativeTouch(env.sel, 'touchesBegan', 37, 211);
    env.setRange(n, 0, n, 2);
    env.controller.onSelectionChange(env.sel);
    env.setRange(n, 0, n, 4);
    env.controller.onSelectionChange(env.sel);
    env.controller.onNativeTouch(env.sel, 'touchesMoved', 98, 234);
    env.setRange(n, 0, n, 13);
    env.controller.onSelectionChange(env.sel);
    assert.deepEqual(env.getOffsets(), [0, 13]);
  }
  // Case B: mark at very end of line 1 ("明天上午，" line 1, "准备出发下午到达" line 2), finger straight down to line 2
  {
    const text = '明天上午，准备出发下午到达';
    const rects = [...lineRects('明天上午，', 30, 200), ...lineRects('准备出发下午到达', 30, 223)];
    const env = makeRectDOM({ bubbles: [{ id: 'b1', segments: [{ text, rects }] }] });
    const n = env.bubbles[0].nodes[0];
    env.controller.onNativeTouch(env.sel, 'touchesBegan', 37, 211);
    env.setRange(n, 0, n, 2);
    env.controller.onSelectionChange(env.sel);
    env.setRange(n, 0, n, 4);
    env.controller.onSelectionChange(env.sel);
    env.controller.onNativeTouch(env.sel, 'touchesMoved', 98, 234);
    env.setRange(n, 0, n, 13);
    env.controller.onSelectionChange(env.sel);
    assert.deepEqual(env.getOffsets(), [0, 13]);
  }
});

test('into next bubble and back: leaves cross-bubble untouched, resumes cleanly when back in first bubble', () => {
  const t1 = '回程哪天？晚两天走';
  const t2 = '好的收到';
  const env = makeRectDOM({
    bubbles: [
      { id: 'b1', segments: [{ text: t1, rects: lineRects(t1, 30, 200) }] },
      { id: 'b2', segments: [{ text: t2, rects: lineRects(t2, 30, 260) }] },
    ],
  });
  const n1 = env.bubbles[0].nodes[0];
  const n2 = env.bubbles[1].nodes[0];

  env.controller.onNativeTouch(env.sel, 'touchesBegan', 37, 211);
  env.setRange(n1, 0, n1, 2);
  env.controller.onSelectionChange(env.sel);
  env.controller.onNativeTouch(env.sel, 'touchesMoved', 100, 211);
  env.setRange(n1, 0, n1, 6);
  env.controller.onSelectionChange(env.sel);
  assert.deepEqual(env.getOffsets(), [0, 5]);

  // Cross into bubble 2: must NOT pull back into bubble 1.
  env.setRange(n1, 0, n2, 2);
  env.controller.onSelectionChange(env.sel);
  env.controller.onNativeTouch(env.sel, 'touchesMoved', 100, 271);
  assert.equal(env.getNodes()[1], n2);
  assert.deepEqual(env.getOffsets(), [0, 2]);

  // Drag back up into bubble 1 at "？": works cleanly again.
  env.controller.onNativeTouch(env.sel, 'touchesMoved', 100, 211);
  env.setRange(n1, 0, n1, 6);
  env.controller.onSelectionChange(env.sel);
  assert.equal(env.getNodes()[1], n1);
  assert.deepEqual(env.getOffsets(), [0, 5]);
});

test('late own selectionchange after lift does NOT consume post-lift restore before system commit', () => {
  const text = '回程哪天？晚两天走';
  const env = makeRectDOM({ bubbles: [{ id: 'b1', segments: [{ text, rects: lineRects(text, 30, 200) }] }] });
  const n = env.bubbles[0].nodes[0];

  env.controller.onNativeTouch(env.sel, 'touchesBegan', 37, 211);
  env.setRange(n, 0, n, 2);
  env.controller.onSelectionChange(env.sel);
  env.controller.onNativeTouch(env.sel, 'touchesMoved', 100, 211);
  env.setRange(n, 0, n, 6);
  env.controller.onSelectionChange(env.sel);
  assert.deepEqual(env.getOffsets(), [0, 5]);

  // First own async selectionchange arrives.
  env.advance(2);
  env.controller.onSelectionChange(env.sel);
  // Finger lifts at "？" (x=100).
  env.advance(10);
  env.controller.onNativeTouch(env.sel, 'touchesEnded', 100, 211);
  // Second late own event still showing [0,5] arrives after lift -> must NOT consume pending!
  env.advance(2);
  env.controller.onSelectionChange(env.sel);
  // System's final +5ms commit [0,6] arrives -> MUST restore once back to [0,5]!
  env.advance(3);
  env.setRange(n, 0, n, 6);
  env.controller.onSelectionChange(env.sel);
  assert.deepEqual(env.getOffsets(), [0, 5]);

  // Subsequent unrelated change is NOT overridden (consumed once).
  env.advance(20);
  env.setRange(n, 0, n, 7);
  env.controller.onSelectionChange(env.sel);
  assert.deepEqual(env.getOffsets(), [0, 7]);
  env.runTimers();
  assert.deepEqual(env.getOffsets(), [0, 7]);
});

test('autoscroll mid-drag reads fresh character rects', () => {
  // Wrapped line shifts up by 80px due to autoscroll mid-drag.
  const text = '回程哪天？晚两天走';
  const rects = [...lineRects('回程哪天？', 30, 300), ...lineRects('晚两天走', 30, 323)];
  const env = makeRectDOM({ bubbles: [{ id: 'b1', segments: [{ text, rects }] }] });
  const n = env.bubbles[0].nodes[0];

  env.controller.onNativeTouch(env.sel, 'touchesBegan', 37, 311);
  env.setRange(n, 0, n, 2);
  env.controller.onSelectionChange(env.sel);

  // Page autoscrolls up by 80px (line 1 is now y=220..242, line 2 is y=243..265).
  env.setScrollY(80);
  env.controller.onNativeTouch(env.sel, 'touchesMoved', 100, 231);
  env.setRange(n, 0, n, 6);
  env.controller.onSelectionChange(env.sel);
  assert.deepEqual(env.getOffsets(), [0, 5]);
});

test('mark followed by emoji (surrogate pair and skin-tone cluster) stops cleanly without cutting emoji', () => {
  for (const [text, markEnd, emojiEnd] of [
    ['回程哪天？😀晚', 5, 7],
    ['回程哪天？👍🏽晚', 5, 9],
  ]) {
    const env = makeRectDOM({ bubbles: [{ id: 'b1', segments: [{ text, rects: lineRects(text, 30, 200) }] }] });
    const n = env.bubbles[0].nodes[0];

    env.controller.onNativeTouch(env.sel, 'touchesBegan', 37, 211);
    env.setRange(n, 0, n, 2);
    env.controller.onSelectionChange(env.sel);

    // Finger over "？" (x=99): stops at markEnd=5 (before emoji).
    env.controller.onNativeTouch(env.sel, 'touchesMoved', 99, 211);
    env.setRange(n, 0, n, emojiEnd);
    env.controller.onSelectionChange(env.sel);
    assert.deepEqual(env.getOffsets(), [0, markEnd], `stops before emoji in ${text}`);

    // Finger past emoji midpoint (x=110): keeps full emoji (never cuts surrogate/skin-tone).
    env.controller.onNativeTouch(env.sel, 'touchesMoved', 110, 211);
    env.setRange(n, 0, n, emojiEnd);
    env.controller.onSelectionChange(env.sel);
    assert.deepEqual(env.getOffsets(), [0, emojiEnd], `keeps intact emoji in ${text}`);
  }
});

test('two marks in a row ("？！" and "……") stop cleanly after the second mark', () => {
  for (const [text, sysEnd, expectedEnd, fingerX] of [
    ['回程哪天？！晚两天走', 7, 6, 112],
    ['好的……明天见', 6, 4, 84],
  ]) {
    const env = makeRectDOM({ bubbles: [{ id: 'b1', segments: [{ text, rects: lineRects(text, 30, 200) }] }] });
    const n = env.bubbles[0].nodes[0];
    env.controller.onNativeTouch(env.sel, 'touchesBegan', 37, 211);
    env.setRange(n, 0, n, 2);
    env.controller.onSelectionChange(env.sel);
    env.controller.onNativeTouch(env.sel, 'touchesMoved', fingerX, 211);
    env.setRange(n, 0, n, sysEnd);
    env.controller.onSelectionChange(env.sel);
    assert.deepEqual(env.getOffsets(), [0, expectedEnd], text);
  }
});

test('mark inside bold or link (split text nodes) stops cleanly after the mark', () => {
  for (const inlineTag of ['STRONG', 'A']) {
    const blockEl = {
      nodeType: 1,
      tagName: 'P',
      isContentEditable: false,
      parentElement: null,
      matches: (s) => s.includes('p'),
      closest: () => null,
    };
    const env = makeRectDOM({
      bubbles: [{
        id: 'b1',
        segments: [
          { text: '回程', rects: lineRects('回程', 30, 200), blockEl },
          { text: '哪天？', rects: lineRects('哪天？', 58, 200), blockEl, inlineTag },
          { text: '晚两天走', rects: lineRects('晚两天走', 100, 200), blockEl },
        ],
      }],
    });
    blockEl.parentElement = env.bubbles[0].el;
    blockEl.closest = (s) => env.bubbles[0].el.closest(s);
    const [n0, n1, n2] = env.bubbles[0].nodes;

    env.controller.onNativeTouch(env.sel, 'touchesBegan', 37, 211);
    env.setRange(n0, 0, n0, 2);
    env.controller.onSelectionChange(env.sel);

    // System jumps across inline element boundary into n2 offset 1 ("晚").
    env.controller.onNativeTouch(env.sel, 'touchesMoved', 99, 211);
    env.setRange(n0, 0, n2, 1);
    env.controller.onSelectionChange(env.sel);

    assert.equal(env.getNodes()[0], n0);
    assert.equal(env.getNodes()[1], n1, `ends inside <${inlineTag}> right after mark`);
    assert.deepEqual(env.getOffsets(), [0, 3]);
  }
});

test('mark at the very end of the message leaves system range untouched', () => {
  const text = '回程哪天？';
  const env = makeRectDOM({ bubbles: [{ id: 'b1', segments: [{ text, rects: lineRects(text, 30, 200) }] }] });
  const n = env.bubbles[0].nodes[0];

  env.controller.onNativeTouch(env.sel, 'touchesBegan', 37, 211);
  env.setRange(n, 0, n, 2);
  env.controller.onSelectionChange(env.sel);
  env.controller.onNativeTouch(env.sel, 'touchesMoved', 98, 211);
  env.setRange(n, 0, n, 5);
  env.controller.onSelectionChange(env.sel);
  env.controller.onNativeTouch(env.sel, 'touchesEnded', 98, 211);
  env.runTimers();

  assert.deepEqual(env.getOffsets(), [0, 5]);
  assert.equal(env.writes.length, 0);
});

test('"航班改签！3点半起飞" gives 5 whether WebKit jumps to 7 ("3点") or 10 ("3点半起飞")', () => {
  const text = '航班改签！3点半起飞';
  for (const sysJumpEnd of [7, 10]) {
    const env = makeRectDOM({ bubbles: [{ id: 'b1', segments: [{ text, rects: lineRects(text, 30, 200) }] }] });
    const n = env.bubbles[0].nodes[0];
    env.controller.onNativeTouch(env.sel, 'touchesBegan', 37, 211);
    env.setRange(n, 0, n, 2);
    env.controller.onSelectionChange(env.sel);
    env.controller.onNativeTouch(env.sel, 'touchesMoved', 99, 211);
    env.setRange(n, 0, n, sysJumpEnd);
    env.controller.onSelectionChange(env.sel);
    assert.deepEqual(env.getOffsets(), [0, 5], `sysJumpEnd=${sysJumpEnd}`);
  }
});

test('handle drag, cleared selection, missing bubble attributes, and editable fields do nothing', () => {
  // Handle drag
  {
    const text = '回程哪天？晚两天走';
    const env = makeRectDOM({ bubbles: [{ id: 'b1', segments: [{ text, rects: lineRects(text, 30, 200) }] }] });
    const n = env.bubbles[0].nodes[0];
    env.setRange(n, 0, n, 2);
    env.controller.onNativeTouch(env.sel, 'touchesBegan', 58, 228);
    env.controller.onNativeTouch(env.sel, 'touchesMoved', 99, 228);
    env.setRange(n, 0, n, 6);
    env.controller.onSelectionChange(env.sel);
    env.controller.onNativeTouch(env.sel, 'touchesEnded', 99, 228);
    env.runTimers();
    assert.equal(env.writes.length, 0);
  }
  // Missing bubble attributes and editable
  for (const cfg of [{ inBubble: false, editable: false }, { inBubble: true, editable: true }]) {
    const text = '回程哪天？晚两天走';
    const env = makeRectDOM({
      bubbles: [{ id: 'b1', inBubble: cfg.inBubble, segments: [{ text, rects: lineRects(text, 30, 200), editable: cfg.editable }] }],
    });
    const n = env.bubbles[0].nodes[0];
    env.controller.onNativeTouch(env.sel, 'touchesBegan', 37, 211);
    env.setRange(n, 0, n, 2);
    env.controller.onSelectionChange(env.sel);
    env.controller.onNativeTouch(env.sel, 'touchesMoved', 99, 211);
    env.setRange(n, 0, n, 6);
    env.controller.onSelectionChange(env.sel);
    env.controller.onNativeTouch(env.sel, 'touchesEnded', 99, 211);
    env.runTimers();
    assert.equal(env.writes.length, 0);
  }
  // Cleared selection
  {
    const text = '回程哪天？晚两天走';
    const env = makeRectDOM({ bubbles: [{ id: 'b1', segments: [{ text, rects: lineRects(text, 30, 200) }] }] });
    const n = env.bubbles[0].nodes[0];
    env.controller.onNativeTouch(env.sel, 'touchesBegan', 37, 211);
    env.setRange(n, 0, n, 2);
    env.controller.onSelectionChange(env.sel);
    env.controller.onNativeTouch(env.sel, 'touchesMoved', 99, 211);
    env.setRange(n, 0, n, 6);
    env.controller.onSelectionChange(env.sel);
    env.controller.onNativeTouch(env.sel, 'touchesEnded', 99, 211);
    env.setRange(null);
    env.controller.onSelectionChange(env.sel);
    env.runTimers();
    assert.equal(env.writes.length, 1);
  }
});
