#!/usr/bin/env node
/**
 * Real-finger iPhone simulator verification plan for SelectionQuoteToolbar lift-only appearance
 * per UI lead sesj9ptdac2mk/28584 (STAGED — run only once UI lead sends the target PR head SHA):
 *
 *  (1) Long press (0.85 s), drag ~90 px across 2 lines (60 px/s), rest 1.05 s with finger down, LIFT
 *      - 5 trials (3 English on m_en + 2 Chinese on m_zh), on real /chat/top_walk_1
 *      - Measures: was toolbar hidden through press + drag + 1.05 s rest, and ms after physical lift to appear
 *  (2) Slow END-handle drag at 25, 40, and 80 px/s over Chinese (m_zh) and English (m_en)
 *      - 3 trials per (language x speed) = 18 handle drags across ~96 px (~3 wrapped lines)
 *      - Measures: proof that start stayed fixed & end moved, longest silence (ms) between consecutive
 *        selectionchange events during each drag, whether toolbar appeared before lift, and ms after lift
 */
import fs from 'node:fs';

const outPath = process.argv[2] || 'plan.json';
const surfacesArg = process.argv[3] || 'wkwebview'; // 'wkwebview' or 'wkwebview,safari'
const surfaces = surfacesArg.split(',').map((s) => s.trim()).filter(Boolean);
const stamp = Date.now().toString(36);

function entryUrl(proxyPort, targetPath, token) {
  return `http://127.0.0.1:${proxyPort}/__entry?to=${encodeURIComponent(targetPath)}&token=${encodeURIComponent(token)}&lang=zh&clear=1`;
}

const msgSel = (id) => `[data-message-id="${id}"] [data-message-bubble]`;

function clearSelTap(prefix, surface) {
  return {
    action: 'tapPoint',
    caseId: `${prefix}__clear_sel`,
    bucket: '',
    version: 'target',
    surface,
    label: 'clear selection on right margin',
    domX: 388,
    domY: 160,
    reuseCal: true,
    waitAfterSec: 0.45,
    captureAfter: false,
  };
}

function makeStrokes(surface) {
  const strokes = [];

  // Warmup tap on right margin (calibrates viewport without opening message bar)
  strokes.push({
    action: 'tapPoint',
    caseId: `lift_${surface}__warmup`,
    bucket: '',
    version: 'target',
    surface,
    label: 'calibrate viewport on right margin',
    domX: 388,
    domY: 160,
    reuseCal: false,
    waitAfterSec: 0.4,
    captureAfter: false,
  });

  // (1) Long press -> drag 2 lines -> rest 1.05 s with finger down -> LIFT (5 trials: 3 EN + 2 ZH)
  const part1Cases = [
    { lang: 'zh', msgId: 'm_zh', part: 'wordLine1', dxPx: 40, dyPx: 75 },
    { lang: 'zh', msgId: 'm_zh', part: 'wordLine2', dxPx: 30, dyPx: 75 },
    { lang: 'en', msgId: 'm_en', part: 'wordLine1', dxPx: 40, dyPx: 75 },
    { lang: 'en', msgId: 'm_en', part: 'wordLine2', dxPx: 30, dyPx: 75 },
    { lang: 'en', msgId: 'm_en', part: 'wordLine1', dxPx: 50, dyPx: 80 },
  ];
  part1Cases.forEach((c, i) => {
    const cid = `p1_drag_rest_${c.lang}__n0${i + 1}`;
    strokes.push({
      caseId: cid,
      bucket: `p1_drag_rest_${c.lang}`,
      version: 'target',
      surface,
      label: `(1) ${c.lang} long-press 0.85s -> drag 2 lines -> rest 1.05s -> lift`,
      selector: msgSel(c.msgId),
      part: c.part,
      ensureInView: false,
      pressDuration: 0.85,
      dxPx: c.dxPx,
      dyPx: c.dyPx,
      velocityPxPerSec: 60,
      holdDuration: 1.05,
      waitAfterSec: 0.9,
      reuseCal: true,
      skipHitCheck: true,
      captureDuring: i === 0 || i === 2, // screenshot DURING the 1.05 s rest while finger is still down!
      captureAfter: i === 0 || i === 2,
    });
    strokes.push(clearSelTap(cid, surface));
  });

  // (2) Slow END-handle drags at 25, 40, 80 px/s over Chinese (m_zh) and English (m_en), 3 trials each
  for (const lang of ['zh', 'en']) {
    const msgId = lang === 'zh' ? 'm_zh' : 'm_en';
    for (const speed of [25, 40, 80]) {
      const bucket = `p2_handle_${lang}_${speed}pxs`;
      for (let i = 0; i < 3; i += 1) {
        const cid = `${bucket}__n0${i + 1}`;
        // Step A: long-press a word on line 1 so a standing selection with blue handles exists
        strokes.push({
          action: 'longPress',
          holdDuration: 0.95,
          caseId: `${cid}__seed`,
          bucket: `${bucket}_seed`,
          version: 'target',
          surface,
          label: `seed selection on ${msgId} wordLine1`,
          selector: msgSel(msgId),
          part: 'wordLine1',
          ensureInView: false,
          reuseCal: true,
          waitAfterSec: 0.65,
          captureAfter: i === 0 && speed === 25,
        });
        // Step B: grab the blue END handle (endHandleDom) and drag slowly across ~96 px (~3 lines)
        strokes.push({
          caseId: cid,
          bucket,
          speedLabel: `${speed}pxs`,
          version: 'target',
          surface,
          label: `(2) ${lang} end-handle drag @ ${speed} px/s across ~96px`,
          selector: msgSel(msgId),
          startFromSelectionEndHandle: true,
          handleOffsetX: 0,
          handleOffsetY: 0, // endHandleDom already places y at lastRect.bottom + 7
          ensureInView: false,
          pressDuration: 0.05,
          dxPx: 25,
          dyPx: 92,
          velocityPxPerSec: speed,
          holdDuration: 0.0,
          waitAfterSec: 0.9,
          reuseCal: true,
          skipHitCheck: true, // handle touch may be consumed by UIKit before DOM hit check
          captureDuring: i === 0,
          captureAfter: i === 0,
        });
        strokes.push(clearSelTap(cid, surface));
      }
    }
  }

  return strokes;
}

const groups = surfaces.map((surface) => {
  const tok = `sellift_${surface}_${stamp}`;
  return {
    id: `selection_lift__${surface}`,
    version: 'target',
    surface,
    orientation: 'portrait',
    token: tok,
    resetMock: true,
    url: entryUrl(4196, `/chat/top_walk_1?__probe=${encodeURIComponent(tok)}&__lang=zh&__clear=1&theme=light`, tok),
    readySelector: msgSel('m_en'),
    setup: [],
    strokes: makeStrokes(surface),
  };
});

const fullConfig = {
  controlPort: 4190,
  targets: [
    { name: 'target', vitePort: 5176, proxyPort: 4196, mockMode: 'chat-selection-lift', lang: 'zh' },
  ],
  plan: {
    controlBaseUrl: 'http://127.0.0.1:4190',
    groups,
  },
};

fs.writeFileSync(outPath, JSON.stringify(fullConfig, null, 2));
console.log(`Wrote selection-lift plan (${surfaces.join('+')}): ${groups.map((g) => `${g.surface}=${g.strokes.length}`).join(', ')} steps -> ${outPath}`);
