#!/usr/bin/env node
/**
 * Real-finger iPhone simulator verification for PR #6829 (SelectionQuoteToolbar touch click-through fix)
 * on latest HEAD b8d64f3d90d082e2bf04a4d560274c99cabc417f vs c89e259298 (before fix) & origin/master.
 *
 * Compact 3-bubble layout (m_top, m_mid, m_bot all visible simultaneously without scrolling):
 *  - Selecting mid-line word in m_mid wordLine1 (top half) places toolbar ABOVE -> directly over m_top (bubble above)
 *  - Selecting mid-line word in m_top wordLine4 (top half) places toolbar ABOVE -> directly over m_top (same bubble)
 *  - Selecting mid-line word in m_mid wordLine4/5 (bottom half) places toolbar BELOW -> over m_mid / m_bot
 */
import fs from 'node:fs';

const outPath = process.argv[2] || 'plan.json';
const stamp = Date.now().toString(36);

function entryUrl(proxyPort, targetPath, token) {
  return `http://127.0.0.1:${proxyPort}/__entry?to=${encodeURIComponent(targetPath)}&token=${encodeURIComponent(token)}&lang=zh&clear=1`;
}

const msgSel = (id) => `[data-message-id="${id}"] [data-message-bubble]`;

function warmupTap(prefix, version) {
  return {
    action: 'tapPoint',
    caseId: `${prefix}__warmup`,
    bucket: '',
    version,
    surface: 'wkwebview',
    label: 'cold warmup tap on top margin',
    domX: 200,
    domY: 74,
    reuseCal: false,
    waitAfterSec: 0.4,
    captureAfter: false,
  };
}

function selectAndTapPair({
  prefix,
  version,
  bucket,
  label,
  msgId,
  wordPart,
  btnSelector,
  btnTextMatch,
  captureAfter = false,
}) {
  return [
    {
      action: 'longPress',
      holdDuration: 0.95,
      caseId: `${prefix}__select`,
      bucket: `${bucket}_select`,
      version,
      surface: 'wkwebview',
      label: `long-press ${msgId} ${wordPart} to select word`,
      selector: msgSel(msgId),
      part: wordPart,
      ensureInView: false,
      waitSelector: '[role="toolbar"]:not([data-message-bar])',
      reuseCal: true,
      waitAfterSec: 0.55,
      captureAfter,
    },
    {
      action: 'tap',
      caseId: `${prefix}__tap`,
      bucket,
      version,
      surface: 'wkwebview',
      label,
      selector: btnSelector,
      ...(btnTextMatch ? { textMatch: btnTextMatch } : {}),
      part: 'center',
      waitTargetSec: 3.0,
      reuseCal: true,
      waitAfterSec: 1.25, // > 1 s per UI lead brief
      captureAfter: true,
    },
  ];
}

function dismissBarStep(prefix, version) {
  return {
    action: 'tapPoint',
    caseId: `${prefix}__dismiss`,
    bucket: '',
    version,
    surface: 'wkwebview',
    label: 'dismiss any open bar/selection',
    domX: 385,
    domY: 220,
    reuseCal: true,
    waitAfterSec: 0.45,
    captureAfter: false,
  };
}

// 1. origin/master control: tap 「引用」 (over bubble above + over same bubble)
const masterStrokes = [
  warmupTap('master', 'master'),
  ...selectAndTapPair({
    prefix: 'master_quote_above__n01',
    version: 'master',
    bucket: 'master_before_clickthrough',
    label: 'master: tap 引用 (over bubble above m_top)',
    msgId: 'm_mid',
    wordPart: 'wordLine1',
    btnSelector: '[role="toolbar"]:not([data-message-bar]) button',
    btnTextMatch: ['引用', 'Quote'],
    captureAfter: true,
  }),
  dismissBarStep('master_quote_above__n01', 'master'),
  ...selectAndTapPair({
    prefix: 'master_quote_same__n02',
    version: 'master',
    bucket: 'master_before_clickthrough',
    label: 'master: tap 引用 (over same bubble m_top)',
    msgId: 'm_top',
    wordPart: 'wordLine4',
    btnSelector: '[role="toolbar"]:not([data-message-bar]) button',
    btnTextMatch: ['引用', 'Quote'],
    captureAfter: true,
  }),
];

// 2. c89e259298 (PR #6829 parent before 73cea17045): 1x 待办 (over bubble above) + 1x 收藏 (over same bubble)
const beforeFixStrokes = [
  warmupTap('before_fix', 'before_fix'),
  ...selectAndTapPair({
    prefix: 'before_fix_todo_above__n01',
    version: 'before_fix',
    bucket: 'before_fix_clickthrough',
    label: 'before_fix (c89e2592): tap 待办 (over bubble above m_top)',
    msgId: 'm_mid',
    wordPart: 'wordLine1',
    btnSelector: '[data-selection-todo]',
    captureAfter: true,
  }),
  dismissBarStep('before_fix_todo_above__n01', 'before_fix'),
  ...selectAndTapPair({
    prefix: 'before_fix_keep_same__n02',
    version: 'before_fix',
    bucket: 'before_fix_clickthrough',
    label: 'before_fix (c89e2592): tap 收藏 (over same bubble m_top)',
    msgId: 'm_top',
    wordPart: 'wordLine4',
    btnSelector: '[data-selection-kept]',
    captureAfter: true,
  }),
];

// 3. b8d64f3d90 (PR #6829 latest HEAD):
//    - 「待办」 x5 (over bubble above AND over same bubble)
//    - 「收藏」 x5 (over bubble above AND over same bubble)
//    - Normal tap on a bubble right after x5
const afterStrokes = [warmupTap('after_6829', 'after_6829')];

