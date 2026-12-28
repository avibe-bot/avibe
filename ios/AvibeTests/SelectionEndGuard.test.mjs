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
      if (seg.br || seg.replacedTag) {
        const el = { nodeType: 1, tagName: seg.br ? 'BR' : seg.replacedTag, parentElement: seg.blockEl || bubbleEl, _bubble: bubbleEl };
        if (seg.blockEl && seg.blockEl.childNodes) seg.blockEl.childNodes.push(el);
        allWalkerNodes.push(el);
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
  const followSeqs = [];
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
    setTimer: (fn, ms) => { timers.push({ fn, ms }); return timers.length - 1; },
    clearTimer: (id) => { timers[id] = null; },
    onRequestFollow: (seq) => { followRequests += 1; followSeqs.push(seq); },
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
    get followSeqs() { return followSeqs; },
    get lastFollowSeq() { return followSeqs.length > 0 ? followSeqs[followSeqs.length - 1] : 0; },
    get lastWriteDir() { return lastWriteDir; },
    setRange(sn, so, en, eo) { curRange = sn ? makeRange(sn, so, en, eo) : null; },
    getOffsets() { return curRange ? [curRange.startOffset, curRange.endOffset] : null; },
    getNodes() { return curRange ? [curRange.startContainer, curRange.endContainer] : null; },
    setScrollY(y) { currentScrollY = y; },
    advance(ms) { now += ms; },
    runTimers() {
      for (let i = 0; i < timers.length; i++) {
        const entry = timers[i];
        timers[i] = null;
        if (entry && entry.fn) entry.fn();
      }
    },
    pendingTimerDelays() {
      return timers.filter(Boolean).map((t) => t.ms);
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
  env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'start', 37, 211, 37, 211);
  env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'move', 215, 234);
  env.setRange(n, 0, n, text.length); env.controller.onSelectionChange(env.sel);
  assert.deepEqual(env.getOffsets(), [0, text.length]);

  // Also lower at x=250, y=262 and after lift:
  env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'move', 250, 262);
  env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'ended', 250, 262);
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
  env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'start', 37, 211, 37, 211);
  env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'move', 60, 245);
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
  env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'start', 65, 234, 65, 234);
  env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'move', 22, 211);
  env.setRange(n, 0, n, l1.length + 3); env.controller.onSelectionChange(env.sel);
  assert.deepEqual(env.getOffsets(), [0, l1.length + 3]);
});

test('Reader A case C2: finger above first line keeps prefix before opening quote', () => {
  const text = '他说「回程哪天」';
  const env = makeRectDOM({ bubbles: [{ id: 'b1', segments: [{ text, rects: lineRects(text, 30, 200) }] }] });
  const n = env.bubbles[0].nodes[0];

  env.touchStart(80, 211);
  env.setRange(n, 3, n, 5); env.controller.onSelectionChange(env.sel);
  env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'start', 80, 211, 80, 211);
  env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'move', 100, 180);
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
  env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'start', 37, 211, 37, 211);
  env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'move', 185, 234);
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
  env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'ended', 99, 211, 65, 211);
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
  env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'start', 37, 211, 37, 211);
  env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'move', 99, 211);
  env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'ended', 99, 211);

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
  env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'start', 37, 211, 37, 211);
  env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'move', 99, 211);
  env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'ended', 99, 211);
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
    env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'start', 37, 211, 37, 211);
    env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'move', 105, 211);
    env.setRange(n, 0, n, 6); env.controller.onSelectionChange(env.sel);
    assert.deepEqual(env.getOffsets(), [0, 5]);

    env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'ended', 108, 211);
    env.setRange(n, 0, n, 6); env.controller.onSelectionChange(env.sel);
    assert.deepEqual(env.getOffsets(), [0, 5]);
  }
  // Lifted 50 pt further right (400 pt/s fast move) -> honors lift [0,9].
  {
    const env = makeRectDOM({ bubbles: [{ id: 'b1', segments: [{ text, rects: lineRects(text, 30, 200) }] }] });
    const n = env.bubbles[0].nodes[0];
    env.touchStart(37, 211);
    env.setRange(n, 0, n, 2); env.controller.onSelectionChange(env.sel);
    env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'start', 37, 211, 37, 211);
    env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'move', 100, 211);
    env.setRange(n, 0, n, 6); env.controller.onSelectionChange(env.sel);
    assert.deepEqual(env.getOffsets(), [0, 5]);

    env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'ended', 152, 211);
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
  env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'start', 120, 211, 120, 211);

  // Drag left to "？" (x=90 >= 79): system jumps to [3,7] ("天？晚两") -> corrected to [4,7] ("？晚两")!
  env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'move', 90, 211);
  env.setRange(n, 3, n, 7); env.controller.onSelectionChange(env.sel);
  assert.deepEqual(env.getOffsets(), [4, 7]);
  assert.equal(env.lastWriteDir, 'backward', 'backward drag keeps base at end, extent at start');

  // Drag further left past "天" midpoint (x=75 < 79): leaves system's [3,7]!
  env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'move', 75, 211);
  env.setRange(n, 3, n, 7); env.controller.onSelectionChange(env.sel);
  assert.deepEqual(env.getOffsets(), [3, 7]);
});

