#!/usr/bin/env node
/**
 * Focused Round-3 verification plan for PR #6789 (`78d0f06f00126e908e6a9357f630181cb648d7f0`):
 * verifies the window-capture `pointerup`/`pointercancel` fix when lifting 2-3 rows below!
 *
 * Modes (`process.argv[3]`):
 *  - `iphone` (default):
 *      1. Inbox (tab 全部):
 *         - 30 deg × 20 (10 slow 250 + 10 quick 900, 260 px long -> lifts ~130 px / 2.4 rows below)
 *         - 45 deg × 20 (10 slow 250 + 10 quick 900, 260 px long -> lifts ~184 px / 3.3 rows below)
 *         - Steep 75 deg × 5 (nothing moves, scrolls)
 *         - Same row swiped twice in a row (ses-read-10: mark unread -> mark read)
 *      2. Topics (`/projects`):
 *         - 45 deg × 20 (10 slow 250 + 10 quick 900, 175 px long -> lifts ~124 px / 2.2 rows below)
 *         - Steep 75 deg × 5 (nothing moves, scrolls)
 *         - Same row swiped twice in a row (top_end_1: open -> close -> open)
 *  - `ipad`:
 *      1. Native iPad sidebar (`/projects`):
 *         - 45 deg × 5 (125 px long -> lifts ~88 px / 2 rows below)
 */
import fs from 'node:fs';

const outPath = process.argv[2] || 'plan.json';
const mode = process.argv[3] || 'iphone';
const stamp = Date.now().toString(36);

function entryUrl(proxyPort, targetPath, token, extra = '') {
  return `http://127.0.0.1:${proxyPort}/__entry?to=${encodeURIComponent(targetPath)}&token=${encodeURIComponent(token)}&lang=zh&clear=1${extra}`;
}

function buildInboxGroup({ prefix, version, proxyPort }) {
  // 260 px at 30 deg => dx=-225, dy=+130 (~2.4 rows below); at 45 deg => dx=-184, dy=+184 (~3.3 rows below)!
  const LENGTH = 260;
  // Rotate across rows near upper-middle of screen so +184 px down stays well above bottom tab bar!
  const ROW_IDS = ['ses-read-1', 'ses-read-2', 'ses-read-3', 'ses-read-4', 'ses-read-5'];
  const strokes = [];
  let seq = 0;
  const nextScroll = () => {
    seq += 1;
    return seq % 2 === 1 ? 60 : 64;
  };

  for (const angleDeg of [30, 45]) {
    const rad = (angleDeg * Math.PI) / 180;
    const dxPx = Math.round(-LENGTH * Math.cos(rad) * 10) / 10;
    const dyPx = Math.round(LENGTH * Math.sin(rad) * 10) / 10;
    for (const [speedLabel, vel] of [['slow250', 250], ['quick900', 900]]) {
      const bucket = `${prefix}_a${angleDeg}_${speedLabel}`;
      for (let i = 0; i < 10; i += 1) {
        const sid = ROW_IDS[i % ROW_IDS.length];
        strokes.push({
          caseId: `${prefix}__a${angleDeg}_${speedLabel}__n${String(i + 1).padStart(2, '0')}`,
          bucket,
          angleDeg,
          speedLabel,
          version,
          surface: 'wkwebview',
          label: `${prefix} ${angleDeg}deg ${speedLabel} (${dxPx},${dyPx}) on ${sid}`,
          selector: `[data-inbox-session-id="${sid}"]`,
          part: 'right',
          scrollTopValue: nextScroll(),
          dxPx,
          dyPx,
          pressDuration: 0.03,
          velocityPxPerSec: vel,
          holdDuration: 0.0,
          waitAfterSec: 0.45,
          reuseCal: strokes.length > 0,
          captureDuring: false,
          captureAfter: i === 0,
        });
      }
    }
  }

  // Steep 75 deg × 5
  for (let i = 0; i < 5; i += 1) {
    const rad = (75 * Math.PI) / 180;
    const dxPx = Math.round(-130 * Math.cos(rad) * 10) / 10;
    const dyPx = Math.round(130 * Math.sin(rad) * 10) / 10;
    strokes.push({
      caseId: `${prefix}__a75_steep__n0${i + 1}`,
      bucket: `${prefix}_a75_steep`,
      angleDeg: 75,
      speedLabel: i >= 3 ? 'quick900' : 'slow250',
      version,
      surface: 'wkwebview',
      label: `${prefix} 75deg steep on ses-read-6`,
      selector: '[data-inbox-session-id="ses-read-6"]',
      part: 'right',
      scrollTopValue: i % 2 === 0 ? 180 : 184,
      dxPx,
      dyPx,
      pressDuration: 0.03,
      velocityPxPerSec: i >= 3 ? 900 : 250,
      holdDuration: 0.0,
      waitAfterSec: 0.35,
      reuseCal: true,
      captureDuring: false,
      captureAfter: false,
    });
  }

  // Same row swiped twice in a row (ses-read-7: read -> unread -> read, 45 deg cross-row both times!)
  for (let pass = 1; pass <= 2; pass += 1) {
    strokes.push({
      caseId: `${prefix}__same_row_twice__p${pass}`,
      bucket: `${prefix}_same_row_twice`,
      angleDeg: 45,
      speedLabel: 'quick900',
      version,
      surface: 'wkwebview',
      label: `${prefix} same row ses-read-7 swipe #${pass} (45deg cross-row)`,
      selector: '[data-inbox-session-id="ses-read-7"]',
      part: 'right',
      scrollTopValue: pass === 1 ? 180 : 184,
      dxPx: -184,
      dyPx: 184,
      pressDuration: 0.03,
      velocityPxPerSec: 900,
      holdDuration: 0.0,
      waitAfterSec: 0.55,
      reuseCal: true,
      captureDuring: false,
      captureAfter: true,
    });
  }

  const tok = `r3_${prefix}_${stamp}`;
  return {
    id: `${prefix}__wkwebview`,
    version,
    surface: 'wkwebview',
    token: tok,
    resetMock: true,
    url: entryUrl(proxyPort, `/inbox?__probe=${encodeURIComponent(tok)}&__lang=zh&theme=light`, tok, '&inboxTab=all'),
    readySelector: '[data-inbox-session-id="ses-read-1"]',
    setup: [],
    strokes,
  };
}

