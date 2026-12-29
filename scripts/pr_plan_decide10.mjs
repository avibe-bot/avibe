#!/usr/bin/env node
/**
 * Decisive combined plan for PR #6789 with DECIDE = 10 px (per UI lead sesj9ptdac2mk/19368):
 *
 * Modes (`process.argv[3]`):
 *  - `iphone`:
 *      1. Topics (`/projects`):
 *         - 15 deg slow(250) × 10 (130 px)
 *         - 30 deg slow(250) × 10, quick(900) × 10 (130 px)
 *         - 45 deg slow(250) × 10, quick(900) × 10 (175 px, lifts ~2 rows below)
 *         - Steep 60 deg × 5, 75 deg × 5 (130 px)
 *         - Resting-row drift taps: 7px left × 10, 7px down × 5, (-6, 5) × 5 -> chat opens
 *         - Open-row drift taps: 7px left × 5 -> closes, NO chat opens
 *         - Same row swiped twice (top_fill_0, 45 deg cross-row × 2)
 *      2. Inbox (`/inbox`, tab 全部):
 *         - 30 deg slow(250) × 5, quick(900) × 5 (260 px, lifts ~2.4 rows below)
 *         - 45 deg slow(250) × 5, quick(900) × 5 (260 px, lifts ~3.3 rows below)
 *         - Steep 75 deg × 5 (130 px)
 *         - Same row swiped twice (ses-read-7, 45 deg cross-row × 2: read -> unread -> read)
 *  - `ipad`:
 *      1. Native iPad sidebar (`/projects`):
 *         - 45 deg × 5 (125 px, lifts ~2 rows below)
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

  // 1. 15 deg slow × 10; 30 deg slow × 10 + quick × 10; 45 deg slow × 10 + quick × 10
  for (let i = 0; i < 10; i += 1) {
    addAngle({ bucket: 'a15_slow250', angleDeg: 15, length: 130, speedLabel: 'slow250', velocityPxPerSec: 250, rowIdx: i, takeShot: i === 0 });
  }
  for (const [angleDeg, length] of [[30, 130], [45, 175]]) {
    for (const [speedLabel, vel] of [['slow250', 250], ['quick900', 900]]) {
      const bucket = `a${angleDeg}_${speedLabel}`;
      for (let i = 0; i < 10; i += 1) {
        addAngle({ bucket, angleDeg, length, speedLabel, velocityPxPerSec: vel, rowIdx: i, takeShot: i === 0 });
      }
    }
  }

  // 2. Steep 60 deg × 5 and 75 deg × 5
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

  // 3. Taps on resting row: 7px left × 10, 7px down × 5, (-6, 5) × 5 -> chat opens
  for (const [dirName, dxPx, dyPx, count] of [
    ['rest_drift7_left', -7, 0, 10],
    ['rest_drift7_down', 0, 7, 5],
    ['rest_drift_m6_5', -6, 5, 5],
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

  // 5. Same topic row swiped twice in a row (top_fill_0, 45 deg cross-row)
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
      dxPx: -123.7,
      dyPx: 123.7,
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

  const tok = `d10_${prefix}_${stamp}`;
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
  // 260 px at 30 deg => dy=+130 (~2.4 rows below); at 45 deg => dy=+184 (~3.3 rows below)!
  const LENGTH = 260;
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
      for (let i = 0; i < 5; i += 1) {
        const sid = ROW_IDS[i % ROW_IDS.length];
        strokes.push({
          caseId: `${prefix}__a${angleDeg}_${speedLabel}__n0${i + 1}`,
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

  // Same row swiped twice in a row (ses-read-7: read -> unread -> read, 45 deg cross-row)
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
      waitAfterSec: 0.5,
      reuseCal: true,
      captureDuring: false,
      captureAfter: true,
    });
  }

  const tok = `d10_${prefix}_${stamp}`;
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

  const tok = `d10_${prefix}_${stamp}`;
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
    { name: 'd10', vitePort: 5176, proxyPort: 4196, mockMode: 'topic-swipe', lang: 'zh' },
  ];
  groups = [
    buildIpadSidebarGroup({ prefix: 'd10_ipad_sidebar', version: 'd10', proxyPort: 4196 }),
  ];
} else {
  targets = [
    { name: 'd10_topics', vitePort: 5176, proxyPort: 4196, mockMode: 'topic-swipe', lang: 'zh' },
    { name: 'd10_inbox', vitePort: 5176, proxyPort: 4197, mockMode: 'inbox-mark-unread', lang: 'zh' },
  ];
  groups = [
    buildTopicsGroup({ prefix: 'd10_topics', version: 'd10_topics', proxyPort: 4196 }),
    buildInboxGroup({ prefix: 'd10_inbox', version: 'd10_inbox', proxyPort: 4197 }),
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
console.log(`Wrote DECIDE=10 plan (${mode}): ${groups.length} groups, ${groups.reduce((n, g) => n + g.strokes.length, 0)} strokes -> ${outPath}`);