test('move-only live evaluation adjusts without needing a second selectionchange', () => {
  const text = '回程哪天？晚两天走';
  const env = makeRectDOM({ bubbles: [{ id: 'b1', segments: [{ text, rects: lineRects(text, 30, 200) }] }] });
  const n = env.bubbles[0].nodes[0];

  env.touchStart(37, 211);
  env.setRange(n, 0, n, 2); env.controller.onSelectionChange(env.sel);
  env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'start', 37, 211, 37, 211);
  // System sets [0,6] while finger is past midpoint (x=112) -> left at [0,6].
  env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'move', 112, 211);
  env.setRange(n, 0, n, 6); env.controller.onSelectionChange(env.sel);
  assert.deepEqual(env.getOffsets(), [0, 6]);
  // Finger slides back onto "？" (x=98) with NO new selectionchange -> move-only adjusts to [0,5]!
  env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'move', 98, 211);
  assert.deepEqual(env.getOffsets(), [0, 5]);
});

test('touchesCancelled clears drag & post-lift state so later system changes are untouched', () => {
  const text = '回程哪天？晚两天走';
  const env = makeRectDOM({ bubbles: [{ id: 'b1', segments: [{ text, rects: lineRects(text, 30, 200) }] }] });
  const n = env.bubbles[0].nodes[0];

  env.touchStart(37, 211);
  env.setRange(n, 0, n, 2); env.controller.onSelectionChange(env.sel);
  env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'start', 37, 211, 37, 211);
  env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'move', 99, 211);
  env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'cancelled', 0, 0);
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
    env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'start', 37, 211, 37, 211);
    env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'move', 99, 211);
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
    env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'start', 37, 211, 37, 211);
    env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'move', 99, 211);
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
  env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'start', 37, 211, 37, 211);
  env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'move', 99, 211);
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
    env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'start', 37, 211, 37, 211);
    env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'move', 70, 211);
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
    env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'start', 100, 211, 100, 211);
    env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'move', 99, 211);
    env.setRange(n, 4, n, 7); env.controller.onSelectionChange(env.sel);
    assert.deepEqual(env.getOffsets(), [4, 7], 'must not step back across initial anchor end (6)');
  }
  {
    const text = '回程哪天？晚两天走';
    const env = makeRectDOM({ bubbles: [{ id: 'b1', segments: [{ text, rects: lineRects(text, 30, 200) }] }] });
    const n = env.bubbles[0].nodes[0];
    env.touchStart(90, 211);
    env.setRange(n, 3, n, 5); env.controller.onSelectionChange(env.sel);
    env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'start', 90, 211, 90, 211);
    env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'move', 90, 211);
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
    env.controller.onTouchEnd(1); // still 1 finger down
    env.touchStart(37, 211);
    env.setRange(n, 0, n, 2); env.controller.onSelectionChange(env.sel);
    assert.equal(env.followRequests, 0, 'still standing down until 0 fingers');
    env.controller.onTouchEnd(0); // all up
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
    env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'start', 37, 211, 37, 211);
    env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'move', 99, 211);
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
  env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'start', 37, 261, 37, 261);
  // Native move at (99, 261) translates to page (99, 211)!
  env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'move', 99, 261);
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
    env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'start', 37, 311, 37, 311);
    env.setScrollY(80);
    env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'move', 100, 231);
    env.setRange(n, 0, n, 6); env.controller.onSelectionChange(env.sel);
    assert.deepEqual(env.getOffsets(), [0, 5]);
  }
  // Emoji after mark
  for (const [text, markEnd, emojiEnd] of [['回程哪天？😀晚', 5, 7], ['回程哪天？👍🏽晚', 5, 9]]) {
    const env = makeRectDOM({ bubbles: [{ id: 'b1', segments: [{ text, rects: lineRects(text, 30, 200) }] }] });
    const n = env.bubbles[0].nodes[0];
    env.touchStart(37, 211);
    env.setRange(n, 0, n, 2); env.controller.onSelectionChange(env.sel);
    env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'start', 37, 211, 37, 211);
    env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'move', 99, 211);
    env.setRange(n, 0, n, emojiEnd); env.controller.onSelectionChange(env.sel);
    assert.deepEqual(env.getOffsets(), [0, markEnd]);
  }
  // Two marks in a row
  for (const [text, sysEnd, expEnd, x] of [['回程哪天？！晚两天走', 7, 6, 112], ['好的……明天见', 6, 4, 84]]) {
    const env = makeRectDOM({ bubbles: [{ id: 'b1', segments: [{ text, rects: lineRects(text, 30, 200) }] }] });
    const n = env.bubbles[0].nodes[0];
    env.touchStart(37, 211);
    env.setRange(n, 0, n, 2); env.controller.onSelectionChange(env.sel);
    env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'start', 37, 211, 37, 211);
    env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'move', x, 211);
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
    env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'start', 37, 211, 37, 211);
    env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'move', 99, 211);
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
    env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'start', 37, 211, 37, 211);
    env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'move', 98, 211);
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
    env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'start', 37, 211, 37, 211);
    env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'move', 99, 211);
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
    env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'start', 37, 211, 37, 211);
    env.setRange(n1, 0, n2, 2); env.controller.onSelectionChange(env.sel);
    env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'move', 99, 271);
    assert.equal(env.getNodes()[1], n2);
    env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'move', 99, 211);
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

