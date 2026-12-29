#!/usr/bin/env node
/**
 * Swipe-angle AFTER measurement plan for PR #6789 with DECIDE = 5 px
 * (head bc9140394a705b8ec7cf7b965b94c4c48001c6bf).
 *
 * Modes (`process.argv[3]`):
 *  - `iphone` (default):
 *      1. Topic list (`after_5px`):
 *         - 80 strokes: 0, 15, 30, 45 deg left-down × slow(250) & quick(900) × 10 (130 px long)
 *         - 20 strokes: 60, 70, 80, 90 deg steep × 5 (130 px long)
 *         - 10 strokes: 3px-drift tap on row at rest (5 left + 5 down) -> chat opens
 *         - 10 strokes: 3px-drift tap on open row (5 left + 5 down) -> closes, NO chat opens
 *      2. Inbox (`after_5px_inbox`, tab 全部):
 *         - 5 at 30 deg + 5 at 45 deg (185 px) + 4 at 75 deg steep (130 px)
 *  - `ipad`:
 *      1. Native iPad sidebar (`after_5px_ipad_sidebar`):
 *         - 5 at 30 deg + 5 at 45 deg (110 px) + 4 at 75 deg steep (110 px)
 */
import fs from 'node:fs';

const outPath = process.argv[2] || 'plan.json';
const mode = process.argv[3] || 'iphone';
const stamp = Date.now().toString(36);

function entryUrl(proxyPort, targetPath, token, extra = '') {
  return `http://127.0.0.1:${proxyPort}/__entry?to=${encodeURIComponent(targetPath)}&token=${encodeURIComponent(token)}&lang=zh&clear=1${extra}`;
}