function buildTopicsGroup({ prefix, version, proxyPort }) {
  // 175 px at 45 deg => dx=-123.7, dy=+123.7 (~2.2 rows below!)
  const LENGTH = 175;
  const ROW_IDS = ['top_end_2', 'top_fill_0', 'top_fill_1', 'top_fill_2'];
  const strokes = [];
  let seq = 0;
  const nextScroll = () => {
    seq += 1;
    return seq % 2 === 1 ? 180 : 184;
  };

  const rad45 = (45 * Math.PI) / 180;
  const dx45 = Math.round(-LENGTH * Math.cos(rad45) * 10) / 10;
  const dy45 = Math.round(LENGTH * Math.sin(rad45) * 10) / 10;

  for (const [speedLabel, vel] of [['slow250', 250], ['quick900', 900]]) {
    const bucket = `${prefix}_a45_${speedLabel}`;
    for (let i = 0; i < 10; i += 1) {
      const rowId = ROW_IDS[i % ROW_IDS.length];
      strokes.push({
        caseId: `${prefix}__a45_${speedLabel}__n${String(i + 1).padStart(2, '0')}`,
        bucket,
        angleDeg: 45,
        speedLabel,
        version,
        surface: 'wkwebview',
        label: `${prefix} 45deg ${speedLabel} (${dx45},${dy45}) on ${rowId}`,
        selector: `a[data-topic="${rowId}"]`,
        part: 'right',
        scrollTopValue: nextScroll(),
        dxPx: dx45,
        dyPx: dy45,
        pressDuration: 0.03,
        velocityPxPerSec: vel,
        holdDuration: 0.0,
        waitAfterSec: 0.35,
        reuseCal: strokes.length > 0,
        autoDismissDialog: true,
        captureDuring: false,
        captureAfter: i === 0,
      });
    }
  }

  // Steep 75 deg × 5
  for (let i = 0; i < 5; i += 1) {
    const rad = (75 * Math.PI) / 180;
    const dxPx = Math.round(-130 * Math.cos(rad) * 10) / 10;
    const dyPx = Math.round(130 * Math.sin(rad) * 10) / 10;
    strokes.push({
      caseId: `${prefix}__a75_steep__n0${i + 1}`,
      bucket: `${prefix}_a75_steep`,
      angleDeg: 75,
      speedLabel: i >= 3 ? 'quick900' : 'slow250',
      version,
      surface: 'wkwebview',
      label: `${prefix} 75deg steep on top_fill_0`,
      selector: 'a[data-topic="top_fill_0"]',
      part: 'right',
      scrollTopValue: nextScroll(),
      dxPx,
      dyPx,
      pressDuration: 0.03,
      velocityPxPerSec: i >= 3 ? 900 : 250,
      holdDuration: 0.0,
      waitAfterSec: 0.35,
      reuseCal: true,
      autoDismissDialog: true,
      captureDuring: false,
      captureAfter: false,
    });
  }

  // Same topic row swiped twice in a row (top_fill_0: open -> scroll closes -> open again)
  for (let pass = 1; pass <= 2; pass += 1) {
    strokes.push({
      caseId: `${prefix}__same_row_twice__p${pass}`,
      bucket: `${prefix}_same_row_twice`,
      angleDeg: 45,
      speedLabel: 'quick900',
      version,
      surface: 'wkwebview',
      label: `${prefix} same row top_fill_0 swipe #${pass} (45deg cross-row)`,
      selector: 'a[data-topic="top_fill_0"]',
      part: 'right',
      scrollTopValue: nextScroll(),
      dxPx: dx45,
      dyPx: dy45,
      pressDuration: 0.03,
      velocityPxPerSec: 900,
      holdDuration: 0.0,
      waitAfterSec: 0.4,
      reuseCal: true,
      autoDismissDialog: true,
      captureDuring: false,
      captureAfter: true,
    });
  }

  const tok = `r3_${prefix}_${stamp}`;
  return {
    id: `${prefix}__wkwebview`,
    version,
    surface: 'wkwebview',
    token: tok,
    resetMock: true,
    url: entryUrl(proxyPort, `/projects?__probe=${encodeURIComponent(tok)}&__lang=zh&__clear=1&theme=light`, tok),
    readySelector: 'a[data-topic="top_fill_2"]',
    setup: [],
    strokes,
  };
}