// ============================================================
// Round 3: P1/P2 repairs + 5 uncovered mutation guards
// ============================================================

test('Round 3 P1: rule (b) one-word requires sameLine and y in [top-tol, bottom+20]', () => {
  // 1) 「好的，谢谢」 dragged below message: y=211, 231, 242 -> mark; y=262, 300 -> keeps 「好的，谢谢」!
  for (const [y, expected] of [[211, [0, 3]], [231, [0, 3]], [242, [0, 3]], [262, [0, 5]], [300, [0, 5]]]) {
    const text = '好的，谢谢';
    const env = makeRectDOM({ bubbles: [{ id: 'b1', segments: [{ text, rects: lineRects(text, 30, 200) }] }] });
    const n = env.bubbles[0].nodes[0];
    env.touchStart(37, 211);
    env.setRange(n, 0, n, 2); env.controller.onSelectionChange(env.sel);
    env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'start', 37, 211, 37, 211);
    env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'move', 65, y);
    env.setRange(n, 0, n, 5); env.controller.onSelectionChange(env.sel);
    env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'ended', 65, y);
    env.advance(4); env.setRange(n, 0, n, 5); env.controller.onSelectionChange(env.sel);
    env.runTimers();
    assert.deepEqual(env.getOffsets(), expected, `好的，谢谢 y=${y}`);
  }

  // 2) Full line 1 ending in 「，」, last line 「谢谢」: overshoot far right on line 2 (y=236, y=262) keeps 「谢谢」!
  //    While thumb 20 pt under line 1 middle (y=231) still reaches the mark via rule (a)!
  const l1 = '我们明天上午出发去上海开会讨论新的产品计划，';
  const l2 = '谢谢';
  for (const [x, y, expected] of [[330, 236, [0, l1.length + l2.length]], [330, 262, [0, l1.length + l2.length]], [331, 231, [0, l1.length]]]) {
    const text = l1 + l2;
    const rects = [...lineRects(l1, 30, 200), ...lineRects(l2, 30, 223)];
    const env = makeRectDOM({ bubbles: [{ id: 'b1', segments: [{ text, rects }] }] });
    const n = env.bubbles[0].nodes[0];
    env.touchStart(37, 211);
    env.setRange(n, 0, n, 2); env.controller.onSelectionChange(env.sel);
    env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'start', 37, 211, 37, 211);
    env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'move', x, y);
    env.setRange(n, 0, n, text.length); env.controller.onSelectionChange(env.sel);
    env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'ended', x, y);
    env.advance(4); env.setRange(n, 0, n, text.length); env.controller.onSelectionChange(env.sel);
    env.runTimers();
    assert.deepEqual(env.getOffsets(), expected, `wrapped 谢谢 (${x},${y})`);
  }

  // 3) Mirrored 「明天「回程」」: finger above line (y=180, y=120) keeps 「明天」; on-line (y=211, 195) takes 「!
  for (const [y, expected] of [[211, [2, 5]], [195, [2, 5]], [180, [0, 5]], [120, [0, 5]]]) {
    const text = '明天「回程」';
    const env = makeRectDOM({ bubbles: [{ id: 'b1', segments: [{ text, rects: lineRects(text, 30, 200) }] }] });
    const n = env.bubbles[0].nodes[0];
    env.touchStart(80, 211);
    env.setRange(n, 3, n, 5); env.controller.onSelectionChange(env.sel);
    env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'start', 80, 211, 80, 211);
    env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'move', 60, y);
    env.setRange(n, 0, n, 5); env.controller.onSelectionChange(env.sel);
    env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'ended', 60, y);
    env.advance(4); env.setRange(n, 0, n, 5); env.controller.onSelectionChange(env.sel);
    env.runTimers();
    assert.deepEqual(env.getOffsets(), expected, `mirrored 明天「回程」 y=${y}`);
  }
});

