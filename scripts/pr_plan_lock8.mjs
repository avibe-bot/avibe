#!/usr/bin/env node
/**
 * Closing verification plan for PR #6789 with LOCK = 8 px (per UI lead sesj9ptdac2mk/19659):
 *
 * Modes (`process.argv[3]`):
 *  - `iphone`:
 *      1. Topics (`/projects`):
 *         - 30 deg slow(250) × 20, quick(900) × 5 (130 px)
 *         - 45 deg slow(250) × 20, quick(900) × 5 (175 px, lifts ~2 rows below)
 *         - Steep 60 deg × 5, 75 deg × 5 (130 px)
 *         - Resting taps: 7px left × 10, (-6, 5) × 5, 7px down × 5 -> chat opens
 *         - Open row: 7px left × 5 -> closes, NO chat opens
 *      2. Inbox (`/inbox`, tab 全部):
 *         - 45 deg slow(250) × 10 (260 px, lifts ~3.3 rows below)
 *         - 30 deg slow(250) × 5 (260 px, lifts ~2.4 rows below)
 *  - `ipad`:
 *      1. Native iPad sidebar (`/projects`):
 *         - 2 unbucketed warm-up strokes (not counted)
 *         - 45 deg × 5 (125 px, 3 slow + 2 quick)
 */
import fs from 'node:fs';

const outPath = process.argv[2] || 'plan.json';
const mode = process.argv[3] || 'iphone';
const stamp = Date.now().toString(36);

function entryUrl(proxyPort, targetPath, token, extra = '') {
  return `http://127.0.0.1:${proxyPort}/__entry?to=${encodeURIComponent(targetPath)}&token=${encodeURIComponent(token)}&lang=zh&clear=1${extra}`;
}

