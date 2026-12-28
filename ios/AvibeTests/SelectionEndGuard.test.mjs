import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import test from 'node:test';

const require = createRequire(import.meta.url);
const guard = require('../Avibe/Resources/SelectionEndGuard.js');

const {
  isProtectedPunctuationBoundary,
  isSafeGraphemeBoundary,
  readBoundaryGraphemesInString,
  classifyTouchGesture,
  mergeLineRects,
  candidateLineYsForSide,
  isWithinLastWordBound,
  createCoarseSelectionGuard,
} = guard;

test('isProtectedPunctuationBoundary table', () => {
  const cases = [
    // [name, left, right, side, expected]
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
    // Must NOT protect:
    ['ZH middle of word without punctuation', '明', '天', 'end', false],
    ['ZH middle of word start without punctuation', '明', '天', 'start', false],
    ['EN middle of word', 'a', 't', 'end', false],
    ['EN half-width comma + space', ',', ' ', 'end', false],
    ['EN apostrophe inside Latin word', "'", 't', 'end', false],
    ['EN period + space', '.', ' ', 'end', false],
    ['Space on inside edge (end)', ' ', '晚', 'end', false],
    ['Space on inside edge (start)', '？', ' ', 'start', false],
    ['Space after full-width mark (end includes mark, space outside)', '？', ' ', 'end', true],
    ['Empty both sides', '', '', 'end', false],
  ];
  for (const [name, left, right, side, expected] of cases) {
    assert.equal(isProtectedPunctuationBoundary(left, right, side), expected, name);
  }
});

test('isSafeGraphemeBoundary never cuts surrogate pairs or multi-unit emoji', () => {
  const simpleEmoji = '回😀晚'; // '回'(0), '😀'(1..3), '晚'(3)
  assert.equal(isSafeGraphemeBoundary(simpleEmoji, 0), true);
  assert.equal(isSafeGraphemeBoundary(simpleEmoji, 1), true);
  assert.equal(isSafeGraphemeBoundary(simpleEmoji, 2), false, 'cuts surrogate pair');
  assert.equal(isSafeGraphemeBoundary(simpleEmoji, 3), true);
  assert.equal(isSafeGraphemeBoundary(simpleEmoji, 4), true);

  const skinTone = '好👍🏽？'; // '好'(0), '👍🏽'(1..5), '？'(5)
  assert.equal(isSafeGraphemeBoundary(skinTone, 1), true);
  assert.equal(isSafeGraphemeBoundary(skinTone, 2), false);
  assert.equal(isSafeGraphemeBoundary(skinTone, 3), false, 'cuts skin tone modifier');
  assert.equal(isSafeGraphemeBoundary(skinTone, 4), false);
  assert.equal(isSafeGraphemeBoundary(skinTone, 5), true);

  const zwj = 'a👨‍👩‍👧‍👦？';
  const markOffset = zwj.indexOf('？');
  assert.equal(isSafeGraphemeBoundary(zwj, 1), true);
  for (let i = 2; i < markOffset; i++) {
    assert.equal(isSafeGraphemeBoundary(zwj, i), false, `cuts ZWJ emoji at ${i}`);
  }
  assert.equal(isSafeGraphemeBoundary(zwj, markOffset), true);

  const { leftChar, rightChar } = readBoundaryGraphemesInString(skinTone, 5);
  assert.equal(leftChar, '👍🏽');
  assert.equal(rightChar, '？');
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
  assert.equal(
    classifyTouchGesture({ hadSelectionOnTouchDown: true, nearHandleOnTouchDown: false, selectionAppearedDuringTouch: true }),
    'coarse_long_press',
  );
});

test('mergeLineRects and candidateLineYsForSide handle wrapped lines', () => {
  const lines = mergeLineRects([
    { top: 200, bottom: 222, left: 20, right: 100, width: 80, height: 22 },
    { top: 200, bottom: 222, left: 100, right: 180, width: 80, height: 22 },
    { top: 223, bottom: 245, left: 20, right: 48, width: 28, height: 22 },
  ]);
  assert.equal(lines.length, 2);
  assert.deepEqual(candidateLineYsForSide(lines, 'end'), [234, 211]);
  assert.deepEqual(candidateLineYsForSide(lines, 'start'), [211, 234]);
  assert.deepEqual(candidateLineYsForSide([lines[0]], 'end'), [211]);
});