function buildTopicAngleGroup({ prefix, version, proxyPort }) {
  const LENGTH = 130;
  const ROW_IDS = ['top_end_2', 'top_fill_0', 'top_fill_1', 'top_fill_2'];
  const strokes = [];
  let seq = 0;

  const nextScroll = () => {
    seq += 1;
    return seq % 2 === 1 ? 180 : 184;
  };

  const addAngle = ({ bucket, angleDeg, speedLabel, velocityPxPerSec, rowIdx, takeShot }) => {
    const rad = (angleDeg * Math.PI) / 180;
    const dxPx = Math.round(-LENGTH * Math.cos(rad) * 10) / 10;
    const dyPx = Math.round(LENGTH * Math.sin(rad) * 10) / 10;
    const rowId = ROW_IDS[rowIdx % ROW_IDS.length];
    strokes.push({
      caseId: `${prefix}__${bucket}__n${String(rowIdx + 1).padStart(2, '0')}`,
      bucket: `${prefix}_${bucket}`,
      angleDeg,
      speedLabel,
      version,
      surface: 'wkwebview',
      label: `${prefix} ${angleDeg}deg ${speedLabel} (${dxPx},${dyPx}) on ${rowId}`,
      selector: `a[data-topic="${rowId}"]`,
      part: 'right',
      scrollTopValue: nextScroll(),
      dxPx,
      dyPx,
      pressDuration: 0.03,
      velocityPxPerSec,
      holdDuration: 0.0,
      waitAfterSec: 0.3,
      reuseCal: strokes.length > 0,
      autoDismissDialog: true,
      captureDuring: false,
      captureAfter: takeShot,
    });
  };

  // 1. 0, 15, 30, 45 deg left-down × slow(250) & quick(900) × 10 = 80 strokes
  for (const angleDeg of [0, 15, 30, 45]) {
    for (const [speedLabel, vel] of [['slow250', 250], ['quick900', 900]]) {
      const bucket = `a${String(angleDeg).padStart(2, '0')}_${speedLabel}`;
      for (let i = 0; i < 10; i += 1) {
        addAngle({ bucket, angleDeg, speedLabel, velocityPxPerSec: vel, rowIdx: i, takeShot: i === 0 });
      }
    }
  }

  // 2. 60..90 deg steep: 20 strokes (5 each at 60, 70, 80, 90)
  for (const angleDeg of [60, 70, 80, 90]) {
    const bucket = `a${angleDeg}_steep`;
    for (let i = 0; i < 5; i += 1) {
      const isQuick = i >= 3;
      addAngle({
        bucket,
        angleDeg,
        speedLabel: isQuick ? 'quick900' : 'slow250',
        velocityPxPerSec: isQuick ? 900 : 250,
        rowIdx: i,
        takeShot: i === 0,
      });
    }
  }

  // 3. Tap drifting 3 px left (5x) and 3 px down (5x) on a row AT REST -> chat must open
  for (const [dirName, dxPx, dyPx] of [['rest_drift3_left', -3, 0], ['rest_drift3_down', 0, 3]]) {
    for (let i = 0; i < 5; i += 1) {
      strokes.push({
        caseId: `${prefix}__${dirName}__n0${i + 1}`,
        bucket: `${prefix}_${dirName}`,
        version,
        surface: 'wkwebview',
        label: `${prefix} tap drift (${dxPx},${dyPx}) on resting row -> chat opens`,
        selector: 'a[data-topic="top_fill_0"]',
        part: 'center',
        scrollTopValue: nextScroll(),
        dxPx,
        dyPx,
        pressDuration: 0.02,
        velocityPxPerSec: 120,
        holdDuration: 0.0,
        waitAfterSec: 0.55,
        reuseCal: true,
        autoDismissDialog: true,
        autoBackOnChat: true,
        returnSelector: 'a[data-topic="top_fill_0"]',
        captureDuring: false,
        captureAfter: i === 0,
      });
    }
  }

  // 4. Tap drifting 3 px left (5x) and 3 px down (5x) on an OPEN row -> closes, NO chat opens
  for (const [dirName, dxPx, dyPx] of [['open_drift3_left', -3, 0], ['open_drift3_down', 0, 3]]) {
    for (let i = 0; i < 5; i += 1) {
      // Prep: open top_end_2 cleanly first (not counted in the drift bucket)
      strokes.push({
        caseId: `${prefix}__${dirName}_prep__n0${i + 1}`,
        version,
        surface: 'wkwebview',
        label: `prep open top_end_2 before ${dirName} #${i + 1}`,
        selector: 'a[data-topic="top_end_2"]',
        part: 'right',
        scrollTopValue: nextScroll(),
        dxPx: -115,
        dyPx: 0,
        pressDuration: 0.03,
        velocityPxPerSec: 300,
        holdDuration: 0.0,
        waitAfterSec: 0.3,
        reuseCal: true,
        autoDismissDialog: true,
        captureDuring: false,
        captureAfter: false,
      });
      // Actual 3px-drift tap on the open row itself (no scrollTop reset so it stays open!)
      strokes.push({
        caseId: `${prefix}__${dirName}__n0${i + 1}`,
        bucket: `${prefix}_${dirName}`,
        version,
        surface: 'wkwebview',
        label: `${prefix} tap drift (${dxPx},${dyPx}) on open row -> closes, no chat`,
        selector: 'a[data-topic="top_end_2"]',
        part: 'left',
        ensureInView: false,
        dxPx,
        dyPx,
        pressDuration: 0.02,
        velocityPxPerSec: 120,
        holdDuration: 0.0,
        waitAfterSec: 0.45,
        reuseCal: true,
        autoDismissDialog: true,
        autoBackOnChat: true,
        returnSelector: 'a[data-topic="top_end_2"]',
        captureDuring: false,
        captureAfter: i === 0,
      });
    }
  }

  const tok = `angle_${prefix}_${stamp}`;
  return {
    id: `${prefix}__wkwebview__topic_angles`,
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

function buildInboxAngleGroup({ prefix, version, proxyPort }) {
  const LENGTH = 185;
  const strokes = [];
  let seq = 0;
  const nextScroll = () => {
    seq += 1;
    return seq % 2 === 1 ? 180 : 184;
  };

  const targets30 = ['ses-read-4', 'ses-read-5', 'ses-read-6', 'ses-read-7', 'ses-read-8'];
  const targets45 = ['ses-unread-1', 'ses-unread-2', 'ses-unread-3', 'ses-unread-4', 'ses-unread-5'];

  for (const [angleDeg, list] of [[30, targets30], [45, targets45]]) {
    const rad = (angleDeg * Math.PI) / 180;
    const dxPx = Math.round(-LENGTH * Math.cos(rad) * 10) / 10;
    const dyPx = Math.round(LENGTH * Math.sin(rad) * 10) / 10;
    list.forEach((sid, i) => {
      const isQuick = i >= 3;
      strokes.push({
        caseId: `${prefix}__a${angleDeg}__n0${i + 1}`,
        bucket: `${prefix}_a${angleDeg}`,
        angleDeg,
        speedLabel: isQuick ? 'quick900' : 'slow250',
        version,
        surface: 'wkwebview',
        label: `${prefix} ${angleDeg}deg on ${sid}`,
        selector: `[data-inbox-session-id="${sid}"]`,
        part: 'right',
        ensureInView: true,
        dxPx,
        dyPx,
        pressDuration: 0.03,
        velocityPxPerSec: isQuick ? 900 : 250,
        holdDuration: 0.0,
        waitAfterSec: 0.45,
        reuseCal: strokes.length > 0,
        captureDuring: false,
        captureAfter: i === 0,
      });
    });
  }

  for (let i = 0; i < 4; i += 1) {
    const rad = (75 * Math.PI) / 180;
    const dxPx = Math.round(-130 * Math.cos(rad) * 10) / 10;
    const dyPx = Math.round(130 * Math.sin(rad) * 10) / 10;
    strokes.push({
      caseId: `${prefix}__a75_steep__n0${i + 1}`,
      bucket: `${prefix}_a75_steep`,
      angleDeg: 75,
      speedLabel: i >= 2 ? 'quick900' : 'slow250',
      version,
      surface: 'wkwebview',
      label: `${prefix} 75deg steep on ses-read-9`,
      selector: '[data-inbox-session-id="ses-read-9"]',
      part: 'right',
      scrollTopValue: nextScroll(),
      dxPx,
      dyPx,
      pressDuration: 0.03,
      velocityPxPerSec: i >= 2 ? 900 : 250,
      holdDuration: 0.0,
      waitAfterSec: 0.35,
      reuseCal: true,
      captureDuring: false,
      captureAfter: false,
    });
  }

  const tok = `angle_${prefix}_${stamp}`;
  return {
    id: `${prefix}__wkwebview__inbox_angles`,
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

function buildIpadSidebarGroup({ prefix, version, proxyPort }) {
  const LENGTH = 110;
  const ROW_IDS = ['top_end_1', 'top_end_2', 'top_fill_0', 'top_fill_1', 'top_fill_2'];
  const strokes = [];
  let seq = 0;
  const nextScroll = () => {
    seq += 1;
    return seq % 2 === 1 ? 80 : 84;
  };

  for (const angleDeg of [30, 45]) {
    const rad = (angleDeg * Math.PI) / 180;
    const dxPx = Math.round(-LENGTH * Math.cos(rad) * 10) / 10;
    const dyPx = Math.round(LENGTH * Math.sin(rad) * 10) / 10;
    for (let i = 0; i < 5; i += 1) {
      const isQuick = i >= 3;
      const rowId = ROW_IDS[i % ROW_IDS.length];
      strokes.push({
        caseId: `${prefix}__a${angleDeg}__n0${i + 1}`,
        bucket: `${prefix}_a${angleDeg}`,
        angleDeg,
        speedLabel: isQuick ? 'quick900' : 'slow250',
        version,
        surface: 'wkwebview',
        label: `${prefix} ${angleDeg}deg (${dxPx},${dyPx}) on ${rowId}`,
        selector: `aside [data-topic="${rowId}"]`,
        part: 'right',
        scrollTopValue: nextScroll(),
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
  }

  for (let i = 0; i < 4; i += 1) {
    const rad = (75 * Math.PI) / 180;
    const dxPx = Math.round(-110 * Math.cos(rad) * 10) / 10;
    const dyPx = Math.round(110 * Math.sin(rad) * 10) / 10;
    strokes.push({
      caseId: `${prefix}__a75_steep__n0${i + 1}`,
      bucket: `${prefix}_a75_steep`,
      angleDeg: 75,
      speedLabel: i >= 2 ? 'quick900' : 'slow250',
      version,
      surface: 'wkwebview',
      label: `${prefix} 75deg steep on top_fill_0`,
      selector: 'aside [data-topic="top_fill_0"]',
      part: 'right',
      scrollTopValue: nextScroll(),
      dxPx,
      dyPx,
      pressDuration: 0.03,
      velocityPxPerSec: i >= 2 ? 900 : 250,
      holdDuration: 0.0,
      waitAfterSec: 0.35,
      reuseCal: true,
      autoDismissDialog: true,
      captureDuring: false,
      captureAfter: i === 0,
    });
  }

  const tok = `angle_${prefix}_${stamp}`;
  return {
    id: `${prefix}__wkwebview__ipad_sidebar`,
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
    { name: 'after', vitePort: 5176, proxyPort: 4196, mockMode: 'topic-swipe', lang: 'zh' },
  ];
  groups = [
    buildIpadSidebarGroup({ prefix: 'after_5px_ipad_sidebar', version: 'after', proxyPort: 4196 }),
  ];
} else {
  targets = [
    { name: 'after', vitePort: 5176, proxyPort: 4196, mockMode: 'topic-swipe', lang: 'zh' },
    { name: 'after_inbox', vitePort: 5176, proxyPort: 4197, mockMode: 'inbox-mark-unread', lang: 'zh' },
  ];
  groups = [
    buildTopicAngleGroup({ prefix: 'after_5px', version: 'after', proxyPort: 4196 }),
    buildInboxAngleGroup({ prefix: 'after_5px_inbox', version: 'after_inbox', proxyPort: 4197 }),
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
console.log(`Wrote 5px angle plan (${mode}): ${groups.length} groups, ${groups.reduce((n, g) => n + g.strokes.length, 0)} strokes -> ${outPath}`);