function buildTopicsGroup({ prefix, version, proxyPort }) {
  const ROW_IDS = ['top_end_2', 'top_fill_0', 'top_fill_1', 'top_fill_2'];
  const strokes = [];
  let seq = 0;
  const nextScroll = () => {
    seq += 1;
    return seq % 2 === 1 ? 180 : 184;
  };
  const nextTapScroll = () => {
    seq += 1;
    return seq % 2 === 1 ? 100 : 104;
  };

  const addAngle = ({ bucket, angleDeg, length, speedLabel, velocityPxPerSec, rowIdx, takeShot }) => {
    const rad = (angleDeg * Math.PI) / 180;
    const dxPx = Math.round(-length * Math.cos(rad) * 10) / 10;
    const dyPx = Math.round(length * Math.sin(rad) * 10) / 10;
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

  // 1. Topics 30° & 45°: slow 20 each, quick 5 each
  for (const [angleDeg, length] of [[30, 130], [45, 175]]) {
    for (const [speedLabel, vel, count] of [['slow250', 250, 20], ['quick900', 900, 5]]) {
      const bucket = `a${angleDeg}_${speedLabel}`;
      for (let i = 0; i < count; i += 1) {
        addAngle({ bucket, angleDeg, length, speedLabel, velocityPxPerSec: vel, rowIdx: i, takeShot: i === 0 });
      }
    }
  }

  // 2. Steep 60° & 75°, 5 each
  for (const angleDeg of [60, 75]) {
    const bucket = `a${angleDeg}_steep`;
    for (let i = 0; i < 5; i += 1) {
      const isQuick = i >= 3;
      addAngle({
        bucket,
        angleDeg,
        length: 130,
        speedLabel: isQuick ? 'quick900' : 'slow250',
        velocityPxPerSec: isQuick ? 900 : 250,
        rowIdx: i,
        takeShot: i === 0,
      });
    }
  }

  // 3. Taps on resting row: 7px left × 10, (-6, 5) × 5, 7px down × 5 -> chat opens
  for (const [dirName, dxPx, dyPx, count] of [
    ['rest_drift7_left', -7, 0, 10],
    ['rest_drift_m6_5', -6, 5, 5],
    ['rest_drift7_down', 0, 7, 5],
  ]) {
    for (let i = 0; i < count; i += 1) {
      strokes.push({
        caseId: `${prefix}__${dirName}__n${String(i + 1).padStart(2, '0')}`,
        bucket: `${prefix}_${dirName}`,
        version,
        surface: 'wkwebview',
        label: `${prefix} resting tap drift (${dxPx},${dyPx}) -> chat opens`,
        selector: 'a[data-topic="top_fill_1"]',
        part: 'center',
        scrollTopValue: nextTapScroll(),
        dxPx,
        dyPx,
        pressDuration: 0.02,
        velocityPxPerSec: 160,
        holdDuration: 0.0,
        waitAfterSec: 0.5,
        reuseCal: true,
        autoDismissDialog: true,
        autoBackOnChat: true,
        returnSelector: 'a[data-topic="top_fill_1"]',
        captureDuring: false,
        captureAfter: false,
      });
    }
  }

  // 4. Open row 7px left × 5 -> closes, NO chat opens
  for (let i = 0; i < 5; i += 1) {
    strokes.push({
      caseId: `${prefix}__open_drift7_left_prep__n0${i + 1}`,
      version,
      surface: 'wkwebview',
      label: `prep open top_fill_1 before open_drift7_left #${i + 1}`,
      selector: 'a[data-topic="top_fill_1"]',
      part: 'right',
      scrollTopValue: nextTapScroll(),
      dxPx: -115,
      dyPx: 0,
      pressDuration: 0.03,
      velocityPxPerSec: 300,
      holdDuration: 0.0,
      waitAfterSec: 0.35,
      reuseCal: true,
      autoDismissDialog: true,
      captureDuring: false,
      captureAfter: false,
    });
    strokes.push({
      caseId: `${prefix}__open_drift7_left__n0${i + 1}`,
      bucket: `${prefix}_open_drift7_left`,
      version,
      surface: 'wkwebview',
      label: `${prefix} open row 7px left -> closes, no chat`,
      selector: 'a[data-topic="top_fill_1"]',
      part: 'left',
      ensureInView: false,
      dxPx: -7,
      dyPx: 0,
      pressDuration: 0.02,
      velocityPxPerSec: 160,
      holdDuration: 0.0,
      waitAfterSec: 0.45,
      reuseCal: true,
      autoDismissDialog: true,
      autoBackOnChat: true,
      returnSelector: 'a[data-topic="top_fill_1"]',
      captureDuring: false,
      captureAfter: i === 0,
    });
  }

  const tok = `l8_${prefix}_${stamp}`;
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

function buildInboxGroup({ prefix, version, proxyPort }) {
  // 260 px -> lifts 2.4–3.3 rows below
  const LENGTH = 260;
  const ROW_IDS = ['ses-read-1', 'ses-read-2', 'ses-read-3', 'ses-read-4', 'ses-read-5'];
  const strokes = [];
  let seq = 0;
  const nextScroll = () => {
    seq += 1;
    return seq % 2 === 1 ? 60 : 64;
  };

  for (const [angleDeg, count] of [[45, 10], [30, 5]]) {
    const rad = (angleDeg * Math.PI) / 180;
    const dxPx = Math.round(-LENGTH * Math.cos(rad) * 10) / 10;
    const dyPx = Math.round(LENGTH * Math.sin(rad) * 10) / 10;
    const bucket = `${prefix}_a${angleDeg}_slow250`;
    for (let i = 0; i < count; i += 1) {
      const sid = ROW_IDS[i % ROW_IDS.length];
      strokes.push({
        caseId: `${prefix}__a${angleDeg}_slow250__n${String(i + 1).padStart(2, '0')}`,
        bucket,
        angleDeg,
        speedLabel: 'slow250',
        version,
        surface: 'wkwebview',
        label: `${prefix} ${angleDeg}deg slow250 (${dxPx},${dyPx}) on ${sid}`,
        selector: `[data-inbox-session-id="${sid}"]`,
        part: 'right',
        scrollTopValue: nextScroll(),
        dxPx,
        dyPx,
        pressDuration: 0.03,
        velocityPxPerSec: 250,
        holdDuration: 0.0,
        waitAfterSec: 0.45,
        reuseCal: strokes.length > 0,
        captureDuring: false,
        captureAfter: i === 0,
      });
    }
  }

  const tok = `l8_${prefix}_${stamp}`;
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

function buildIpadSidebarGroup({ prefix, version, proxyPort }) {
  const LENGTH = 125;
  const rad = (45 * Math.PI) / 180;
  const dxPx = Math.round(-LENGTH * Math.cos(rad) * 10) / 10;
  const dyPx = Math.round(LENGTH * Math.sin(rad) * 10) / 10;
  const ROW_IDS = ['top_end_1', 'top_end_2', 'top_fill_0', 'top_fill_1', 'top_fill_2'];
  const strokes = [];

  // 2 unbucketed warm-up strokes so the cold iPad simulator is awake and calibrated before the 5 counted strokes.
  for (let w = 1; w <= 2; w += 1) {
    strokes.push({
      caseId: `${prefix}__warmup_${w}`,
      version,
      surface: 'wkwebview',
      label: `warmup #${w} (not counted)`,
      selector: 'aside [data-topic="top_end_1"]',
      part: 'right',
      scrollTopValue: w === 1 ? 80 : 84,
      dxPx: -90,
      dyPx: 0,
      pressDuration: 0.03,
      velocityPxPerSec: 300,
      holdDuration: 0.0,
      waitAfterSec: 0.6,
      reuseCal: false,
      skipHitCheck: true,
      autoDismissDialog: true,
      captureDuring: false,
      captureAfter: false,
    });
  }

  // 5 counted 45 deg strokes (3 slow + 2 quick)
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
      label: `${prefix} 45deg ${isQuick ? 'quick900' : 'slow250'} (${dxPx},${dyPx}) on ${rowId}`,
      selector: `aside [data-topic="${rowId}"]`,
      part: 'right',
      scrollTopValue: i % 2 === 0 ? 80 : 84,
      dxPx,
      dyPx,
      pressDuration: 0.03,
      velocityPxPerSec: isQuick ? 900 : 250,
      holdDuration: 0.0,
      waitAfterSec: 0.45,
      reuseCal: true,
      autoDismissDialog: true,
      captureDuring: false,
      captureAfter: i === 0,
    });
  }

  const tok = `l8_${prefix}_${stamp}`;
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

if (mode === 'taps_only') {
  targets = [
    { name: 'l8_taps', vitePort: 5176, proxyPort: 4196, mockMode: 'topic-swipe', lang: 'zh' },
  ];
  // Build only the 25 drift-7 tap strokes (10x 7px left, 5x (-6,5), 5x 7px down, 5x open-row 7px left)
  const fullTopic = buildTopicsGroup({ prefix: 'l8_taps', version: 'l8_taps', proxyPort: 4196 });
  fullTopic.strokes = fullTopic.strokes.filter((s) => s.caseId.includes('drift'));
  if (fullTopic.strokes.length > 0) fullTopic.strokes[0].reuseCal = false;
  groups = [fullTopic];
} else if (mode === 'ipad') {
  targets = [
    { name: 'l8', vitePort: 5176, proxyPort: 4196, mockMode: 'topic-swipe', lang: 'zh' },
  ];
  groups = [
    buildIpadSidebarGroup({ prefix: 'l8_ipad_sidebar', version: 'l8', proxyPort: 4196 }),
  ];
} else {
  targets = [
    { name: 'l8_topics', vitePort: 5176, proxyPort: 4196, mockMode: 'topic-swipe', lang: 'zh' },
    { name: 'l8_inbox', vitePort: 5176, proxyPort: 4197, mockMode: 'inbox-mark-unread', lang: 'zh' },
  ];
  groups = [
    buildTopicsGroup({ prefix: 'l8_topics', version: 'l8_topics', proxyPort: 4196 }),
    buildInboxGroup({ prefix: 'l8_inbox', version: 'l8_inbox', proxyPort: 4197 }),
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
console.log(`Wrote LOCK=8 plan (${mode}): ${groups.length} groups, ${groups.reduce((n, g) => n + g.strokes.length, 0)} strokes -> ${outPath}`);
