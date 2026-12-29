#!/usr/bin/env node
/**
 * Short comparison plan (per UI lead sesj9ptdac2mk/18836 & 18744):
 *  1. 7 px drift taps on a row AT REST (5x left + 5x down) on BOTH:
 *     - BEFORE (rc34, e918307c3df531897bbcf98cf3bcbf57b73d9e19)
 *     - AFTER (PR #6789, bc9140394a705b8ec7cf7b965b94c4c48001c6bf)
 *     Measures whether iOS still synthesizes `click` (chat opens) between DECIDE=5 and LOCK=10!
 *  2. Clean 3 px drift taps on an OPEN row (5x left + 5x down) on AFTER (bc9140394a),
 *     using top_fill_1 centered at y~280 (far from the y>=60 clamp) so drift is exact 3 px.
 */
import fs from 'node:fs';

const outPath = process.argv[2] || 'plan.json';
const stamp = Date.now().toString(36);

function entryUrl(proxyPort, targetPath, token) {
  return `http://127.0.0.1:${proxyPort}/__entry?to=${encodeURIComponent(targetPath)}&token=${encodeURIComponent(token)}&lang=zh&clear=1`;
}

function buildDriftGroup({ prefix, version, proxyPort, includeOpen3 }) {
  const strokes = [];
  let seq = 0;
  const nextScroll = () => {
    seq += 1;
    return seq % 2 === 1 ? 100 : 104;
  };

  // 1. 7 px drift taps on row AT REST (top_fill_1 sits at y~330 when scrollTop=100, far from any clamp!)
  for (const [dirName, dxPx, dyPx] of [['rest_drift7_left', -7, 0], ['rest_drift7_down', 0, 7]]) {
    for (let i = 0; i < 5; i += 1) {
      strokes.push({
        caseId: `${prefix}__${dirName}__n0${i + 1}`,
        bucket: `${prefix}_${dirName}`,
        version,
        surface: 'wkwebview',
        label: `${prefix} tap drift (${dxPx},${dyPx}) on resting row`,
        selector: 'a[data-topic="top_fill_1"]',
        part: 'center',
        scrollTopValue: nextScroll(),
        dxPx,
        dyPx,
        pressDuration: 0.02,
        velocityPxPerSec: 160,
        holdDuration: 0.0,
        waitAfterSec: 0.55,
        reuseCal: strokes.length > 0,
        autoDismissDialog: true,
        autoBackOnChat: true,
        returnSelector: 'a[data-topic="top_fill_1"]',
        captureDuring: false,
        captureAfter: i === 0,
      });
    }
  }

  // 2. Clean 3 px drift taps on OPEN row (top_fill_1 sits at y~330, far from y>=60 clamp!)
  if (includeOpen3) {
    for (const [dirName, dxPx, dyPx] of [['open_drift3_left', -3, 0], ['open_drift3_down', 0, 3]]) {
      for (let i = 0; i < 5; i += 1) {
        strokes.push({
          caseId: `${prefix}__${dirName}_prep__n0${i + 1}`,
          version,
          surface: 'wkwebview',
          label: `prep open top_fill_1 before ${dirName} #${i + 1}`,
          selector: 'a[data-topic="top_fill_1"]',
          part: 'right',
          scrollTopValue: nextScroll(),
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
          caseId: `${prefix}__${dirName}__n0${i + 1}`,
          bucket: `${prefix}_${dirName}`,
          version,
          surface: 'wkwebview',
          label: `${prefix} clean 3px drift (${dxPx},${dyPx}) on open top_fill_1 -> closes, no chat`,
          selector: 'a[data-topic="top_fill_1"]',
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
          returnSelector: 'a[data-topic="top_fill_1"]',
          captureDuring: false,
          captureAfter: i === 0,
        });
      }
    }
  }

  const tok = `drift7_${prefix}_${stamp}`;
  return {
    id: `${prefix}__wkwebview__drift7`,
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

const fullConfig = {
  controlPort: 4190,
  targets: [
    { name: 'before', vitePort: 5175, proxyPort: 4195, mockMode: 'topic-swipe', lang: 'zh' },
    { name: 'after', vitePort: 5176, proxyPort: 4196, mockMode: 'topic-swipe', lang: 'zh' },
  ],
  plan: {
    controlBaseUrl: 'http://127.0.0.1:4190',
    groups: [
      buildDriftGroup({ prefix: 'before_rc34', version: 'before', proxyPort: 4195, includeOpen3: false }),
      buildDriftGroup({ prefix: 'after_5px', version: 'after', proxyPort: 4196, includeOpen3: true }),
    ],
  },
};

fs.writeFileSync(outPath, JSON.stringify(fullConfig, null, 2));
console.log(`Wrote drift7 plan: ${fullConfig.plan.groups.reduce((n, g) => n + g.strokes.length, 0)} strokes -> ${outPath}`);
