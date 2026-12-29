#!/usr/bin/env node
/**
 * Parameterized real-finger iOS Simulator test plan for PR #6689
 * (head 5ef137a3295069d4ea2dfb7ba96750228895f21c: mark read Inbox rows unread via swipe).
 *
 * Tests on the real `/inbox` page (tab 全部) backed by stateful mock API
 * (`POST /api/sessions/<id>/mark-unread` & `mark-read`):
 *  1. Read row pulled left & right past threshold: 「标为未读」 uncovered while pulling,
 *     afterwards badge 1, row stays in place, NO chat opens (3x each in WKWebView, 1x in Safari)
 *  2. Short pull on read row: follows & springs back, nothing marked
 *  3. Unread row pulled left & right: 「已读」 uncovered while pulling, marked read, no chat
 *  4. Down with little drift: list scrolls, nothing marked
 *  5. Plain tap on a read row: opens its chat (`/chat/...`)
 */
import fs from 'node:fs';

const outPath = process.argv[2] || 'plan.json';
const stamp = Date.now().toString(36);

const PORT_6689_VITE = 5177;
const PORT_6689_PROXY = 4197;

function entryUrl(proxyPort, targetPath, token, lang = 'zh') {
  return `http://127.0.0.1:${proxyPort}/__entry?to=${encodeURIComponent(targetPath)}&token=${encodeURIComponent(token)}&lang=${lang}&clear=1&inboxTab=all`;
}

function makeGroup(surface) {
  const tok = `i6689_${surface}_${stamp}`;
  const p = `i6689__${surface}`;
  const strokes = [];

  const leftCount = surface === 'wkwebview' ? 3 : 1;
  const rightCount = surface === 'wkwebview' ? 3 : 1;

  // 1L: read row pulled left past threshold -> 「标为未读」, badge 1, in place, no chat
  for (let i = 1; i <= leftCount; i += 1) {
    strokes.push({
      caseId: `${p}__1L_r${i}`,
      version: 'pr6689',
      surface,
      label: `1L(r${i}). read row left (>1/3) -> 标为未读, badge 1, in place, no chat`,
      selector: `[data-inbox-session-id="ses-read-${i}"]`,
      part: 'right',
      dxFrac: -0.45,
      dyPx: 0,
      pressDuration: 0.05,
      velocity: 'slow',
      holdDuration: 1.8,
      captureDuring: true,
      captureAfter: true,
    });
  }

  // 1R: read row pulled right past threshold -> 「标为未读」, badge 1, in place, no chat
  for (let i = 1; i <= rightCount; i += 1) {
    const rowNum = 3 + i; // ses-read-4, 5, 6
    strokes.push({
      caseId: `${p}__1R_r${i}`,
      version: 'pr6689',
      surface,
      label: `1R(r${i}). read row right (>1/3) -> 标为未读, badge 1, in place, no chat`,
      selector: `[data-inbox-session-id="ses-read-${rowNum}"]`,
      part: 'left',
      dxFrac: 0.45,
      dyPx: 0,
      pressDuration: 0.05,
      velocity: 'slow',
      holdDuration: 1.8,
      captureDuring: true,
      captureAfter: true,
    });
  }

  // 2: short pull on a read row -> follows & springs back, nothing marked
  strokes.push({
    caseId: `${p}__2_short_read`,
    version: 'pr6689',
    surface,
    label: '2. read row short pull (~16%) -> follows & springs back, stays read',
    selector: '[data-inbox-session-id="ses-read-7"]',
    part: 'left',
    dxFrac: 0.16,
    dyPx: 0,
    pressDuration: 0.05,
    velocity: 'slow',
    holdDuration: 1.6,
    captureDuring: true,
    captureAfter: true,
  });

  // 3L & 3R: unread rows pulled left and right -> 「已读」, marked read, no chat
  strokes.push(
    {
      caseId: `${p}__3L_unread_left`,
      version: 'pr6689',
      surface,
      label: '3L. unread row left (>1/3) -> 已读, marked read, no chat',
      selector: '[data-inbox-session-id="ses-unread-1"]',
      part: 'right',
      ensureInView: true,
      dxFrac: -0.45,
      dyPx: 0,
      pressDuration: 0.05,
      velocity: 'slow',
      holdDuration: 1.8,
      captureDuring: true,
      captureAfter: true,
    },
    {
      caseId: `${p}__3R_unread_right`,
      version: 'pr6689',
      surface,
      label: '3R. unread row right (>1/3) -> 已读, marked read, no chat',
      selector: '[data-inbox-session-id="ses-unread-2"]',
      part: 'left',
      ensureInView: true,
      dxFrac: 0.45,
      dyPx: 0,
      pressDuration: 0.05,
      velocity: 'slow',
      holdDuration: 1.8,
      captureDuring: true,
      captureAfter: true,
    },
  );

  // 4: down with a little drift -> scrolls, nothing marked
  strokes.push({
    caseId: `${p}__4_scroll_drift`,
    version: 'pr6689',
    surface,
    label: '4. down with little drift -> list scrolls, nothing marked',
    selector: '[data-inbox-session-id="ses-read-8"]',
    part: 'center',
    resetScrollTop: true,
    dxPx: 20,
    dyPx: -260,
    pressDuration: 0.05,
    velocity: 'slow',
    holdDuration: 0.2,
    captureDuring: false,
    captureAfter: true,
  });

  // 5: plain tap on a read row -> opens its chat
  strokes.push({
    caseId: `${p}__5_tap_read_opens_chat`,
    version: 'pr6689',
    surface,
    action: 'tap',
    label: '5. plain tap on read row -> opens /chat/ses-read-8',
    selector: '[data-inbox-session-id="ses-read-8"]',
    part: 'center',
    resetScrollTop: true,
    ensureInView: true,
    waitAfterSec: 1.0,
    captureAfter: true,
  });

  return {
    id: `i6689__${surface}`,
    version: 'pr6689',
    surface,
    token: tok,
    resetMock: true,
    url: entryUrl(
      PORT_6689_PROXY,
      `/inbox?__probe=${encodeURIComponent(tok)}&__lang=zh&theme=light`,
      tok,
    ),
    readySelector: '[data-inbox-session-id="ses-read-1"]',
    setup: [],
    strokes,
  };
}

// WKWebView already 11/11 green in run 52175246210; run Safari now with tab 全部 pre-seeded!
const groups = [makeGroup('safari')];

const fullConfig = {
  controlPort: 4190,
  targets: [
    { name: 'pr6689', vitePort: PORT_6689_VITE, proxyPort: PORT_6689_PROXY, mockMode: 'inbox-mark-unread', lang: 'zh' },
  ],
  plan: {
    controlBaseUrl: 'http://127.0.0.1:4190',
    groups,
  },
};

fs.writeFileSync(outPath, JSON.stringify(fullConfig, null, 2));
console.log(`Wrote plan with ${groups.length} groups (${groups.reduce((n, g) => n + g.strokes.length, 0)} steps) to ${outPath}`);
