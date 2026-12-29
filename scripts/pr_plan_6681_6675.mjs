#!/usr/bin/env node
/**
 * 3x 「结束」 -> 「撤销」 (< 2s each) WKWebView verification for PR #6681
 * (head a02c06776171294828dd089369f10dd6d490ac16).
 *
 * Uses `reuseCal: true` so calibration is instant (0ms), `fastTap: true` on 「结束」
 * (so XCUITest returns immediately without blocking 10s on toast enter animation),
 * and `fastTap: false` (native `app.coordinate.tap()`) on 「撤销」 with `waitTargetSec: 3.5`
 * so 「撤销」 is tapped right after the toast mounts (< 1.5s) using the app's own tap path.
 */
import fs from 'node:fs';

const outPath = process.argv[2] || 'plan.json';
const stamp = Date.now().toString(36);

const PORT_6681_VITE = 5175;
const PORT_6681_PROXY = 4195;
const PORT_6675_VITE = 5176;
const PORT_6675_PROXY = 4196;

function entryUrl(proxyPort, targetPath, token, lang = 'zh') {
  return `http://127.0.0.1:${proxyPort}/__entry?to=${encodeURIComponent(targetPath)}&token=${encodeURIComponent(token)}&lang=${lang}&clear=1`;
}

function endUndoCycle(surface, round) {
  const p = `t6681__${surface}__r${round}`;
  return [
    {
      caseId: `${p}_open`,
      version: 'pr6681',
      surface,
      label: `1b(r${round})-prep. open top_end_1`,
      selector: 'a[data-topic="top_end_1"]',
      part: 'right',
      dxPx: -110,
      dyPx: 0,
      pressDuration: 0.05,
      velocity: 'slow',
      holdDuration: 0.3,
      waitAfterSec: 0.3,
      captureDuring: false,
      captureAfter: false,
    },
    {
      caseId: `${p}_b1_end`,
      version: 'pr6681',
      surface,
      action: 'tap',
      fastTap: true,
      reuseCal: true,
      label: `1b(r${round})-1. tap 「结束」 -> row leaves, toast 「话题已结束」+撤销`,
      selector: '[data-flip-id="top_end_1"] [data-topic-swipe-action="end"]',
      inspectAfterSelector: 'a[data-topic="top_end_1"]',
      waitAfterSec: 0.1,
      captureAfter: false,
    },
    {
      caseId: `${p}_b2_undo`,
      version: 'pr6681',
      surface,
      action: 'tap',
      fastTap: false,
      reuseCal: true,
      waitTargetSec: 3.5,
      label: `1b(r${round})-2. tap 「撤销」 (<2s, app.tap) -> row restored back into list`,
      selector: 'button',
      textMatch: ['撤销', 'Undo'],
      waitSelector: 'a[data-topic="top_end_1"]',
      inspectAfterSelector: 'a[data-topic="top_end_1"]',
      waitAfterSec: 0.6,
      captureAfter: true,
    },
  ];
}

const tok = `t6681_wkwebview_3x_${stamp}`;
const groups = [
  {
    id: 't6681__wkwebview__3x_end_undo',
    version: 'pr6681',
    surface: 'wkwebview',
    token: tok,
    resetMock: true,
    url: entryUrl(PORT_6681_PROXY, `/projects?__probe=${encodeURIComponent(tok)}&__lang=zh&__clear=1&theme=light`, tok),
    readySelector: 'a[data-topic="top_end_1"]',
    setup: [],
    strokes: [
      ...endUndoCycle('wkwebview', 1),
      ...endUndoCycle('wkwebview', 2),
      ...endUndoCycle('wkwebview', 3),
    ],
  },
];

const fullConfig = {
  controlPort: 4190,
  targets: [
    { name: 'pr6681', vitePort: PORT_6681_VITE, proxyPort: PORT_6681_PROXY, mockMode: 'topic-swipe', lang: 'zh' },
    { name: 'pr6675', vitePort: PORT_6675_VITE, proxyPort: PORT_6675_PROXY, mockMode: 'none' },
  ],
  plan: {
    controlBaseUrl: 'http://127.0.0.1:4190',
    groups,
  },
};

fs.writeFileSync(outPath, JSON.stringify(fullConfig, null, 2));
console.log(`Wrote plan with ${groups.length} groups (${groups.reduce((n, g) => n + g.strokes.length, 0)} steps) to ${outPath}`);