test('isWithinLastWordBound enforces hard word and anchor limits', () => {
  // Forward: prevSys=4, currSys=6, anchorEnd=2 -> candidate=5 (cmpPrev=+1, cmpCurr=-1, cmpAnchor=+3)
  assert.equal(isWithinLastWordBound(1, -1, 3, 'end'), true);
  // Beyond currSys (candidate=7): cmpPrev=+3, cmpCurr=+1 -> rejected
  assert.equal(isWithinLastWordBound(3, 1, 5, 'end'), false);
  // Before prevSys (candidate=3): cmpPrev=-1, cmpCurr=-3 -> rejected
  assert.equal(isWithinLastWordBound(-1, -3, 1, 'end'), false);
  // Across initial word start/end (cmpAnchor < 0 for forward): rejected
  assert.equal(isWithinLastWordBound(1, -1, -1, 'end'), false);
  // Backward: prevSys=5, currSys=3, anchorStart=6 -> candidate=4 (cmpPrev=-1, cmpCurr=+1, cmpAnchor=-2)
  assert.equal(isWithinLastWordBound(-1, 1, -2, 'start'), true);
  // Backward crossing anchorStart (cmpAnchor > 0): rejected
  assert.equal(isWithinLastWordBound(-1, 1, 1, 'start'), false);
});