test('Round 3 P2-2: remembers last system range and restores it when finger moves/lifts past mark', () => {
  // S: commit 0..9 arrives while stale point 103 is held (cut to 0..5), then lift arrives at 152 -> restores 0..9!
  {
    const text = '回程哪天？晚两天走';
    const env = makeRectDOM({ bubbles: [{ id: 'b1', segments: [{ text, rects: lineRects(text, 30, 200) }] }] });
    const n = env.bubbles[0].nodes[0];
    env.touchStart(37, 211);
    env.setRange(n, 0, n, 2); env.controller.onSelectionChange(env.sel);
    env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'start', 37, 211, 37, 211);
    env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'move', 103, 211);
    env.setRange(n, 0, n, 6); env.controller.onSelectionChange(env.sel);
    assert.deepEqual(env.getOffsets(), [0, 5]);
    env.setRange(n, 0, n, 9); env.controller.onSelectionChange(env.sel);
    assert.deepEqual(env.getOffsets(), [0, 5]); // cut using stale 103, while systemRange remembers 0..9
    env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'ended', 152, 211);
    env.runTimers();
    assert.deepEqual(env.getOffsets(), [0, 9], 'lift at 152 restores remembered system range 0..9');
  }

  // S2: finger rests on 「走」, newest move (152) arrives after range 0..9 -> restores 0..9 live!
  {
    const text = '回程哪天？晚两天走';
    const env = makeRectDOM({ bubbles: [{ id: 'b1', segments: [{ text, rects: lineRects(text, 30, 200) }] }] });
    const n = env.bubbles[0].nodes[0];
    env.touchStart(37, 211);
    env.setRange(n, 0, n, 2); env.controller.onSelectionChange(env.sel);
    env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'start', 37, 211, 37, 211);
    env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'move', 103, 211);
    env.setRange(n, 0, n, 9); env.controller.onSelectionChange(env.sel);
    assert.deepEqual(env.getOffsets(), [0, 5]);
    env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'move', 152, 211);
    assert.deepEqual(env.getOffsets(), [0, 9], 'live move to 152 restores system range 0..9');
  }
});

