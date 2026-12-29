#!/usr/bin/env node
/**
 * Left-edge Back reach & two-sided topic-row swipe plan (per UI lead sesj9ptdac2mk/20521).
 *
 * Modes (`process.argv[3]`):
 *  - `baseline` (default, runs on origin/master):
 *      1. Pulls to the right, level (`dy=0`, `dx=+160 px`), starting at screen
 *         x = 2, 6, 10, 14, 18, 22, 26, 32, 40, 60 px, 5 each (3 slow 250 + 2 quick 900) = 50 strokes
 *      2. Pulls to the right at 30 deg down (`160 px`: `dx=+138.6, dy=+80`), starting at screen
 *         x = 10, 20, 30 px, 3 each (2 slow 250 + 1 quick 900) = 9 strokes
 *      Tests with the real iOS App's Back gesture (`allowsBackForwardNavigationGestures = true`
 *      with right-edge forward disabled per #6719) and `/__entry` behind `/projects` in history.
 */
import fs from 'node:fs';

const outPath = process.argv[2] || 'plan.json';
const mode = process.argv[3] || 'baseline';
const prefix = process.argv[4] || (mode === 'baseline' ? 'master_back' : 'twoside');
const stamp = Date.now().toString(36);

function entryUrl(proxyPort, targetPath, token) {
  return `http://127.0.0.1:${proxyPort}/__entry?to=${encodeURIComponent(targetPath)}&token=${encodeURIComponent(token)}&lang=zh&clear=1&manual=1`;
}

const strokes = [];
let seq = 0;
const nextScroll = () => {
  seq += 1;
  return seq % 2 === 1 ? 180 : 184;
};

const ROW_IDS = ['top_end_1', 'top_end_2', 'top_chat_1', 'top_fill_0'];

// 1. Level pulls to the right (dx=+240px > 55% of 402pt iPhone width so slow Back commits too):
//    starting at screen x = 2, 6, 10, 14, 18, 22, 26, 32, 40, 60 px (5 each: 3 slow 250, 2 quick 900)
for (const screenX of [2, 6, 10, 14, 18, 22, 26, 32, 40, 60]) {
  const bucket = `${prefix}_x${String(screenX).padStart(2, '0')}_level`;
  for (let i = 0; i < 5; i += 1) {
    const isQuick = i >= 3;
    const rowId = ROW_IDS[i % ROW_IDS.length];
    strokes.push({
      caseId: `${bucket}__n0${i + 1}`,
      bucket,
      angleDeg: 0,
      speedLabel: isQuick ? 'quick900' : 'slow250',
      version: 'target',
      surface: 'wkwebview',
      label: `x=${screenX}px level right ${isQuick ? 'quick900' : 'slow250'} on ${rowId}`,
      selector: `a[data-topic="${rowId}"]`,
      part: 'left',
      startScreenXPx: screenX,
      scrollTopValue: nextScroll(),
      dxPx: 240,
      dyPx: 0,
      pressDuration: 0.03,
      velocityPxPerSec: isQuick ? 900 : 250,
      holdDuration: 0.0,
      waitAfterSec: 0.65,
      reuseCal: strokes.length > 0,
      autoDismissDialog: true,
      captureDuring: false,
      captureAfter: i === 0,
    });
  }
}

// 2. 30 deg down pulls to the right (240 px long: dx=+207.8, dy=+120), starting at screen x = 10, 20, 30 px (3 each: 2 slow, 1 quick)
{
  const rad = (30 * Math.PI) / 180;
  const dx30 = Math.round(240 * Math.cos(rad) * 10) / 10;
  const dy30 = Math.round(240 * Math.sin(rad) * 10) / 10;
  for (const screenX of [10, 20, 30]) {
    const bucket = `${prefix}_x${String(screenX).padStart(2, '0')}_30deg`;
    for (let i = 0; i < 3; i += 1) {
      const isQuick = i >= 2;
      const rowId = ROW_IDS[i % ROW_IDS.length];
      strokes.push({
        caseId: `${bucket}__n0${i + 1}`,
        bucket,
        angleDeg: 30,
        speedLabel: isQuick ? 'quick900' : 'slow250',
        version: 'target',
        surface: 'wkwebview',
        label: `x=${screenX}px 30deg right-down ${isQuick ? 'quick900' : 'slow250'} on ${rowId}`,
        selector: `a[data-topic="${rowId}"]`,
        part: 'left',
        startScreenXPx: screenX,
        scrollTopValue: nextScroll(),
        dxPx: dx30,
        dyPx: dy30,
        pressDuration: 0.03,
        velocityPxPerSec: isQuick ? 900 : 250,
        holdDuration: 0.0,
        waitAfterSec: 0.65,
        reuseCal: true,
        autoDismissDialog: true,
        captureDuring: false,
        captureAfter: i === 0,
      });
    }
  }
}

const tok = `backedge_${prefix}_${stamp}`;
const fullConfig = {
  controlPort: 4190,
  targets: [
    { name: 'target', vitePort: 5176, proxyPort: 4196, mockMode: 'topic-swipe', lang: 'zh' },
  ],
  plan: {
    controlBaseUrl: 'http://127.0.0.1:4190',
    groups: [
      {
        id: `${prefix}__wkwebview__back_edge`,
        version: 'target',
        surface: 'wkwebview',
        orientation: 'portrait',
        manualEntry: true,
        token: tok,
        resetMock: true,
        url: entryUrl(4196, `/projects?__probe=${encodeURIComponent(tok)}&__lang=zh&__clear=1&theme=light`, tok),
        readySelector: 'a[data-topic="top_fill_0"]',
        setup: [],
        strokes,
      },
    ],
  },
};

fs.writeFileSync(outPath, JSON.stringify(fullConfig, null, 2));
console.log(`Wrote back-edge plan (${mode}/${prefix}): ${strokes.length} strokes -> ${outPath}`);
