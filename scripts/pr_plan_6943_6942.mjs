#!/usr/bin/env node
/**
 * Combined single-run WKWebView real-finger plan for UI lead sesj9ptdac2mk/28627:
 *
 *  A. PR #6943 head fd31d167b28c75729a6b38e4b73e5908a438d607 (SelectionQuoteToolbar on release / 1.5 s settle):
 *     (1a) 5x long press (0.85s) -> drag 2 lines (60 px/s) -> rest 1.05s with finger down -> lift (ZH + EN)
 *     (1b) 1x long press (0.85s) -> drag 2 lines (60 px/s) -> rest 2.05s with finger down -> lift
 *          (proves toolbar appears ~1.5s after last change AND stays the SAME DOM element through lift)
 *     (2)  End handle dragged slowly at 25, 40, 80 px/s over ZH & EN (3x each = 18 drags across ~96px, waitAfter=2.4s)
 *     (3)  Tap 「引用」 after a lift AND after a handle drag -> acts once ([data-draft-quote] populated)
 *
 *  B. PR #6942 head 4754c5233b9ca5ace61e2ec4d44abed6601578fa WITH origin/master as BEFORE control:
 *     /inbox -> tab 待办 -> unfold 已划掉 ([data-folded="crossed"] > button), with waiting, answered, and crossed-off rows:
 *     Long press 1.2s (3x each, logging maxSelectionLen through hold + 1.05s after lift, + screenshots):
 *       1. waiting row's words ([data-todo="t_wait_1:0"], part=title)
 *       2. waiting row's empty right part ([data-todo="t_wait_1:0"], part=emptyRight)
 *       3. answered row ([data-todo="t_ans_1:0"], part=title)
 *       4. unfolded crossed-off row ([data-crossed="t_struck_1:0"], part=left)
 */
import fs from 'node:fs';

const outPath = process.argv[2] || 'plan.json';
const stamp = Date.now().toString(36);

function entryUrl(proxyPort, targetPath, token, inboxTab = '') {
  const extra = inboxTab ? `&inboxTab=${encodeURIComponent(inboxTab)}` : '';
  return `http://127.0.0.1:${proxyPort}/__entry?to=${encodeURIComponent(targetPath)}&token=${encodeURIComponent(token)}&lang=zh&clear=1${extra}`;
}

const msgSel = (id) => `[data-message-id="${id}"] [data-message-bubble]`;

function clearSelTap(prefix, version) {
  return {
    action: 'tapPoint',
    caseId: `${prefix}__clear`,
    bucket: '',
    version,
    surface: 'wkwebview',
    label: 'clear selection on right margin',
    domX: 388,
    domY: 160,
    reuseCal: true,
    waitAfterSec: 0.45,
    captureAfter: false,
  };
}

// ===========================================================================
// PART A: PR #6943 (fd31d167b28c)
// ===========================================================================
const strokesA = [
  {
    action: 'tapPoint',
    caseId: 'a__warmup',
    bucket: '',
    version: 'pr6943',
    surface: 'wkwebview',
    label: 'calibrate viewport on right margin',
    domX: 388,
    domY: 160,
    reuseCal: false,
    waitAfterSec: 0.4,
    captureAfter: false,
  },
];

// A(1a): 5x long press -> drag 2 lines -> rest 1.05s -> lift (2 ZH + 3 EN)
const p1Cases = [
  { lang: 'zh', msgId: 'm_zh', part: 'wordLine1', dxPx: 40, dyPx: 75 },
  { lang: 'zh', msgId: 'm_zh', part: 'wordLine2', dxPx: 30, dyPx: 75 },
  { lang: 'en', msgId: 'm_en', part: 'wordLine1', dxPx: 40, dyPx: 75 },
  { lang: 'en', msgId: 'm_en', part: 'wordLine2', dxPx: 30, dyPx: 75 },
  { lang: 'en', msgId: 'm_en', part: 'wordLine1', dxPx: 50, dyPx: 80 },
];
p1Cases.forEach((c, i) => {
  const cid = `a1_rest105_${c.lang}__n0${i + 1}`;
  strokesA.push({
    caseId: cid,
    bucket: `a1_rest105_${c.lang}`,
    version: 'pr6943',
    surface: 'wkwebview',
    label: `A(1a) ${c.lang} long-press 0.85s -> drag 2 lines -> rest 1.05s -> lift`,
    selector: msgSel(c.msgId),
    part: c.part,
    ensureInView: false,
    pressDuration: 0.85,
    dxPx: c.dxPx,
    dyPx: c.dyPx,
    velocityPxPerSec: 60,
    holdDuration: 1.05,
    waitAfterSec: 0.85,
    reuseCal: true,
    skipHitCheck: true,
    captureDuring: i === 0 || i === 2,
    captureAfter: i === 0 || i === 2,
  });
  // On the 5th trial (n05, EN), immediately test A(3a): tap 「引用」 after lift!
  if (i === 4) {
    strokesA.push(
      {
        action: 'tap',
        caseId: 'a3_quote_after_lift',
        bucket: 'a3_quote_tap',
        version: 'pr6943',
        surface: 'wkwebview',
        label: 'A(3a) tap 引用 after lift -> draft quote appears once',
        selector: '[role="toolbar"]:not([data-message-bar]) button',
        textMatch: ['引用', 'Quote'],
        part: 'center',
        waitTargetSec: 3.0,
        reuseCal: true,
        waitAfterSec: 0.7,
        captureAfter: true,
      },
      {
        action: 'tap',
        caseId: 'a3_quote_after_lift__drop',
        bucket: '',
        version: 'pr6943',
        surface: 'wkwebview',
        label: 'clear draft quote chip',
        selector: '[data-draft-quote] button',
        part: 'center',
        waitTargetSec: 2.0,
        reuseCal: true,
        waitAfterSec: 0.4,
        captureAfter: false,
      },
    );
  } else {
    strokesA.push(clearSelTap(cid, 'pr6943'));
  }
});