test('Round 3 P2-3: 6 pt lift roll compares against lastFinger regardless of what was shown', () => {
  // R1: shown 「…？」 at 105, extra move to 106, lift at 108 (<= 6 pt from 106) -> keeps 0..5!
  {
    const text = '回程哪天？晚两天走';
    const env = makeRectDOM({ bubbles: [{ id: 'b1', segments: [{ text, rects: lineRects(text, 30, 200) }] }] });
    const n = env.bubbles[0].nodes[0];
    env.touchStart(37, 211);
    env.setRange(n, 0, n, 2); env.controller.onSelectionChange(env.sel);
    env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'start', 37, 211, 37, 211);
    env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'move', 105, 211);
    env.setRange(n, 0, n, 6); env.controller.onSelectionChange(env.sel);
    assert.deepEqual(env.getOffsets(), [0, 5]);
    env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'move', 106, 211);
    env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'ended', 108, 211);
    env.advance(4); env.setRange(n, 0, n, 6); env.controller.onSelectionChange(env.sel);
    env.runTimers();
    assert.deepEqual(env.getOffsets(), [0, 5]);
  }
  // R2: shown 「…？晚」 at 109, lift rolls back to 106 (<= 6 pt from 109) -> keeps 0..6!
  {
    const text = '回程哪天？晚两天走';
    const env = makeRectDOM({ bubbles: [{ id: 'b1', segments: [{ text, rects: lineRects(text, 30, 200) }] }] });
    const n = env.bubbles[0].nodes[0];
    env.touchStart(37, 211);
    env.setRange(n, 0, n, 2); env.controller.onSelectionChange(env.sel);
    env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'start', 37, 211, 37, 211);
    env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'move', 109, 211);
    env.setRange(n, 0, n, 6); env.controller.onSelectionChange(env.sel);
    assert.deepEqual(env.getOffsets(), [0, 6]);
    env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'ended', 106, 211);
    env.advance(4); env.setRange(n, 0, n, 6); env.controller.onSelectionChange(env.sel);
    env.runTimers();
    assert.deepEqual(env.getOffsets(), [0, 6]);
  }
});

test('Round 3 P2-4: second long press on new word beside standing selection starts new gesture', () => {
  const text = '回程哪天？晚两天走';
  const env = makeRectDOM({ bubbles: [{ id: 'b1', segments: [{ text, rects: lineRects(text, 30, 200) }] }] });
  const n = env.bubbles[0].nodes[0];
  // Standing selection [0, 2] ("回程"), user long-presses "哪天" at x=80 (within 44 pt of old handle):
  env.setRange(n, 0, n, 2);
  env.touchStart(80, 211);
  // First change moves BOTH ends -> [2, 4] ("哪天") -> new gesture!
  env.setRange(n, 2, n, 4); env.controller.onSelectionChange(env.sel);
  assert.equal(env.followRequests, 1);
  env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'start', 80, 211, 80, 211);
  env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'move', 95, 211);
  env.setRange(n, 2, n, 6); env.controller.onSelectionChange(env.sel);
  assert.deepEqual(env.getOffsets(), [2, 5]);
});