function buildIpadSidebarGroup({ prefix, version, proxyPort }) {
  // 125 px at 45 deg => dx=-88.4, dy=+88.4 (~2 rows below in iPad sidebar!)
  const LENGTH = 125;
  const rad = (45 * Math.PI) / 180;
  const dxPx = Math.round(-LENGTH * Math.cos(rad) * 10) / 10;
  const dyPx = Math.round(LENGTH * Math.sin(rad) * 10) / 10;
  const ROW_IDS = ['top_end_1', 'top_end_2', 'top_fill_0', 'top_fill_1', 'top_fill_2'];
  const strokes = [];

  for (let i = 0; i < 5; i += 1) {
    const isQuick = i >= 3;
    const rowId = ROW_IDS[i % ROW_IDS.length];
    strokes.push({
      caseId: `${prefix}__a45__n0${i + 1}`,
      bucket: `${prefix}_a45`,
      angleDeg: 45,
      speedLabel: isQuick ? 'quick900' : 'slow250',
      version,
      surface: 'wkwebview',
      label: `${prefix} 45deg (${dxPx},${dyPx}) on ${rowId}`,
      selector: `aside [data-topic="${rowId}"]`,
      part: 'right',
      scrollTopValue: i % 2 === 0 ? 80 : 84,
      dxPx,
      dyPx,
      pressDuration: 0.03,
      velocityPxPerSec: isQuick ? 900 : 250,
      holdDuration: 0.0,
      waitAfterSec: 0.45,
      reuseCal: strokes.length > 0,
      autoDismissDialog: true,
      captureDuring: false,
      captureAfter: i === 0,
    });
  }

  const tok = `r3_${prefix}_${stamp}`;
  return {
    id: `${prefix}__wkwebview`,
    version,
    surface: 'wkwebview',
    token: tok,
    resetMock: true,
    url: entryUrl(proxyPort, `/projects?__probe=${encodeURIComponent(tok)}&__lang=zh&__clear=1&theme=light`, tok),
    readySelector: 'aside [data-topic="top_end_1"]',
    setup: [],
    strokes,
  };
}

let targets;
let groups;

if (mode === 'ipad') {
  targets = [
    { name: 'r3', vitePort: 5176, proxyPort: 4196, mockMode: 'topic-swipe', lang: 'zh' },
  ];
  groups = [
    buildIpadSidebarGroup({ prefix: 'r3_ipad_sidebar', version: 'r3', proxyPort: 4196 }),
  ];
} else {
  targets = [
    { name: 'r3_inbox', vitePort: 5176, proxyPort: 4197, mockMode: 'inbox-mark-unread', lang: 'zh' },
    { name: 'r3_topics', vitePort: 5176, proxyPort: 4196, mockMode: 'topic-swipe', lang: 'zh' },
  ];
  groups = [
    buildInboxGroup({ prefix: 'r3_inbox', version: 'r3_inbox', proxyPort: 4197 }),
    buildTopicsGroup({ prefix: 'r3_topics', version: 'r3_topics', proxyPort: 4196 }),
  ];
}

const fullConfig = {
  controlPort: 4190,
  targets,
  plan: {
    controlBaseUrl: 'http://127.0.0.1:4190',
    groups,
  },
};

fs.writeFileSync(outPath, JSON.stringify(fullConfig, null, 2));
console.log(`Wrote round-3 plan (${mode}): ${groups.length} groups, ${groups.reduce((n, g) => n + g.strokes.length, 0)} strokes -> ${outPath}`);