// A(1b): 1x long press -> drag 2 lines -> rest 2.05s with finger down -> lift
// Expect toolbar appears ~1.5s after last selectionchange AND stays the EXACT same DOM element through lift!
strokesA.push(
  {
    caseId: 'a1b_rest205_en__n01',
    bucket: 'a1b_rest205_en',
    version: 'pr6943',
    surface: 'wkwebview',
    label: 'A(1b) EN long-press 0.85s -> drag 2 lines -> rest 2.05s -> lift (same el through lift)',
    selector: msgSel('m_en'),
    part: 'wordLine1',
    ensureInView: false,
    pressDuration: 0.85,
    dxPx: 40,
    dyPx: 75,
    velocityPxPerSec: 60,
    holdDuration: 2.05,
    waitAfterSec: 0.85,
    reuseCal: true,
    skipHitCheck: true,
    captureDuring: true,
    captureAfter: true,
  },
  clearSelTap('a1b_rest205_en__n01', 'pr6943'),
);

// A(2): End handle dragged slowly at 25, 40, 80 px/s over ZH & EN (3x each = 18 drags)
// Plus on the very last handle drag (en 80 px/s #3), test A(3b): tap 「引用」 after handle drag!
for (const lang of ['zh', 'en']) {
  const msgId = lang === 'zh' ? 'm_zh' : 'm_en';
  for (const speed of [25, 40, 80]) {
    const bucket = `a2_handle_${lang}_${speed}pxs`;
    for (let i = 0; i < 3; i += 1) {
      const cid = `${bucket}__n0${i + 1}`;
      strokesA.push(
        {
          action: 'longPress',
          holdDuration: 0.95,
          caseId: `${cid}__seed`,
          bucket: `${bucket}_seed`,
          version: 'pr6943',
          surface: 'wkwebview',
          label: `seed standing selection on ${msgId} wordLine1`,
          selector: msgSel(msgId),
          part: 'wordLine1',
          ensureInView: false,
          reuseCal: true,
          waitAfterSec: 0.65,
          captureAfter: i === 0 && speed === 25,
        },
        {
          caseId: cid,
          bucket,
          speedLabel: `${speed}pxs`,
          version: 'pr6943',
          surface: 'wkwebview',
          label: `A(2) ${lang} end-handle drag @ ${speed} px/s across ~96px`,
          selector: msgSel(msgId),
          startFromSelectionEndHandle: true,
          handleOffsetX: 0,
          handleOffsetY: 0,
          ensureInView: false,
          pressDuration: 0.05,
          dxPx: 25,
          dyPx: 92,
          velocityPxPerSec: speed,
          holdDuration: 0.0,
          waitAfterSec: 2.35, // > 1.5s settle so post-lift toolbar appearance is captured!
          reuseCal: true,
          skipHitCheck: true,
          captureDuring: i === 0 && speed === 25,
          captureAfter: i === 0,
        },
      );
      if (lang === 'en' && speed === 80 && i === 2) {
        strokesA.push({
          action: 'tap',
          caseId: 'a3_quote_after_handle',
          bucket: 'a3_quote_tap',
          version: 'pr6943',
          surface: 'wkwebview',
          label: 'A(3b) tap 引用 after handle drag -> draft quote appears once',
          selector: '[role="toolbar"]:not([data-message-bar]) button',
          textMatch: ['引用', 'Quote'],
          part: 'center',
          waitTargetSec: 3.0,
          reuseCal: true,
          waitAfterSec: 0.7,
          captureAfter: true,
        });
      } else {
        strokesA.push(clearSelTap(cid, 'pr6943'));
      }
    }
  }
}