test('Round 3 B2/B4/seq: touchend clears idle touch, touchcancel waits 150ms, multiTouch page-only, stale seq ignored', () => {
  // B2a: touchend(0) with no selection clears touchDown immediately (no follow on later range).
  {
    const text = '回程哪天？晚两天走';
    const env = makeRectDOM({ bubbles: [{ id: 'b1', segments: [{ text, rects: lineRects(text, 30, 200) }] }] });
    const n = env.bubbles[0].nodes[0];
    env.touchStart(200, 400);
    env.controller.onTouchEnd(0);
    env.setRange(n, 0, n, 2); env.controller.onSelectionChange(env.sel);
    assert.equal(env.followRequests, 0, 'finished tap/scroll must not trigger follow on later selectionchange');
  }

  // B2b: touchcancel(0) waits 150ms: if selectionchange arrives before timer, coarse selection proceeds!
  {
    const text = '回程哪天？晚两天走';
    const env = makeRectDOM({ bubbles: [{ id: 'b1', segments: [{ text, rects: lineRects(text, 30, 200) }] }] });
    const n = env.bubbles[0].nodes[0];
    env.touchStart(37, 211);
    env.controller.onTouchCancel(0);
    assert.deepEqual(env.pendingTimerDelays(), [150]);
    env.setRange(n, 0, n, 2); env.controller.onSelectionChange(env.sel);
    assert.equal(env.followRequests, 1, 'selectionchange right after touchcancel still promotes to coarse');
    env.runTimers(); // cancelled timer must NOT clear active coarse selection
    env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'start', 37, 211, 37, 211);
    env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'move', 99, 211);
    env.setRange(n, 0, n, 6); env.controller.onSelectionChange(env.sel);
    assert.deepEqual(env.getOffsets(), [0, 5]);
  }

  // B2c: touchcancel(0) with NO selection clears after 150ms timer fires.
  {
    const text = '回程哪天？晚两天走';
    const env = makeRectDOM({ bubbles: [{ id: 'b1', segments: [{ text, rects: lineRects(text, 30, 200) }] }] });
    const n = env.bubbles[0].nodes[0];
    env.touchStart(200, 400);
    env.controller.onTouchCancel(0);
    env.runTimers();
    env.setRange(n, 0, n, 2); env.controller.onSelectionChange(env.sel);
    assert.equal(env.followRequests, 0, 'expired touchcancel clears touchDown');
  }

  // B4: native "cancelled" must NOT clear multiTouch while 2 fingers remain down.
  {
    const text = '回程哪天？晚两天走';
    const env = makeRectDOM({ bubbles: [{ id: 'b1', segments: [{ text, rects: lineRects(text, 30, 200) }] }] });
    const n = env.bubbles[0].nodes[0];
    env.touchStart(37, 211);
    env.setRange(n, 0, n, 2); env.controller.onSelectionChange(env.sel);
    const seq1 = env.lastFollowSeq;
    // Finger 2 lands -> multiTouch = true:
    env.touchStart(37, 211, [{ clientX: 200, clientY: 400 }]);
    // Native "cancelled" for touch 1 arrives while both fingers are still down:
    env.controller.onNativeTouch(env.sel, seq1, 'cancelled', 0, 0);
    // Finger 1 lifts (1 finger still down -> multiTouch MUST stay true):
    env.controller.onTouchEnd(1);
    env.touchStart(37, 211);
    env.setRange(n, 0, n, 2); env.controller.onSelectionChange(env.sel);
    assert.equal(env.followRequests, 1, 'still standing down until page sees 0 fingers');
  }

  // Touch seq: stale ended/cancelled from Touch 1 does nothing to Touch 2!
  {
    const text = '回程哪天？晚两天走';
    const env = makeRectDOM({ bubbles: [{ id: 'b1', segments: [{ text, rects: lineRects(text, 30, 200) }] }] });
    const n = env.bubbles[0].nodes[0];
    env.touchStart(37, 211);
    env.setRange(n, 0, n, 2); env.controller.onSelectionChange(env.sel);
    const seq1 = env.lastFollowSeq;
    assert.equal(seq1, 1);

    // Touch 2 starts before Touch 1's native ended/cancelled arrives:
    env.setRange(null);
    env.touchStart(37, 211);
    env.setRange(n, 0, n, 2); env.controller.onSelectionChange(env.sel);
    const seq2 = env.lastFollowSeq;
    assert.equal(seq2, 2);

    // Stale Touch 1 cancelled & ended arrive -> MUST do nothing to Touch 2!
    env.controller.onNativeTouch(env.sel, seq1, 'cancelled', 0, 0);
    env.controller.onNativeTouch(env.sel, seq1, 'ended', 152, 211);
    env.controller.onNativeTouch(env.sel, seq2, 'start', 37, 211, 37, 211);
    env.controller.onNativeTouch(env.sel, seq2, 'move', 99, 211);
    env.setRange(n, 0, n, 6); env.controller.onSelectionChange(env.sel);
    assert.deepEqual(env.getOffsets(), [0, 5], 'Touch 2 stays intact after stale Touch 1 calls');
  }
});