const todoTargets = [
  { msgId: 'm_mid', wordPart: 'wordLine1', placement: 'over-bubble-above' },
  { msgId: 'm_top', wordPart: 'wordLine4', placement: 'over-same-bubble' },
  { msgId: 'm_mid', wordPart: 'wordLine2', placement: 'over-bubble-above' },
  { msgId: 'm_top', wordPart: 'wordLine3', placement: 'over-same-bubble' },
  { msgId: 'm_mid', wordPart: 'wordLine3', placement: 'over-same-or-above' },
];
todoTargets.forEach((t, i) => {
  afterStrokes.push(
    ...selectAndTapPair({
      prefix: `after_6829_todo__n0${i + 1}`,
      version: 'after_6829',
      bucket: 'after_6829_todo',
      label: `after_6829: tap 待办 #${i + 1} (${t.placement}, ${t.msgId} ${t.wordPart})`,
      msgId: t.msgId,
      wordPart: t.wordPart,
      btnSelector: '[data-selection-todo]',
      captureAfter: i < 2,
    }),
  );
});

const keepTargets = [
  { msgId: 'm_mid', wordPart: 'wordLine1', placement: 'over-bubble-above' },
  { msgId: 'm_top', wordPart: 'wordLine4', placement: 'over-same-bubble' },
  { msgId: 'm_mid', wordPart: 'wordLine2', placement: 'over-bubble-above' },
  { msgId: 'm_top', wordPart: 'wordLine3', placement: 'over-same-bubble' },
  { msgId: 'm_mid', wordPart: 'wordLine4', placement: 'over-same-or-below' },
];
keepTargets.forEach((t, i) => {
  afterStrokes.push(
    ...selectAndTapPair({
      prefix: `after_6829_keep__n0${i + 1}`,
      version: 'after_6829',
      bucket: 'after_6829_keep',
      label: `after_6829: tap 收藏 #${i + 1} (${t.placement}, ${t.msgId} ${t.wordPart})`,
      msgId: t.msgId,
      wordPart: t.wordPart,
      btnSelector: '[data-selection-kept]',
      captureAfter: i < 2,
    }),
  );
});

// Normal tap on a bubble RIGHT AFTER the 5th 收藏 tap (5 times) -> [data-message-bar] opens at once 5/5!
const normalTapTargets = [
  { msgId: 'm_mid', wordPart: 'wordLine2' },
  { msgId: 'm_top', wordPart: 'wordLine2' },
  { msgId: 'm_mid', wordPart: 'wordLine3' },
  { msgId: 'm_bot', wordPart: 'wordLine1' },
  { msgId: 'm_mid', wordPart: 'wordLine1' },
];
normalTapTargets.forEach((t, i) => {
  afterStrokes.push({
    action: 'tap',
    caseId: `after_6829_normal_tap__n0${i + 1}`,
    bucket: 'after_6829_normal_tap',
    version: 'after_6829',
    surface: 'wkwebview',
    label: `normal tap right after #${i + 1} on ${t.msgId} -> [data-message-bar] opens at once`,
    selector: msgSel(t.msgId),
    part: t.wordPart,
    ensureInView: false,
    reuseCal: true,
    waitAfterSec: 0.55,
    captureAfter: i === 0,
  });
  afterStrokes.push(dismissBarStep(`after_6829_normal_tap__n0${i + 1}`, 'after_6829'));
});

const tokM = `p6829_master_${stamp}`;
const tokB = `p6829_before_${stamp}`;
const tokA = `p6829_after_${stamp}`;

const fullConfig = {
  controlPort: 4190,
  targets: [
    { name: 'master', vitePort: 5176, proxyPort: 4196, mockMode: 'chat-todo', lang: 'zh' },
    { name: 'before_fix', vitePort: 5177, proxyPort: 4197, mockMode: 'chat-todo', lang: 'zh' },
    { name: 'after_6829', vitePort: 5178, proxyPort: 4198, mockMode: 'chat-todo', lang: 'zh' },
  ],
  plan: {
    controlBaseUrl: 'http://127.0.0.1:4190',
    groups: [
      {
        id: 'p6829__master_before',
        version: 'master',
        surface: 'wkwebview',
        orientation: 'portrait',
        token: tokM,
        resetMock: true,
        url: entryUrl(4196, `/chat/top_walk_1?__probe=${encodeURIComponent(tokM)}&__lang=zh&__clear=1&theme=light`, tokM),
        readySelector: msgSel('m_bot'),
        setup: [],
        strokes: masterStrokes,
      },
      {
        id: 'p6829__c89e2592_before_fix',
        version: 'before_fix',
        surface: 'wkwebview',
        orientation: 'portrait',
        token: tokB,
        resetMock: true,
        url: entryUrl(4197, `/chat/top_walk_1?__probe=${encodeURIComponent(tokB)}&__lang=zh&__clear=1&theme=light`, tokB),
        readySelector: msgSel('m_bot'),
        setup: [],
        strokes: beforeFixStrokes,
      },
      {
        id: 'p6829__b8d64f3d_after_fix',
        version: 'after_6829',
        surface: 'wkwebview',
        orientation: 'portrait',
        token: tokA,
        resetMock: true,
        url: entryUrl(4198, `/chat/top_walk_1?__probe=${encodeURIComponent(tokA)}&__lang=zh&__clear=1&theme=light`, tokA),
        readySelector: msgSel('m_bot'),
        setup: [],
        strokes: afterStrokes,
      },
    ],
  },
};

fs.writeFileSync(outPath, JSON.stringify(fullConfig, null, 2));
console.log(`Wrote PR #6829 plan: master=${masterStrokes.length}, before_fix=${beforeFixStrokes.length}, after=${afterStrokes.length} steps -> ${outPath}`);
