import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import test from 'node:test';

const require = createRequire(import.meta.url);
const {
  isProtectedPunctuationBoundary,
  graphemeTokens,
  isSingleWord,
  classifyTouchGesture,
  shouldTakeCandidateByRects,
  isPointNearSelectionHandle,
  createCoarseSelectionGuard,
} = require('../Avibe/Resources/SelectionEndGuard.js');

function lineRects(text, startX, top, charW = 14, lineH = 22) {
  const out = new Array(text.length).fill(null);
  let x = startX;
  for (const tok of graphemeTokens(text)) {
    const r = { left: x, right: x + charW, top, bottom: top + lineH };
    for (let i = tok.start; i < tok.end; i++) out[i] = r;
    x += charW;
  }
  return out;
}

function makeRectDOM({ bubbles, scrollY = 0 }) {
  let currentScrollY = scrollY;
  const allTextNodes = [];
  const allWalkerNodes = [];

  for (const b of bubbles) {
    const bubbleAttr = b.attr || 'data-message-bubble';
    const bubbleEl = {
      nodeType: 1,
      tagName: 'DIV',
      id: b.id,
      isContentEditable: false,
      parentElement: null,
      childNodes: [],
    };
    bubbleEl.closest = (sel) => {
      if (b.inBubble === false) return null;
      return sel.includes(`[${bubbleAttr}]`) ? bubbleEl : null;
    };
    b.el = bubbleEl;
    b.nodes = [];
    for (const seg of b.segments) {
      if (seg.br) {
        const brEl = { nodeType: 1, tagName: 'BR', parentElement: seg.blockEl || bubbleEl, _bubble: bubbleEl };
        if (seg.blockEl && seg.blockEl.childNodes) seg.blockEl.childNodes.push(brEl);
        allWalkerNodes.push(brEl);
        continue;
      }
      const blockEl = seg.blockEl || {
        nodeType: 1,
        tagName: seg.blockTag || 'P',
        isContentEditable: Boolean(seg.editable),
        parentElement: bubbleEl,
        childNodes: [],
        closest: (sel) => bubbleEl.closest(sel),
      };
      const parentEl = seg.inlineTag
        ? {
            nodeType: 1,
            tagName: seg.inlineTag,
            isContentEditable: Boolean(seg.editable),
            parentElement: blockEl,
            childNodes: [],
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
      parentEl.childNodes.push(node);
      if (seg.inlineTag) blockEl.childNodes.push(parentEl);
      b.nodes.push(node);
      allTextNodes.push(node);
      allWalkerNodes.push(node);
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
        if (a < 0 || b < 0) return out;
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

  globalThis.NodeFilter = { SHOW_ELEMENT: 1, SHOW_TEXT: 4 };
  globalThis.document = {
    activeElement: null,
    createRange: () => makeRange(allTextNodes[0], 0, allTextNodes[0], 0),
    createTreeWalker: (root) => {
      const list = allWalkerNodes.filter((n) => n._bubble === root);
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
  let lastWriteDir = null;
  const writes = [];
  const timers = [];
  let followRequests = 0;
  let now = 1000;

  const sel = {
    get rangeCount() { return curRange ? 1 : 0; },
    get isCollapsed() {
      return !curRange || (curRange.startContainer === curRange.endContainer && curRange.startOffset === curRange.endOffset);
    },
    getRangeAt: () => curRange,
    setBaseAndExtent(baseNode, baseOffset, extentNode, extentOffset) {
      const a = nodeIndex(baseNode);
      const b = nodeIndex(extentNode);
      const backwards = a > b || (a === b && baseOffset > extentOffset);
      lastWriteDir = backwards ? 'backward' : 'forward';
      const sn = backwards ? extentNode : baseNode;
      const so = backwards ? extentOffset : baseOffset;
      const en = backwards ? baseNode : extentNode;
      const eo = backwards ? baseOffset : extentOffset;
      curRange = makeRange(sn, so, en, eo);
      writes.push({ baseNode, baseOffset, extentNode, extentOffset, sn, so, en, eo, dir: lastWriteDir });
    },
  };

  const controller = createCoarseSelectionGuard({
    nowFn: () => now,
    setTimer: (fn) => { timers.push(fn); return timers.length - 1; },
    clearTimer: (id) => { timers[id] = null; },
    onRequestFollow: () => { followRequests += 1; },
    postLiftMs: 35,
  });

  const touchStart = (x, y, extraTouches = []) => {
    controller.onTouchStart(sel, [{ clientX: x, clientY: y }, ...extraTouches]);
  };

  return {
    bubbles,
    sel,
    controller,
    writes,
    touchStart,
    get followRequests() { return followRequests; },
    get lastWriteDir() { return lastWriteDir; },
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

// ============================================================
// Pure rule table tests
// ============================================================

test('isProtectedPunctuationBoundary table', () => {
  const cases = [
    ['ZH question end', '？', '晚', 'end', true],
    ['ZH question start', '天', '？', 'start', true],
    ['ZH comma end', '，', '准', 'end', true],
    ['ZH period end', '。', '下', 'end', true],
    ['ZH bang + ASCII digit', '！', '3', 'end', true],
    ['EN beside ZH comma', 'e', '，', 'end', true],
    ['JP kana + ideographic comma', '、', 'あ', 'end', true],
    ['JP katakana + full-width period', '。', 'ア', 'end', true],
    ['KR hangul + half-width ?', '?', '확', 'end', true],
    ['KR hangul + half-width ,', '정', ',', 'start', true],
    ['ZH opening quote', '「', '回', 'start', true],
    ['ZH closing quote', '」', '说', 'end', true],
    ['Ellipsis beside ZH', '…', '明', 'end', true],
    ['Full-width mark + emoji', '？', '😀', 'end', true],
    ['ZH middle of word (no mark)', '明', '天', 'end', false],
    ['ZH middle of word start (no mark)', '明', '天', 'start', false],
    ['EN middle of word', 'a', 't', 'end', false],
    ['EN half-width comma + space', ',', ' ', 'end', false],
    ['EN apostrophe inside Latin', "'", 't', 'end', false],
    ['Space on inside edge end', ' ', '晚', 'end', false],
    ['Space on inside edge start', '？', ' ', 'start', false],
    ['Empty both sides', '', '', 'end', false],
  ];
  for (const [name, left, right, side, expected] of cases) {
    assert.equal(isProtectedPunctuationBoundary(left, right, side), expected, name);
  }
});

test('graphemeTokens & isSingleWord', () => {
  assert.deepEqual(
    graphemeTokens('回😀晚').map((t) => [t.text, t.start, t.end]),
    [['回', 0, 1], ['😀', 1, 3], ['晚', 3, 4]],
  );
  assert.deepEqual(
    graphemeTokens('好👍🏽？').map((t) => [t.text, t.start, t.end]),
    [['好', 0, 1], ['👍🏽', 1, 5], ['？', 5, 6]],
  );
  assert.equal(isSingleWord('晚'), true);
  assert.equal(isSingleWord('准备'), true);
  assert.equal(isSingleWord('😀'), true);
  assert.equal(isSingleWord('晚两天走'), false);
  assert.equal(isSingleWord('好的我知道了'), false);
  assert.equal(isSingleWord('3点半起飞'), false);
});

test('classifyTouchGesture & isPointNearSelectionHandle (dx/dy box 44 pt)', () => {
  assert.equal(classifyTouchGesture({ hadSelectionOnTouchDown: false, nearHandleOnTouchDown: false, selectionAppearedDuringTouch: true }), 'coarse_long_press');
  assert.equal(classifyTouchGesture({ hadSelectionOnTouchDown: true, nearHandleOnTouchDown: true, selectionAppearedDuringTouch: false }), 'handle_drag');
  assert.equal(classifyTouchGesture({ hadSelectionOnTouchDown: false, nearHandleOnTouchDown: false, selectionAppearedDuringTouch: false }), 'other');

  const fakeSel = {
    rangeCount: 1,
    isCollapsed: false,
    getRangeAt: () => ({
      getClientRects: () => [{ left: 100, right: 150, top: 200, bottom: 222, width: 50, height: 22 }],
    }),
  };
  // Reader A P3-1: dx=36, dy=30 (Euclidean 46.9 > 44, but each <= 44!) must count as near handle.
  assert.equal(isPointNearSelectionHandle(fakeSel, 100 - 36, 200 - 6 - 30), true);
  assert.equal(isPointNearSelectionHandle(fakeSel, 150 + 44, 222 + 6 + 44), true);
  assert.equal(isPointNearSelectionHandle(fakeSel, 150 + 45, 222), false);
});

// ============================================================
// Reader A P1-1 (A, B, C, C2) & Reader B P1-4 (line-2 jump)
// ============================================================

test('Reader A case A: overshoot right of short last line keeps last clause', () => {
  const l1 = '明天上午我们一起去机场确认一下，';
  const l2 = '好的我知道了';
  const text = l1 + l2;
  const rects = [...lineRects(l1, 30, 200), ...lineRects(l2, 30, 223)];
  const env = makeRectDOM({ bubbles: [{ id: 'b1', segments: [{ text, rects }] }] });
  const n = env.bubbles[0].nodes[0];

  env.touchStart(37, 211);
  env.setRange(n, 0, n, 2); env.controller.onSelectionChange(env.sel);
  env.controller.onNativeTouch(env.sel, 'start', 37, 211, 37, 211);
  env.controller.onNativeTouch(env.sel, 'move', 215, 234);
  env.setRange(n, 0, n, text.length); env.controller.onSelectionChange(env.sel);
  assert.deepEqual(env.getOffsets(), [0, text.length]);

  // Also lower at x=250, y=262 and after lift:
  env.controller.onNativeTouch(env.sel, 'move', 250, 262);
  env.controller.onNativeTouch(env.sel, 'ended', 250, 262);
  env.setRange(n, 0, n, text.length); env.controller.onSelectionChange(env.sel);
  env.runTimers();
  assert.deepEqual(env.getOffsets(), [0, text.length]);
});

test('Reader A case B: below single line at left (x=60, y=245) keeps whole line', () => {
  const text = '回程哪天？晚两天走';
  const env = makeRectDOM({ bubbles: [{ id: 'b1', segments: [{ text, rects: lineRects(text, 30, 200) }] }] });
  const n = env.bubbles[0].nodes[0];

  env.touchStart(37, 211);
  env.setRange(n, 0, n, 2); env.controller.onSelectionChange(env.sel);
  env.controller.onNativeTouch(env.sel, 'start', 37, 211, 37, 211);
  env.controller.onNativeTouch(env.sel, 'move', 60, 245);
  env.setRange(n, 0, n, text.length); env.controller.onSelectionChange(env.sel);
  assert.deepEqual(env.getOffsets(), [0, text.length]);
});

test('Reader A case C: mirror upwards slightly left of line 1 start keeps line 1', () => {
  const l1 = '小王昨天晚上在电话里跟我们大家一起说';
  const l2 = '「回程哪天」';
  const text = l1 + l2;
  const rects = [...lineRects(l1, 30, 200), ...lineRects(l2, 30, 223)];
  const env = makeRectDOM({ bubbles: [{ id: 'b1', segments: [{ text, rects }] }] });
  const n = env.bubbles[0].nodes[0];

  env.touchStart(65, 234);
  env.setRange(n, l1.length + 1, n, l1.length + 3); env.controller.onSelectionChange(env.sel);
  env.controller.onNativeTouch(env.sel, 'start', 65, 234, 65, 234);
  env.controller.onNativeTouch(env.sel, 'move', 22, 211);
  env.setRange(n, 0, n, l1.length + 3); env.controller.onSelectionChange(env.sel);
  assert.deepEqual(env.getOffsets(), [0, l1.length + 3]);
});

test('Reader A case C2: finger above first line keeps prefix before opening quote', () => {
  const text = '他说「回程哪天」';
  const env = makeRectDOM({ bubbles: [{ id: 'b1', segments: [{ text, rects: lineRects(text, 30, 200) }] }] });
  const n = env.bubbles[0].nodes[0];

  env.touchStart(80, 211);
  env.setRange(n, 3, n, 5); env.controller.onSelectionChange(env.sel);
  env.controller.onNativeTouch(env.sel, 'start', 80, 211, 80, 211);
  env.controller.onNativeTouch(env.sel, 'move', 100, 180);
  env.setRange(n, 0, n, 5); env.controller.onSelectionChange(env.sel);
  assert.deepEqual(env.getOffsets(), [0, 5]);
});

test('Reader B P1-4: finger right of short line 2 does NOT snap back up to line 1', () => {
  const l1 = '明天上午我们一起去机场，确认一下回程哪天？';
  const l2 = '晚两天走';
  const text = l1 + l2;
  const rects = [...lineRects(l1, 30, 200), ...lineRects(l2, 30, 223)];
  const env = makeRectDOM({ bubbles: [{ id: 'b1', segments: [{ text, rects }] }] });
  const n = env.bubbles[0].nodes[0];

  env.touchStart(37, 211);
  env.setRange(n, 0, n, 2); env.controller.onSelectionChange(env.sel);
  env.controller.onNativeTouch(env.sel, 'start', 37, 211, 37, 211);
  env.controller.onNativeTouch(env.sel, 'move', 185, 234);
  env.setRange(n, 0, n, text.length); env.controller.onSelectionChange(env.sel);
  assert.deepEqual(env.getOffsets(), [0, text.length]);
});

// ============================================================
// Lift cases (P2-1, P2-2, P3-3 thumb roll, timer-only, 400 pt/s)
// ============================================================

test('Reader A P2-1: quick flick lift before drag selectionchange still corrects', () => {
  const text = '回程哪天？晚两天走';
  const env = makeRectDOM({ bubbles: [{ id: 'b1', segments: [{ text, rects: lineRects(text, 30, 200) }] }] });
  const n = env.bubbles[0].nodes[0];

  env.touchStart(65, 211);
  env.setRange(n, 2, n, 4); env.controller.onSelectionChange(env.sel);
  assert.equal(env.followRequests, 1);
  // Finger lifted BEFORE any drag selectionchange; App delivers ended(down, lift) directly:
  env.controller.onNativeTouch(env.sel, 'ended', 99, 211, 65, 211);
  env.advance(4);
  env.setRange(n, 2, n, 6); env.controller.onSelectionChange(env.sel);
  assert.deepEqual(env.getOffsets(), [2, 5]);
});

test('Reader A P2-2: post-lift window corrects EVERY system commit for 35ms, then stops', () => {
  const text = '回程哪天？晚两天走';
  const env = makeRectDOM({ bubbles: [{ id: 'b1', segments: [{ text, rects: lineRects(text, 30, 200) }] }] });
  const n = env.bubbles[0].nodes[0];

  env.touchStart(37, 211);
  env.setRange(n, 0, n, 2); env.controller.onSelectionChange(env.sel);
  env.controller.onNativeTouch(env.sel, 'start', 37, 211, 37, 211);
  env.controller.onNativeTouch(env.sel, 'move', 99, 211);
  env.controller.onNativeTouch(env.sel, 'ended', 99, 211);

  // First queued drag update after lift:
  env.advance(2);
  env.setRange(n, 0, n, 6); env.controller.onSelectionChange(env.sel);
  assert.deepEqual(env.getOffsets(), [0, 5]);

  // Second final system commit 4ms later: MUST STILL be corrected!
  env.advance(4);
  env.setRange(n, 0, n, 6); env.controller.onSelectionChange(env.sel);
  assert.deepEqual(env.getOffsets(), [0, 5]);

  // After the 35ms timer expires, window is closed and future changes are untouched:
  env.advance(35);
  env.runTimers();
  env.setRange(n, 0, n, 7); env.controller.onSelectionChange(env.sel);
  assert.deepEqual(env.getOffsets(), [0, 7]);
});

test('timer-only post-lift restore (when no post-lift selectionchange arrives)', () => {
  const text = '回程哪天？晚两天走';
  const env = makeRectDOM({ bubbles: [{ id: 'b1', segments: [{ text, rects: lineRects(text, 30, 200) }] }] });
  const n = env.bubbles[0].nodes[0];

  env.touchStart(37, 211);
  env.setRange(n, 0, n, 2); env.controller.onSelectionChange(env.sel);
  env.controller.onNativeTouch(env.sel, 'start', 37, 211, 37, 211);
  env.controller.onNativeTouch(env.sel, 'move', 99, 211);
  env.controller.onNativeTouch(env.sel, 'ended', 99, 211);
  // System silently mutated selection to [0,6] without firing selectionchange; 35ms timer restores it:
  env.setRange(n, 0, n, 6);
  env.runTimers();
  assert.deepEqual(env.getOffsets(), [0, 5]);
});

test('Reader A P3-3: thumb roll <= 6 pt at lift keeps what was shown on screen; > 6 pt honors lift', () => {
  const text = '回程哪天？晚两天走';
  // "？" is [86..100], "晚" is [100..114] (mid=107).
  // Shown at x=105 (<=107 -> [0,5]), thumb rolls 3 pt to x=108 (>107) on lift -> keeps [0,5].
  {
    const env = makeRectDOM({ bubbles: [{ id: 'b1', segments: [{ text, rects: lineRects(text, 30, 200) }] }] });
    const n = env.bubbles[0].nodes[0];
    env.touchStart(37, 211);
    env.setRange(n, 0, n, 2); env.controller.onSelectionChange(env.sel);
    env.controller.onNativeTouch(env.sel, 'start', 37, 211, 37, 211);
    env.controller.onNativeTouch(env.sel, 'move', 105, 211);
    env.setRange(n, 0, n, 6); env.controller.onSelectionChange(env.sel);
    assert.deepEqual(env.getOffsets(), [0, 5]);

    env.controller.onNativeTouch(env.sel, 'ended', 108, 211);
    env.setRange(n, 0, n, 6); env.controller.onSelectionChange(env.sel);
    assert.deepEqual(env.getOffsets(), [0, 5]);
  }
  // Lifted 50 pt further right (400 pt/s fast move) -> honors lift [0,9].
  {
    const env = makeRectDOM({ bubbles: [{ id: 'b1', segments: [{ text, rects: lineRects(text, 30, 200) }] }] });
    const n = env.bubbles[0].nodes[0];
    env.touchStart(37, 211);
    env.setRange(n, 0, n, 2); env.controller.onSelectionChange(env.sel);
    env.controller.onNativeTouch(env.sel, 'start', 37, 211, 37, 211);
    env.controller.onNativeTouch(env.sel, 'move', 100, 211);
    env.setRange(n, 0, n, 6); env.controller.onSelectionChange(env.sel);
    assert.deepEqual(env.getOffsets(), [0, 5]);

    env.controller.onNativeTouch(env.sel, 'ended', 152, 211);
    env.setRange(n, 0, n, 9); env.controller.onSelectionChange(env.sel);
    env.runTimers();
    assert.deepEqual(env.getOffsets(), [0, 9]);
  }
});

// ============================================================
// Start side (backwards), move-only, cancel, blocks, <br>, own bubble,
// handle drag across mark, multi-touch, RTL, element edge, offset calibration
// ============================================================

test('start side (dragging backwards): stops before mark, preserves backward base/extent, respects midpoint', () => {
  const text = '回程哪天？晚两天走';
  // "天"=[72..86] (mid=79), "？"=[86..100], "晚"=[100..114], "两"=[114..128]
  const env = makeRectDOM({ bubbles: [{ id: 'b1', segments: [{ text, rects: lineRects(text, 30, 200) }] }] });
  const n = env.bubbles[0].nodes[0];

  env.touchStart(120, 211);
  env.setRange(n, 6, n, 7); env.controller.onSelectionChange(env.sel);
  env.controller.onNativeTouch(env.sel, 'start', 120, 211, 120, 211);

  // Drag left to "？" (x=90 >= 79): system jumps to [3,7] ("天？晚两") -> corrected to [4,7] ("？晚两")!
  env.controller.onNativeTouch(env.sel, 'move', 90, 211);
  env.setRange(n, 3, n, 7); env.controller.onSelectionChange(env.sel);
  assert.deepEqual(env.getOffsets(), [4, 7]);
  assert.equal(env.lastWriteDir, 'backward', 'backward drag keeps base at end, extent at start');

  // Drag further left past "天" midpoint (x=75 < 79): leaves system's [3,7]!
  env.controller.onNativeTouch(env.sel, 'move', 75, 211);
  env.setRange(n, 3, n, 7); env.controller.onSelectionChange(env.sel);
  assert.deepEqual(env.getOffsets(), [3, 7]);
});

test('move-only live evaluation adjusts without needing a second selectionchange', () => {
  const text = '回程哪天？晚两天走';
  const env = makeRectDOM({ bubbles: [{ id: 'b1', segments: [{ text, rects: lineRects(text, 30, 200) }] }] });
  const n = env.bubbles[0].nodes[0];

  env.touchStart(37, 211);
  env.setRange(n, 0, n, 2); env.controller.onSelectionChange(env.sel);
  env.controller.onNativeTouch(env.sel, 'start', 37, 211, 37, 211);
  // System sets [0,6] while finger is past midpoint (x=112) -> left at [0,6].
  env.controller.onNativeTouch(env.sel, 'move', 112, 211);
  env.setRange(n, 0, n, 6); env.controller.onSelectionChange(env.sel);
  assert.deepEqual(env.getOffsets(), [0, 6]);
  // Finger slides back onto "？" (x=98) with NO new selectionchange -> move-only adjusts to [0,5]!
  env.controller.onNativeTouch(env.sel, 'move', 98, 211);
  assert.deepEqual(env.getOffsets(), [0, 5]);
});

test('touchesCancelled clears drag & post-lift state so later system changes are untouched', () => {
  const text = '回程哪天？晚两天走';
  const env = makeRectDOM({ bubbles: [{ id: 'b1', segments: [{ text, rects: lineRects(text, 30, 200) }] }] });
  const n = env.bubbles[0].nodes[0];

  env.touchStart(37, 211);
  env.setRange(n, 0, n, 2); env.controller.onSelectionChange(env.sel);
  env.controller.onNativeTouch(env.sel, 'start', 37, 211, 37, 211);
  env.controller.onNativeTouch(env.sel, 'move', 99, 211);
  env.controller.onNativeTouch(env.sel, 'cancelled', 0, 0);
  env.setRange(n, 0, n, 6); env.controller.onSelectionChange(env.sel);
  env.runTimers();
  assert.deepEqual(env.getOffsets(), [0, 6]);
  assert.equal(env.writes.length, 0);
});

test('two blocks (<p> to <p>) and <br> stop the walk', () => {
  // Two <p> blocks inside one bubble
  {
    const env = makeRectDOM({
      bubbles: [{
        id: 'b1',
        segments: [
          { text: '回程哪天？', rects: lineRects('回程哪天？', 30, 200), blockTag: 'P' },
          { text: '晚两天走', rects: lineRects('晚两天走', 30, 223), blockTag: 'P' },
        ],
      }],
    });
    const [n0, n1] = env.bubbles[0].nodes;
    env.touchStart(37, 211);
    env.setRange(n0, 0, n0, 2); env.controller.onSelectionChange(env.sel);
    env.controller.onNativeTouch(env.sel, 'start', 37, 211, 37, 211);
    env.controller.onNativeTouch(env.sel, 'move', 99, 211);
    env.setRange(n0, 0, n1, 1); env.controller.onSelectionChange(env.sel);
    assert.equal(env.getNodes()[1], n1, 'must not walk across block boundary');
  }
  // <br> inside one <p>
  {
    const pBlock = { nodeType: 1, tagName: 'P', isContentEditable: false, parentElement: null, childNodes: [], closest: () => null };
    const env = makeRectDOM({
      bubbles: [{
        id: 'b1',
        segments: [
          { text: '回程哪天？', rects: lineRects('回程哪天？', 30, 200), blockEl: pBlock },
          { br: true, blockEl: pBlock },
          { text: '晚两天走', rects: lineRects('晚两天走', 30, 223), blockEl: pBlock },
        ],
      }],
    });
    pBlock.parentElement = env.bubbles[0].el;
    pBlock.closest = env.bubbles[0].el.closest;
    const [n0, n1] = env.bubbles[0].nodes;
    env.touchStart(37, 211);
    env.setRange(n0, 0, n0, 2); env.controller.onSelectionChange(env.sel);
    env.controller.onNativeTouch(env.sel, 'start', 37, 211, 37, 211);
    env.controller.onNativeTouch(env.sel, 'move', 99, 211);
    env.setRange(n0, 0, n1, 1); env.controller.onSelectionChange(env.sel);
    assert.equal(env.getNodes()[1], n1, 'must not walk across <br>');
  }
});

test('data-own-bubble works identically to data-message-bubble', () => {
  const text = '回程哪天？晚两天走';
  const env = makeRectDOM({
    bubbles: [{ id: 'own1', attr: 'data-own-bubble', segments: [{ text, rects: lineRects(text, 30, 200) }] }],
  });
  const n = env.bubbles[0].nodes[0];
  env.touchStart(37, 211);
  env.setRange(n, 0, n, 2); env.controller.onSelectionChange(env.sel);
  assert.equal(env.followRequests, 1);
  env.controller.onNativeTouch(env.sel, 'start', 37, 211, 37, 211);
  env.controller.onNativeTouch(env.sel, 'move', 99, 211);
  env.setRange(n, 0, n, 6); env.controller.onSelectionChange(env.sel);
  assert.deepEqual(env.getOffsets(), [0, 5]);
});

test('handle drag with multiple changes across a mark is untouched and sends zero follow requests', () => {
  const text = '回程哪天？晚两天走';
  const env = makeRectDOM({ bubbles: [{ id: 'b1', segments: [{ text, rects: lineRects(text, 30, 200) }] }] });
  const n = env.bubbles[0].nodes[0];
  // Standing selection [0,2] (end handle at x=58, y=228). Grab within dx/dy box (dx=36, dy=30).
  env.setRange(n, 0, n, 2);
  env.touchStart(58 + 36, 228 + 30);
  for (const end of [3, 4, 5, 6, 7, 8]) {
    env.setRange(n, 0, n, end);
    env.controller.onSelectionChange(env.sel);
  }
  assert.equal(env.followRequests, 0, 'handle drag must never request follow');
  assert.equal(env.writes.length, 0);
  assert.deepEqual(env.getOffsets(), [0, 8]);
});

test('stop at initial anchor word, space stops walk, RTL skipped, multi-touch stands down, element edge resolved', () => {
  // Space stops walk: "回程？ 晚两天" -> space between ？ and 晚 means system at 5 ("？ 晚") is not pulled back across space.
  {
    const text = '回程？ 晚两天';
    const env = makeRectDOM({ bubbles: [{ id: 'b1', segments: [{ text, rects: lineRects(text, 30, 200) }] }] });
    const n = env.bubbles[0].nodes[0];
    env.touchStart(37, 211);
    env.setRange(n, 0, n, 2); env.controller.onSelectionChange(env.sel);
    env.controller.onNativeTouch(env.sel, 'start', 37, 211, 37, 211);
    env.controller.onNativeTouch(env.sel, 'move', 70, 211);
    env.setRange(n, 0, n, 5); env.controller.onSelectionChange(env.sel);
    assert.deepEqual(env.getOffsets(), [0, 5], 'space ends walk');
  }
  // Never cross initial word (forward & backward): long-press selects "？晚" [4,6], dragging either way cannot cut inside initial word.
  {
    const text = '回程哪天？晚两天走';
    const env = makeRectDOM({ bubbles: [{ id: 'b1', segments: [{ text, rects: lineRects(text, 30, 200) }] }] });
    const n = env.bubbles[0].nodes[0];
    env.touchStart(100, 211);
    env.setRange(n, 4, n, 6); env.controller.onSelectionChange(env.sel);
    env.controller.onNativeTouch(env.sel, 'start', 100, 211, 100, 211);
    env.controller.onNativeTouch(env.sel, 'move', 99, 211);
    env.setRange(n, 4, n, 7); env.controller.onSelectionChange(env.sel);
    assert.deepEqual(env.getOffsets(), [4, 7], 'must not step back across initial anchor end (6)');
  }
  {
    const text = '回程哪天？晚两天走';
    const env = makeRectDOM({ bubbles: [{ id: 'b1', segments: [{ text, rects: lineRects(text, 30, 200) }] }] });
    const n = env.bubbles[0].nodes[0];
    env.touchStart(90, 211);
    env.setRange(n, 3, n, 5); env.controller.onSelectionChange(env.sel);
    env.controller.onNativeTouch(env.sel, 'start', 90, 211, 90, 211);
    env.controller.onNativeTouch(env.sel, 'move', 90, 211);
    env.setRange(n, 2, n, 5); env.controller.onSelectionChange(env.sel);
    assert.deepEqual(env.getOffsets(), [2, 5], 'must not step forward across initial anchor start (3)');
  }
  // Outer-mark x bound: finger far left of mark (x=60 < 86-14) on same line with single word -> rejected.
  {
    const markRect = { left: 86, right: 100, top: 200, bottom: 222, width: 14, height: 22 };
    const wordRect = { left: 100, right: 114, top: 200, bottom: 222, width: 14, height: 22 };
    assert.equal(shouldTakeCandidateByRects({ side: 'end', markRect, wordRect, edgeRect: wordRect, isOneWord: true, fingerX: 60, fingerY: 211 }), false);
  }
  // y-on-mark-line check: multi-word ("3点半起飞", isOneWord=false) at mark x=99 but y=245 below line -> rejected.
  {
    const markRect = { left: 86, right: 101, top: 200, bottom: 222, width: 15, height: 22 };
    const wordRect = { left: 100, right: 110, top: 200, bottom: 222, width: 10, height: 22 };
    const edgeRect = { left: 150, right: 164, top: 200, bottom: 222, width: 14, height: 22 };
    assert.equal(shouldTakeCandidateByRects({ side: 'end', markRect, wordRect, edgeRect, isOneWord: false, fingerX: 99, fingerY: 245 }), false);
  }
  // RTL (mark right of word on same line, fingerX inside [markLeft-markW, wordMidX]): only RTL guard rejects.
  {
    const markRect = { left: 120, right: 134, top: 200, bottom: 222, width: 14, height: 22 };
    const wordRect = { left: 100, right: 114, top: 200, bottom: 222, width: 14, height: 22 };
    assert.equal(shouldTakeCandidateByRects({ side: 'end', markRect, wordRect, edgeRect: wordRect, isOneWord: true, fingerX: 106.5, fingerY: 211 }), false);
  }
  // Multi-touch stands down until all fingers are up.
  {
    const text = '回程哪天？晚两天走';
    const env = makeRectDOM({ bubbles: [{ id: 'b1', segments: [{ text, rects: lineRects(text, 30, 200) }] }] });
    const n = env.bubbles[0].nodes[0];
    env.touchStart(37, 211, [{ clientX: 200, clientY: 400 }]);
    env.setRange(n, 0, n, 2); env.controller.onSelectionChange(env.sel);
    assert.equal(env.followRequests, 0, 'multi-touch never follows');
    env.controller.onTouchEndOrCancel(1); // still 1 finger down
    env.touchStart(37, 211);
    env.setRange(n, 0, n, 2); env.controller.onSelectionChange(env.sel);
    assert.equal(env.followRequests, 0, 'still standing down until 0 fingers');
    env.controller.onTouchEndOrCancel(0); // all up
    env.setRange(null); // clear standing selection before fresh long-press
    env.touchStart(37, 211);
    env.setRange(n, 0, n, 2); env.controller.onSelectionChange(env.sel);
    assert.equal(env.followRequests, 1);
  }
  // Element-container edge (nodeType === 1) resolved cleanly.
  {
    const text = '回程哪天？晚';
    const env = makeRectDOM({ bubbles: [{ id: 'b1', segments: [{ text, rects: lineRects(text, 30, 200) }] }] });
    const n = env.bubbles[0].nodes[0];
    const pEl = n.parentElement;
    env.touchStart(37, 211);
    env.setRange(n, 0, n, 2); env.controller.onSelectionChange(env.sel);
    env.controller.onNativeTouch(env.sel, 'start', 37, 211, 37, 211);
    env.controller.onNativeTouch(env.sel, 'move', 99, 211);
    // System puts end on <p> element at child offset 1 (end of text node):
    env.setRange(n, 0, pEl, 1); env.controller.onSelectionChange(env.sel);
    assert.equal(env.getNodes()[1], n);
    assert.deepEqual(env.getOffsets(), [0, 5]);
  }
});

test('coordinate offset calibration from touchstart vs native down point + activeElement focus does not block', () => {
  const text = '回程哪天？晚两天走';
  const env = makeRectDOM({ bubbles: [{ id: 'b1', segments: [{ text, rects: lineRects(text, 30, 200) }] }] });
  const n = env.bubbles[0].nodes[0];
  // Composer keeps DOM focus (A P3-6): must NOT block bubble selection!
  globalThis.document.activeElement = { tagName: 'TEXTAREA', isContentEditable: false, parentElement: null };

  // Page touchstart is (37, 211), native WebView down point is shifted by (0, +50) inset -> (37, 261):
  env.touchStart(37, 211);
  env.setRange(n, 0, n, 2); env.controller.onSelectionChange(env.sel);
  env.controller.onNativeTouch(env.sel, 'start', 37, 261, 37, 261);
  // Native move at (99, 261) translates to page (99, 211)!
  env.controller.onNativeTouch(env.sel, 'move', 99, 261);
  env.setRange(n, 0, n, 6); env.controller.onSelectionChange(env.sel);
  assert.deepEqual(env.getOffsets(), [0, 5]);
});

test('autoscroll, emoji, two marks, split bold/link, end-of-message, 3点半起飞 (7 & 10), cross-bubble, editable & missing bubble', () => {
  // Autoscroll
  {
    const text = '回程哪天？晚两天走';
    const rects = [...lineRects('回程哪天？', 30, 300), ...lineRects('晚两天走', 30, 323)];
    const env = makeRectDOM({ bubbles: [{ id: 'b1', segments: [{ text, rects }] }] });
    const n = env.bubbles[0].nodes[0];
    env.touchStart(37, 311);
    env.setRange(n, 0, n, 2); env.controller.onSelectionChange(env.sel);
    env.controller.onNativeTouch(env.sel, 'start', 37, 311, 37, 311);
    env.setScrollY(80);
    env.controller.onNativeTouch(env.sel, 'move', 100, 231);
    env.setRange(n, 0, n, 6); env.controller.onSelectionChange(env.sel);
    assert.deepEqual(env.getOffsets(), [0, 5]);
  }
  // Emoji after mark
  for (const [text, markEnd, emojiEnd] of [['回程哪天？😀晚', 5, 7], ['回程哪天？👍🏽晚', 5, 9]]) {
    const env = makeRectDOM({ bubbles: [{ id: 'b1', segments: [{ text, rects: lineRects(text, 30, 200) }] }] });
    const n = env.bubbles[0].nodes[0];
    env.touchStart(37, 211);
    env.setRange(n, 0, n, 2); env.controller.onSelectionChange(env.sel);
    env.controller.onNativeTouch(env.sel, 'start', 37, 211, 37, 211);
    env.controller.onNativeTouch(env.sel, 'move', 99, 211);
    env.setRange(n, 0, n, emojiEnd); env.controller.onSelectionChange(env.sel);
    assert.deepEqual(env.getOffsets(), [0, markEnd]);
  }
  // Two marks in a row
  for (const [text, sysEnd, expEnd, x] of [['回程哪天？！晚两天走', 7, 6, 112], ['好的……明天见', 6, 4, 84]]) {
    const env = makeRectDOM({ bubbles: [{ id: 'b1', segments: [{ text, rects: lineRects(text, 30, 200) }] }] });
    const n = env.bubbles[0].nodes[0];
    env.touchStart(37, 211);
    env.setRange(n, 0, n, 2); env.controller.onSelectionChange(env.sel);
    env.controller.onNativeTouch(env.sel, 'start', 37, 211, 37, 211);
    env.controller.onNativeTouch(env.sel, 'move', x, 211);
    env.setRange(n, 0, n, sysEnd); env.controller.onSelectionChange(env.sel);
    assert.deepEqual(env.getOffsets(), [0, expEnd]);
  }
  // Bold & link split text nodes
  for (const inlineTag of ['STRONG', 'A']) {
    const blockEl = { nodeType: 1, tagName: 'P', isContentEditable: false, parentElement: null, childNodes: [], closest: () => null };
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
    blockEl.closest = env.bubbles[0].el.closest;
    const [n0, n1, n2] = env.bubbles[0].nodes;
    env.touchStart(37, 211);
    env.setRange(n0, 0, n0, 2); env.controller.onSelectionChange(env.sel);
    env.controller.onNativeTouch(env.sel, 'start', 37, 211, 37, 211);
    env.controller.onNativeTouch(env.sel, 'move', 99, 211);
    env.setRange(n0, 0, n2, 1); env.controller.onSelectionChange(env.sel);
    assert.equal(env.getNodes()[1], n1);
    assert.deepEqual(env.getOffsets(), [0, 3]);
  }
  // Mark at end of message
  {
    const text = '回程哪天？';
    const env = makeRectDOM({ bubbles: [{ id: 'b1', segments: [{ text, rects: lineRects(text, 30, 200) }] }] });
    const n = env.bubbles[0].nodes[0];
    env.touchStart(37, 211);
    env.setRange(n, 0, n, 2); env.controller.onSelectionChange(env.sel);
    env.controller.onNativeTouch(env.sel, 'start', 37, 211, 37, 211);
    env.controller.onNativeTouch(env.sel, 'move', 98, 211);
    env.setRange(n, 0, n, 5); env.controller.onSelectionChange(env.sel);
    assert.deepEqual(env.getOffsets(), [0, 5]);
    assert.equal(env.writes.length, 0);
  }
  // 航班改签！3点半起飞 (7 and 10)
  for (const sysEnd of [7, 10]) {
    const text = '航班改签！3点半起飞';
    const env = makeRectDOM({ bubbles: [{ id: 'b1', segments: [{ text, rects: lineRects(text, 30, 200) }] }] });
    const n = env.bubbles[0].nodes[0];
    env.touchStart(37, 211);
    env.setRange(n, 0, n, 2); env.controller.onSelectionChange(env.sel);
    env.controller.onNativeTouch(env.sel, 'start', 37, 211, 37, 211);
    env.controller.onNativeTouch(env.sel, 'move', 99, 211);
    env.setRange(n, 0, n, sysEnd); env.controller.onSelectionChange(env.sel);
    assert.deepEqual(env.getOffsets(), [0, 5]);
  }
  // Cross-bubble and back
  {
    const t1 = '回程哪天？晚两天走', t2 = '好的收到';
    const env = makeRectDOM({
      bubbles: [
        { id: 'b1', segments: [{ text: t1, rects: lineRects(t1, 30, 200) }] },
        { id: 'b2', segments: [{ text: t2, rects: lineRects(t2, 30, 260) }] },
      ],
    });
    const n1 = env.bubbles[0].nodes[0], n2 = env.bubbles[1].nodes[0];
    env.touchStart(37, 211);
    env.setRange(n1, 0, n1, 2); env.controller.onSelectionChange(env.sel);
    env.controller.onNativeTouch(env.sel, 'start', 37, 211, 37, 211);
    env.setRange(n1, 0, n2, 2); env.controller.onSelectionChange(env.sel);
    env.controller.onNativeTouch(env.sel, 'move', 99, 271);
    assert.equal(env.getNodes()[1], n2);
    env.controller.onNativeTouch(env.sel, 'move', 99, 211);
    env.setRange(n1, 0, n1, 6); env.controller.onSelectionChange(env.sel);
    assert.equal(env.getNodes()[1], n1);
    assert.deepEqual(env.getOffsets(), [0, 5]);
  }
  // Editable & missing bubble -> zero follow requests, zero writes
  for (const cfg of [{ inBubble: false, editable: false }, { inBubble: true, editable: true }]) {
    const text = '回程哪天？晚两天走';
    const env = makeRectDOM({
      bubbles: [{ id: 'b1', inBubble: cfg.inBubble, segments: [{ text, rects: lineRects(text, 30, 200), editable: cfg.editable }] }],
    });
    const n = env.bubbles[0].nodes[0];
    env.touchStart(37, 211);
    env.setRange(n, 0, n, 2); env.controller.onSelectionChange(env.sel);
    assert.equal(env.followRequests, 0);
    assert.equal(env.writes.length, 0);
  }
});