test('Round 3 uncovered mutation guards (rule b, wrapped y end & start, start outer x, word/edge same line)', () => {
  // 1) Rule (b) itself: y=238 is past markRect.bottom+tol (233) but <= markRect.bottom+20 (242) on same line!
  {
    const markRect = { left: 86, right: 100, top: 200, bottom: 222, width: 14, height: 22 };
    const wordRect = { left: 100, right: 114, top: 200, bottom: 222, width: 14, height: 22 };
    assert.equal(shouldTakeCandidateByRects({ side: 'end', markRect, wordRect, edgeRect: wordRect, isOneWord: true, fingerX: 99, fingerY: 238 }), true, 'rule (b) accepts y=238 within bottom+20');
    assert.equal(shouldTakeCandidateByRects({ side: 'end', markRect, wordRect, edgeRect: wordRect, isOneWord: false, fingerX: 99, fingerY: 238 }), false, 'multi-word rejects y=238 past bottom+tol');
    assert.equal(shouldTakeCandidateByRects({ side: 'end', markRect, wordRect, edgeRect: wordRect, isOneWord: true, fingerX: 99, fingerY: 243 }), false, 'rule (b) rejects y=243 past bottom+20');
  }
  // 2) Wrapped y limit at end side: y=229 <= bottom+tol (230) but >= wordMidY (228) -> rejected!
  {
    const markRect = { left: 316, right: 330, top: 200, bottom: 220, width: 14, height: 20 };
    const wordRect = { left: 30, right: 44, top: 221, bottom: 235, width: 14, height: 14 };
    assert.equal(shouldTakeCandidateByRects({ side: 'end', markRect, wordRect, edgeRect: wordRect, isOneWord: false, fingerX: 330, fingerY: 229 }), false, 'wrapped end rejects y >= wordMidY');
    assert.equal(shouldTakeCandidateByRects({ side: 'end', markRect, wordRect, edgeRect: wordRect, isOneWord: false, fingerX: 330, fingerY: 227 }), true, 'wrapped end accepts y < wordMidY');
  }
  // 3) Wrapped y limit at start side: y=191 >= top-tol (190) but <= wordMidY (192) -> rejected!
  {
    const wordRect = { left: 316, right: 330, top: 185, bottom: 199, width: 14, height: 14 };
    const markRect = { left: 30, right: 44, top: 200, bottom: 220, width: 14, height: 20 };
    assert.equal(shouldTakeCandidateByRects({ side: 'start', markRect, wordRect, edgeRect: wordRect, isOneWord: false, fingerX: 35, fingerY: 191 }), false, 'wrapped start rejects y <= wordMidY');
    assert.equal(shouldTakeCandidateByRects({ side: 'start', markRect, wordRect, edgeRect: wordRect, isOneWord: false, fingerX: 35, fingerY: 193 }), true, 'wrapped start accepts y > wordMidY');
  }
  // 4) Outer x limit at start side: fingerX > markRect.right + markW -> rejected!
  {
    const wordRect = { left: 86, right: 100, top: 200, bottom: 222, width: 14, height: 22 };
    const markRect = { left: 100, right: 114, top: 200, bottom: 222, width: 14, height: 22 };
    assert.equal(shouldTakeCandidateByRects({ side: 'start', markRect, wordRect, edgeRect: wordRect, isOneWord: true, fingerX: 130, fingerY: 211 }), false, 'start outer x rejects x > markRight+markW');
    assert.equal(shouldTakeCandidateByRects({ side: 'start', markRect, wordRect, edgeRect: wordRect, isOneWord: true, fingerX: 125, fingerY: 211 }), true, 'start outer x accepts x <= markRight+markW');
  }
  // 5) Word and edge on different visual lines -> rejected!
  {
    const markRect = { left: 86, right: 100, top: 200, bottom: 222, width: 14, height: 22 };
    const wordRect = { left: 100, right: 114, top: 200, bottom: 222, width: 14, height: 22 };
    const edgeRect = { left: 30, right: 44, top: 223, bottom: 245, width: 14, height: 22 };
    assert.equal(shouldTakeCandidateByRects({ side: 'end', markRect, wordRect, edgeRect, isOneWord: false, fingerX: 99, fingerY: 211 }), false, 'word and edge on different lines rejected');
  }
  // 6) RTL on start side (mark left of word on same line, fingerX inside [wordMidX, markRight+markW]): only RTL guard rejects.
  {
    const markRect = { left: 80, right: 94, top: 200, bottom: 222, width: 14, height: 22 };
    const wordRect = { left: 100, right: 114, top: 200, bottom: 222, width: 14, height: 22 };
    assert.equal(shouldTakeCandidateByRects({ side: 'start', markRect, wordRect, edgeRect: wordRect, isOneWord: true, fingerX: 107.5, fingerY: 211 }), false, 'RTL start side rejected');
  }
});

