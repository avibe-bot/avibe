#!/usr/bin/env node
/**
 * Real-finger WKWebView verification plan for PR #6977 (master 6c8cdaf0a1697ef89dda81850dc54e38167b09ee)
 * per UI lead sesj9ptdac2mk/31503.
 *
 * Modes (`process.argv[3]`):
 *  - `iphone`:
 *      1. HOLD 0.8s + lift (3x each): Topic row, 待办 waiting words, 待办 waiting empty right, 待办 answered
 *         -> sheet opens once (dialogOpenCount==1), stays open after lift, nothing pressed, maxSelectionLen==0 until +1s
 *      4. AFTER 1 (paired right after each hold, 3x each): close sheet, tap same row -> chat opens at FIRST tap (autoBackOnChat)
 *      2. TAP (3x) & slow tap 0.35s (3x) on Topic row + 待办 waiting row -> opens chat, no sheet (autoBackOnChat)
 *      3. HOLD AND MOVE (3x each on Topic row + 待办 waiting row):
 *         - press 0.2s then pull up 40px -> list scrolls, no sheet
 *         - press 0.2s then pull sideways -> swipe (open on Topic row, strike on 待办), no sheet
 *  - `ipad-landscape`:
 *      Sidebar topic row (`aside [data-topic="..."]`), 2x each:
 *      1. HOLD 0.8s + lift
 *      4. close sheet, tap same row -> opens chat at FIRST tap
 *      2. TAP (2x) & slow tap 0.35s (2x) -> opens chat, no sheet
 */
import fs from 'node:fs';

const outPath = process.argv[2] || 'plan.json';
const mode = process.argv[3] || 'iphone';
const stamp = Date.now().toString(36);

function entryUrl(proxyPort, targetPath, token, inboxTab = '') {
  const extra = inboxTab ? `&inboxTab=${encodeURIComponent(inboxTab)}` : '';
  return `http://127.0.0.1:${proxyPort}/__entry?to=${encodeURIComponent(targetPath)}&token=${encodeURIComponent(token)}&lang=zh&clear=1${extra}`;
}

function holdAndAfterTapSteps({
  prefix,
  version,
  selector,
  part,
  returnSelector,
  dismissX,
  dismissY,
  count,
  ensureInView = false,
  captureFirst = true,
}) {
  const out = [];
  for (let i = 0; i < count; i += 1) {
    const n = `n0${i + 1}`;
    // Case 1: HOLD 0.8s and lift, observe until +1.05s after lift
    out.push({
      action: 'longPress',
      holdDuration: 0.80,
      caseId: `${prefix}_c1_hold__${n}`,
      bucket: `${prefix}_c1_hold`,
      version,
      surface: 'wkwebview',
      label: `C1 hold 0.8s #${i + 1} on ${selector} (${part})`,
      selector,
      part,
      ensureInView,
      reuseCal: i > 0,
      autoDismissDialog: false,
      waitAfterSec: 1.05,
      captureAfter: captureFirst && i === 0,
    });
    // Close sheet cleanly via scrim tap
    out.push({
      action: 'tapPoint',
      caseId: `${prefix}_c4_close__${n}`,
      bucket: `${prefix}_c4_close`,
      version,
      surface: 'wkwebview',
      label: `close sheet #${i + 1}`,
      domX: dismissX,
      domY: dismissY,
      reuseCal: true,
      waitAfterSec: 0.45,
      captureAfter: false,
    });
    // Case 4: tap the SAME row -> chat opens at the FIRST tap!
    out.push({
      action: 'tap',
      caseId: `${prefix}_c4_tap_after__${n}`,
      bucket: `${prefix}_c4_tap_after`,
      version,
      surface: 'wkwebview',
      label: `C4 first tap after closing sheet #${i + 1} on ${selector}`,
      selector,
      part,
      ensureInView,
      reuseCal: true,
      autoBackOnChat: true,
      returnSelector,
      waitAfterSec: 0.65,
      captureAfter: captureFirst && i === 0,
    });
  }
  return out;
}

function tapAndSlowTapSteps({ prefix, version, selector, part, returnSelector, count }) {
  const out = [];
  for (let i = 0; i < count; i += 1) {
    out.push({
      action: 'tap',
      caseId: `${prefix}_c2_tap__n0${i + 1}`,
      bucket: `${prefix}_c2_tap`,
      version,
      surface: 'wkwebview',
      label: `C2 plain tap #${i + 1} on ${selector}`,
      selector,
      part,
      ensureInView: false,
      reuseCal: true,
      autoBackOnChat: true,
      returnSelector,
      waitAfterSec: 0.65,
      captureAfter: false,
    });
  }
  for (let i = 0; i < count; i += 1) {
    out.push({
      action: 'longPress',
      holdDuration: 0.35,
      caseId: `${prefix}_c2_slow350__n0${i + 1}`,
      bucket: `${prefix}_c2_slow350`,
      version,
      surface: 'wkwebview',
      label: `C2 slow tap 0.35s #${i + 1} on ${selector}`,
      selector,
      part,
      ensureInView: false,
      reuseCal: true,
      autoDismissDialog: true,
      autoBackOnChat: true,
      returnSelector,
      waitAfterSec: 0.65,
      captureAfter: i === 0,
    });
  }
  return out;
}