test('createCoarseSelectionGuard: live + single post-lift restore, handle drag, cleared, editable, missing bubble', () => {
  const makeEnv = (text, { inBubble = true, editable = false } = {}) => {
    const bubble = inBubble ? { id: 'b1' } : null;
    const parentEl = {
      tagName: editable ? 'TEXTAREA' : 'P',
      isContentEditable: editable,
      parentElement: null,
      closest: (sel) => (inBubble && sel.includes('data-message-bubble') ? bubble : null),
    };
    const textNode = { nodeType: 3, data: text, parentElement: parentEl };
    let range = null;
    let caretOffset = 0;
    const writes = [];
    const timers = [];
    let now = 1000;

    globalThis.document = {
      activeElement: null,
      caretRangeFromPoint: () => ({ startContainer: textNode, startOffset: caretOffset }),
    };

    const sel = {
      get rangeCount() { return range ? 1 : 0; },
      get isCollapsed() { return !range || range.startOffset === range.endOffset; },
      getRangeAt: () => ({
        startContainer: textNode,
        startOffset: range.startOffset,
        endContainer: textNode,
        endOffset: range.endOffset,
        getClientRects: () => [{ top: 200, bottom: 222, left: 20, right: 100, width: 80, height: 22 }],
      }),
      setBaseAndExtent: (_sn, so, _en, eo) => {
        range = { startOffset: so, endOffset: eo };
        writes.push([so, eo]);
      },
    };

    const controller = createCoarseSelectionGuard({
      nowFn: () => now,
      setTimer: (fn) => { timers.push(fn); return timers.length - 1; },
      clearTimer: (id) => { timers[id] = null; },
      postLiftFallbackMs: 35,
    });

    return {
      sel,
      controller,
      writes,
      setRange: (s, e) => { range = s === null ? null : { startOffset: s, endOffset: e }; },
      getRange: () => range,
      setCaret: (off) => { caretOffset = off; },
      advance: (ms) => { now += ms; },
      runTimers: () => {
        for (let i = 0; i < timers.length; i++) {
          const fn = timers[i];
          timers[i] = null;
          if (fn) fn();
        }
      },
    };
  };

  // 1) Coarse forward drag on "回程哪天？晚两天走": live puts [0,5], post-lift WebKit commit [0,6] is fixed ONCE back to [0,5].
  {
    const env = makeEnv('回程哪天？晚两天走');
    env.controller.onNativeTouch(env.sel, 'touchesBegan', 30, 210);
    // Long-press selects initial word "回程" [0,2]
    env.setRange(0, 2);
    env.controller.onSelectionChange(env.sel);
    assert.equal(env.writes.length, 0, 'never fires on first long-press');

    // System advances to [0,4], then jumps [0,4] -> [0,6] while finger is at caret 5
    env.setRange(0, 4);
    env.controller.onSelectionChange(env.sel);
    env.setCaret(5);
    env.controller.onNativeTouch(env.sel, 'touchesMoved', 94, 210);
    env.setRange(0, 6);
    env.controller.onSelectionChange(env.sel);
    assert.deepEqual(env.getRange(), { startOffset: 0, endOffset: 5 }, 'live sets [0,5]');
    assert.equal(env.writes.length, 1);

    // Async selectionchange for our own [0,5] write is ignored
    env.advance(2);
    env.controller.onSelectionChange(env.sel);
    assert.equal(env.writes.length, 1);

    // Finger lifts; WebKit sends its final +4ms end-of-gesture commit [0,6]
    env.advance(10);
    env.controller.onNativeTouch(env.sel, 'touchesEnded', 94, 210);
    env.advance(4);
    env.setRange(0, 6);
    env.controller.onSelectionChange(env.sel);
    assert.deepEqual(env.getRange(), { startOffset: 0, endOffset: 5 }, 'restored once after final commit');
    assert.equal(env.writes.length, 2);

    // Any subsequent change is NOT overridden (consumed once per lift)
    env.advance(20);
    env.setRange(0, 7);
    env.controller.onSelectionChange(env.sel);
    assert.deepEqual(env.getRange(), { startOffset: 0, endOffset: 7 });
    assert.equal(env.writes.length, 2);
    env.runTimers();
    assert.equal(env.writes.length, 2);
  }

  // 2) Handle drag on existing selection is untouched.
  {
    const env = makeEnv('回程哪天？晚两天走');
    env.setRange(0, 2);
    env.controller.onNativeTouch(env.sel, 'touchesBegan', 100, 228); // near end handle
    env.setCaret(5);
    env.controller.onNativeTouch(env.sel, 'touchesMoved', 94, 228);
    env.setRange(0, 6);
    env.controller.onSelectionChange(env.sel);
    env.controller.onNativeTouch(env.sel, 'touchesEnded', 94, 228);
    env.runTimers();
    assert.equal(env.writes.length, 0);
  }

  // 3) Missing bubble attributes (older instance) and editable elements do nothing.
  for (const opts of [{ inBubble: false, editable: false }, { inBubble: true, editable: true }]) {
    const env = makeEnv('回程哪天？晚两天走', opts);
    env.controller.onNativeTouch(env.sel, 'touchesBegan', 30, 210);
    env.setRange(0, 2);
    env.controller.onSelectionChange(env.sel);
    env.setRange(0, 4);
    env.controller.onSelectionChange(env.sel);
    env.setCaret(5);
    env.controller.onNativeTouch(env.sel, 'touchesMoved', 94, 210);
    env.setRange(0, 6);
    env.controller.onSelectionChange(env.sel);
    env.controller.onNativeTouch(env.sel, 'touchesEnded', 94, 210);
    env.runTimers();
    assert.equal(env.writes.length, 0);
  }

  // 4) Cleared selection resets cleanly and never fires.
  {
    const env = makeEnv('回程哪天？晚两天走');
    env.controller.onNativeTouch(env.sel, 'touchesBegan', 30, 210);
    env.setRange(0, 2);
    env.controller.onSelectionChange(env.sel);
    env.setRange(0, 4);
    env.controller.onSelectionChange(env.sel);
    env.setCaret(5);
    env.controller.onNativeTouch(env.sel, 'touchesMoved', 94, 210);
    env.setRange(0, 6);
    env.controller.onSelectionChange(env.sel);
    env.controller.onNativeTouch(env.sel, 'touchesEnded', 94, 210);
    env.setRange(null); // cleared before commit
    env.controller.onSelectionChange(env.sel);
    env.runTimers();
    assert.equal(env.writes.length, 1); // only the live write; never restored after clear
  }

  delete globalThis.document;
});