test('inline replaced elements (<img>, <svg>) between mark and word stop the candidate walk', () => {
  for (const tag of ['IMG', 'svg']) {
    const blockEl = { nodeType: 1, tagName: 'P', isContentEditable: false, parentElement: null, childNodes: [], closest: () => null };
    const env = makeRectDOM({
      bubbles: [{
        id: 'b1',
        segments: [
          { text: '回程哪天？', rects: lineRects('回程哪天？', 30, 200), blockEl },
          { br: false, replacedTag: tag, blockEl },
          { text: '晚', rects: lineRects('晚', 112, 200), blockEl },
        ],
      }],
    });
    blockEl.parentElement = env.bubbles[0].el;
    blockEl.closest = env.bubbles[0].el.closest;
    const [n0, n1] = env.bubbles[0].nodes;
    env.touchStart(37, 211);
    env.setRange(n0, 0, n0, 2); env.controller.onSelectionChange(env.sel);
    env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'start', 37, 211, 37, 211);
    env.controller.onNativeTouch(env.sel, env.lastFollowSeq, 'move', 106, 211);
    // System selects across the inline image through 「晚」: must NOT truncate before the image!
    env.setRange(n0, 0, n1, 1); env.controller.onSelectionChange(env.sel);
    assert.equal(env.getNodes()[1], n1, `${tag} must stop walk and keep selection across image`);
    assert.deepEqual(env.getOffsets(), [0, 1], `${tag} keeps end at n1[1]`);
  }
});