// ===========================================================================
// PART B: PR #6942 (4754c5233b9c) vs origin/master (BEFORE control)
// Inbox -> tab 待办 -> unfolded crossed-off -> 1.2s long press x3 on 4 places
// ===========================================================================
function makeInboxHoldStrokes(version, prefix) {
  const strokes = [
    // Unfold crossed-off section first (tap [data-folded="crossed"] > button)
    {
      action: 'tap',
      caseId: `${prefix}__unfold_crossed`,
      bucket: '',
      version,
      surface: 'wkwebview',
      label: `${prefix}: unfold 已划掉 section`,
      selector: '[data-folded="crossed"] > button',
      part: 'center',
      waitTargetSec: 5.0,
      reuseCal: false,
      waitAfterSec: 0.6,
      captureAfter: true,
    },
  ];

  const places = [
    { key: 'wait_words', label: 'waiting row words', selector: '[data-todo="t_wait_1:0"]', part: 'title' },
    { key: 'wait_empty', label: 'waiting row empty right', selector: '[data-todo="t_wait_1:0"]', part: 'emptyRight' },
    { key: 'answered', label: 'answered row', selector: '[data-todo="t_ans_1:0"]', part: 'title' },
    { key: 'crossed', label: 'unfolded crossed-off row', selector: '[data-crossed="t_struck_1:0"]', part: 'left' },
  ];

  for (const p of places) {
    for (let i = 0; i < 3; i += 1) {
      const cid = `${prefix}_${p.key}__n0${i + 1}`;
      strokes.push({
        action: 'longPress',
        holdDuration: 1.2,
        caseId: cid,
        bucket: `${prefix}_${p.key}`,
        version,
        surface: 'wkwebview',
        label: `${prefix}: 1.2s hold on ${p.label} #${i + 1}`,
        selector: p.selector,
        part: p.part,
        ensureInView: false,
        reuseCal: true,
        autoDismissDialog: true,
        waitAfterSec: 1.05, // measure selection until 1 s after lift!
        captureAfter: i === 0,
      });
      // Clear any leftover selection (on master BEFORE control) before next trial
      strokes.push({
        action: 'tapPoint',
        caseId: `${cid}__clear`,
        bucket: '',
        version,
        surface: 'wkwebview',
        label: 'tap empty header margin to clear selection between trials',
        domX: 380,
        domY: 110,
        reuseCal: true,
        waitAfterSec: 0.4,
        captureAfter: false,
      });
    }
  }
  return strokes;
}

const tokA = `p6943_${stamp}`;
const tokBM = `p6942_master_${stamp}`;
const tokBA = `p6942_after_${stamp}`;

const fullConfig = {
  controlPort: 4190,
  targets: [
    { name: 'pr6943', vitePort: 5176, proxyPort: 4196, mockMode: 'chat-selection-lift', lang: 'zh' },
    { name: 'master_b', vitePort: 5177, proxyPort: 4197, mockMode: 'inbox-mark-unread', lang: 'zh' },
    { name: 'pr6942', vitePort: 5178, proxyPort: 4198, mockMode: 'inbox-mark-unread', lang: 'zh' },
  ],
  plan: {
    controlBaseUrl: 'http://127.0.0.1:4190',
    groups: [
      {
        id: 'part_a__pr6943_selection_lift',
        version: 'pr6943',
        surface: 'wkwebview',
        orientation: 'portrait',
        token: tokA,
        resetMock: true,
        url: entryUrl(4196, `/chat/top_walk_1?__probe=${encodeURIComponent(tokA)}&__lang=zh&__clear=1&theme=light`, tokA),
        readySelector: msgSel('m_en'),
        setup: [],
        strokes: strokesA,
      },
      {
        id: 'part_b__master_before_inbox_todo_hold',
        version: 'master_b',
        surface: 'wkwebview',
        orientation: 'portrait',
        token: tokBM,
        resetMock: true,
        url: entryUrl(4197, `/inbox?__probe=${encodeURIComponent(tokBM)}&__lang=zh&__clear=1&theme=light`, tokBM, 'todo'),
        readySelector: '[data-inbox-filter="todo"]',
        setup: [
          { action: 'tap', selector: '[data-inbox-filter="todo"]', waitSelector: '[data-todo="t_wait_1:0"]' },
        ],
        strokes: makeInboxHoldStrokes('master_b', 'b_master'),
      },
      {
        id: 'part_b__pr6942_after_inbox_todo_hold',
        version: 'pr6942',
        surface: 'wkwebview',
        orientation: 'portrait',
        token: tokBA,
        resetMock: true,
        url: entryUrl(4198, `/inbox?__probe=${encodeURIComponent(tokBA)}&__lang=zh&__clear=1&theme=light`, tokBA, 'todo'),
        readySelector: '[data-inbox-filter="todo"]',
        setup: [
          { action: 'tap', selector: '[data-inbox-filter="todo"]', waitSelector: '[data-todo="t_wait_1:0"]' },
        ],
        strokes: makeInboxHoldStrokes('pr6942', 'b_pr6942'),
      },
    ],
  },
};

fs.writeFileSync(outPath, JSON.stringify(fullConfig, null, 2));
console.log(`Wrote combined #6943 + #6942 plan: A=${strokesA.length}, B_master=${fullConfig.plan.groups[1].strokes.length}, B_pr6942=${fullConfig.plan.groups[2].strokes.length} -> ${outPath}`);