if (mode === 'iphone') {
  const topicSel = (id) => `a[data-topic="${id}"]`;
  const topicStrokes = [
    ...holdAndAfterTapSteps({
      prefix: 'ip_topic',
      version: 'topic',
      selector: topicSel('top_end_1'),
      part: 'center',
      returnSelector: topicSel('top_end_1'),
      dismissX: 200,
      dismissY: 110,
      count: 3,
    }),
    ...tapAndSlowTapSteps({
      prefix: 'ip_topic',
      version: 'topic',
      selector: topicSel('top_end_2'),
      part: 'center',
      returnSelector: topicSel('top_end_2'),
      count: 3,
    }),
  ];

  // Case 3 on Topic row: 3x hold 0.2s + pull up 40px (scrolls, no sheet) + 3x hold 0.2s + pull sideways (swipe, no sheet)
  for (let i = 0; i < 3; i += 1) {
    topicStrokes.push({
      caseId: `ip_topic_c3_scroll__n0${i + 1}`,
      bucket: 'ip_topic_c3_scroll',
      version: 'topic',
      surface: 'wkwebview',
      label: `C3 topic hold 0.2s + pull up 40px #${i + 1}`,
      selector: topicSel('top_end_2'),
      part: 'center',
      scrollTopValue: i === 0 ? 0 : 20,
      pressDuration: 0.20,
      dxPx: 0,
      dyPx: -40,
      velocityPxPerSec: 250,
      holdDuration: 0.0,
      waitAfterSec: 0.65,
      reuseCal: true,
      autoDismissDialog: true,
      captureAfter: i === 0,
    });
  }
  const swipeTopicIds = ['top_end_1', 'top_end_2', 'top_chat_1'];
  for (let i = 0; i < 3; i += 1) {
    const tid = swipeTopicIds[i];
    topicStrokes.push({
      caseId: `ip_topic_c3_swipe__n0${i + 1}`,
      bucket: 'ip_topic_c3_swipe',
      version: 'topic',
      surface: 'wkwebview',
      label: `C3 topic hold 0.2s + pull sideways #${i + 1} on ${tid}`,
      selector: topicSel(tid),
      part: 'center',
      scrollTopValue: 0,
      pressDuration: 0.20,
      dxPx: -135,
      dyPx: 0,
      velocityPxPerSec: 300,
      holdDuration: 0.0,
      waitAfterSec: 0.65,
      reuseCal: true,
      autoDismissDialog: true,
      captureAfter: i === 0,
    });
  }

  // Inbox -> tab 待办
  const todoStrokes = [
    ...holdAndAfterTapSteps({
      prefix: 'ip_todo_words',
      version: 'inbox',
      selector: '[data-todo="t_wait_1:0"]',
      part: 'title',
      returnSelector: '[data-todo="t_wait_1:0"]',
      dismissX: 200,
      dismissY: 110,
      count: 3,
    }),
    ...holdAndAfterTapSteps({
      prefix: 'ip_todo_empty',
      version: 'inbox',
      selector: '[data-todo="t_wait_1:0"]',
      part: 'emptyRight',
      returnSelector: '[data-todo="t_wait_1:0"]',
      dismissX: 200,
      dismissY: 110,
      count: 3,
    }),
    ...holdAndAfterTapSteps({
      prefix: 'ip_todo_ans',
      version: 'inbox',
      selector: '[data-todo="t_ans_1:0"]',
      part: 'title',
      returnSelector: '[data-todo="t_ans_1:0"]',
      dismissX: 200,
      dismissY: 110,
      count: 3,
      ensureInView: true,
    }),
    ...tapAndSlowTapSteps({
      prefix: 'ip_todo',
      version: 'inbox',
      selector: '[data-todo="t_wait_1:0"]',
      part: 'title',
      returnSelector: '[data-todo="t_wait_1:0"]',
      count: 3,
    }),
  ];

  // Case 3 on 待办 waiting row: 3x hold 0.2s + pull up 40px + 3x hold 0.2s + pull sideways (commits strike on t_swipe_1..3)
  for (let i = 0; i < 3; i += 1) {
    todoStrokes.push({
      caseId: `ip_todo_c3_scroll__n0${i + 1}`,
      bucket: 'ip_todo_c3_scroll',
      version: 'inbox',
      surface: 'wkwebview',
      label: `C3 todo hold 0.2s + pull up 40px #${i + 1}`,
      selector: '[data-todo="t_fill_1:0"]',
      part: 'center',
      scrollTopValue: i === 0 ? 0 : 20,
      pressDuration: 0.20,
      dxPx: 0,
      dyPx: -40,
      velocityPxPerSec: 250,
      holdDuration: 0.0,
      waitAfterSec: 0.65,
      reuseCal: true,
      autoDismissDialog: true,
      captureAfter: i === 0,
    });
  }
  for (let i = 0; i < 3; i += 1) {
    const tid = `t_swipe_${i + 1}:0`;
    todoStrokes.push({
      caseId: `ip_todo_c3_swipe__n0${i + 1}`,
      bucket: 'ip_todo_c3_swipe',
      version: 'inbox',
      surface: 'wkwebview',
      label: `C3 todo hold 0.2s + pull sideways #${i + 1} on ${tid}`,
      selector: `[data-todo="${tid}"]`,
      part: 'center',
      scrollTopValue: 0,
      pressDuration: 0.20,
      dxPx: -160,
      dyPx: 0,
      velocityPxPerSec: 320,
      holdDuration: 0.0,
      waitAfterSec: 0.75,
      reuseCal: true,
      autoDismissDialog: true,
      captureAfter: i === 0,
    });
  }

  const tokT = `p6977_topic_${stamp}`;
  const tokI = `p6977_inbox_${stamp}`;
  const fullConfig = {
    controlPort: 4190,
    targets: [
      { name: 'topic', vitePort: 5176, proxyPort: 4196, mockMode: 'topic-swipe', lang: 'zh' },
      { name: 'inbox', vitePort: 5176, proxyPort: 4197, mockMode: 'inbox-mark-unread', lang: 'zh' },
    ],
    plan: {
      controlBaseUrl: 'http://127.0.0.1:4190',
      groups: [
        {
          id: 'p6977__iphone__topics',
          version: 'topic',
          surface: 'wkwebview',
          orientation: 'portrait',
          token: tokT,
          resetMock: true,
          url: entryUrl(4196, `/projects?__probe=${encodeURIComponent(tokT)}&__lang=zh&__clear=1&theme=light`, tokT),
          readySelector: topicSel('top_fill_0'),
          setup: [],
          strokes: topicStrokes,
        },
        {
          id: 'p6977__iphone__inbox_todo',
          version: 'inbox',
          surface: 'wkwebview',
          orientation: 'portrait',
          token: tokI,
          resetMock: true,
          url: entryUrl(4197, `/inbox?__probe=${encodeURIComponent(tokI)}&__lang=zh&__clear=1&theme=light`, tokI, 'todo'),
          readySelector: '[data-inbox-filter="todo"]',
          setup: [
            { action: 'tap', selector: '[data-inbox-filter="todo"]', waitSelector: '[data-todo="t_wait_1:0"]' },
          ],
          strokes: todoStrokes,
        },
      ],
    },
  };
  fs.writeFileSync(outPath, JSON.stringify(fullConfig, null, 2));
  console.log(`Wrote PR #6977 iPhone plan: topics=${topicStrokes.length}, inbox_todo=${todoStrokes.length} -> ${outPath}`);
} else if (mode === 'ipad-landscape') {
  const sideSel = (id) => `aside [data-topic="${id}"]`;
  const strokes = [
    // Cold warmup tap on neutral empty area
    {
      action: 'tapPoint',
      caseId: 'ipad_warmup',
      bucket: '',
      version: 'topic',
      surface: 'wkwebview',
      label: 'iPad landscape calibration warmup',
      domX: 600,
      domY: 110,
      reuseCal: false,
      waitAfterSec: 0.4,
      captureAfter: false,
    },
    ...holdAndAfterTapSteps({
      prefix: 'ipad_sidebar',
      version: 'topic',
      selector: sideSel('top_end_1'),
      part: 'center',
      returnSelector: sideSel('top_end_1'),
      dismissX: 600,
      dismissY: 110,
      count: 2,
    }),
    ...tapAndSlowTapSteps({
      prefix: 'ipad_sidebar',
      version: 'topic',
      selector: sideSel('top_end_2'),
      part: 'center',
      returnSelector: sideSel('top_end_2'),
      count: 2,
    }),
  ];
  const tok = `p6977_ipad_${stamp}`;
  const fullConfig = {
    controlPort: 4190,
    targets: [
      { name: 'topic', vitePort: 5176, proxyPort: 4196, mockMode: 'topic-swipe', lang: 'zh' },
    ],
    plan: {
      controlBaseUrl: 'http://127.0.0.1:4190',
      groups: [
        {
          id: 'p6977__ipad_landscape__sidebar',
          version: 'topic',
          surface: 'wkwebview',
          orientation: 'landscape',
          token: tok,
          resetMock: true,
          url: entryUrl(4196, `/projects?__probe=${encodeURIComponent(tok)}&__lang=zh&__clear=1&theme=light`, tok),
          readySelector: sideSel('top_end_2'),
          setup: [],
          strokes,
        },
      ],
    },
  };
  fs.writeFileSync(outPath, JSON.stringify(fullConfig, null, 2));
  console.log(`Wrote PR #6977 iPad landscape plan: sidebar=${strokes.length} -> ${outPath}`);
} else {
  throw new Error(`Unknown mode: ${mode}`);
}
