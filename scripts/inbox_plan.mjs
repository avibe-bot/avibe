#!/usr/bin/env node
/**
 * Builds the parameterized finger-test plan JSON for the Inbox swipe investigation:
 *  - Baseline finger proof on v3.2.14 (Safari + WKWebView, tab 未读)
 *  - Investigation matrix on gh-v3.2.15rc30 & origin/master
 *    (Safari + WKWebView × tabs 未读 and 全部)
 *
 * Reusable for future swipe specs (e.g. feat/topic-row-swipe) by supplying a
 * different plan JSON with custom `page`, `selector`, and `strokes`.
 */
import fs from 'node:fs';

const outPath = process.argv[2] || 'plan.json';
const runStamp = Date.now().toString(36);

const versions = [
  { name: 'v3.2.14', vitePort: 5174, proxyPort: 4194, baselineOnly: true },
  { name: 'rc30', vitePort: 5175, proxyPort: 4195, baselineOnly: false },
  { name: 'master', vitePort: 5176, proxyPort: 4196, baselineOnly: false },
];

const surfaces = ['wkwebview', 'safari'];

function makeUrl(proxyPort, token) {
  const target = `/e2e/inbox-return/fixture.html?__probe=${encodeURIComponent(token)}&__lang=zh&__clear=1#/inbox`;
  // Route through /__entry so both WKWebView (allowsBackForwardNavigationGestures=true)
  // and Mobile Safari hold a genuine same-origin back-history item.
  return `http://127.0.0.1:${proxyPort}/__entry?to=${encodeURIComponent(target)}&token=${encodeURIComponent(token)}&lang=zh&clear=1`;
}

function unreadStrokes(version, surface) {
  const prefix = `${version}__${surface}__unread`;
  return [
    {
      caseId: `${prefix}__1a_left`,
      version,
      surface,
      tab: 'unread',
      label: '1a. unread left (>1/3)',
      selector: '[data-inbox-session-id="session-2"]',
      part: 'right',
      dxFrac: -0.45,
      dyPx: 0,
      pressDuration: 0.05,
      velocity: 'slow',
      holdDuration: 1.5,
      captureDuring: true,
      captureAfter: true,
    },
    {
      caseId: `${prefix}__1b_right`,
      version,
      surface,
      tab: 'unread',
      label: '1b. unread right (>1/3)',
      selector: '[data-inbox-session-id="session-3"]',
      part: 'left',
      dxFrac: 0.45,
      dyPx: 0,
      pressDuration: 0.05,
      velocity: 'slow',
      holdDuration: 1.5,
      captureDuring: true,
      captureAfter: true,
    },
    {
      caseId: `${prefix}__2_short`,
      version,
      surface,
      tab: 'unread',
      label: '2. unread short pull (~16%)',
      selector: '[data-inbox-session-id="session-4"]',
      part: 'left',
      dxFrac: 0.17,
      dyPx: 0,
      pressDuration: 0.05,
      velocity: 'slow',
      holdDuration: 1.5,
      captureDuring: true,
      captureAfter: true,
    },
    {
      caseId: `${prefix}__4a_title`,
      version,
      surface,
      tab: 'unread',
      label: '4a. unread start on title link (>1/3)',
      selector: '[data-inbox-session-id="session-5"]',
      part: 'title',
      dxFrac: 0.45,
      dyPx: 0,
      pressDuration: 0.05,
      velocity: 'slow',
      holdDuration: 1.5,
      captureDuring: true,
      captureAfter: true,
    },
    {
      caseId: `${prefix}__4b_empty`,
      version,
      surface,
      tab: 'unread',
      label: '4b. unread start on empty space (>1/3)',
      selector: '[data-inbox-session-id="session-6"]',
      part: 'empty',
      dxFrac: 0.45,
      dyPx: 0,
      pressDuration: 0.05,
      velocity: 'slow',
      holdDuration: 1.5,
      captureDuring: true,
      captureAfter: true,
    },
    {
      caseId: `${prefix}__5_scroll`,
      version,
      surface,
      tab: 'unread',
      label: '5. vertical scroll with drift',
      selector: '[data-inbox-session-id="session-4"]',
      part: 'center',
      resetScrollTop: true,
      dxPx: 22,
      dyPx: -260,
      pressDuration: 0.05,
      velocity: 'slow',
      holdDuration: 0.25,
      captureDuring: false,
      captureAfter: true,
    },
  ];
}

function allTabStrokes(version, surface) {
  const prefix = `${version}__${surface}__all`;
  return [
    {
      caseId: `${prefix}__1a_left`,
      version,
      surface,
      tab: 'all',
      label: '1a. unread left (>1/3)',
      selector: '[data-inbox-session-id="session-2"]',
      part: 'right',
      dxFrac: -0.45,
      dyPx: 0,
      pressDuration: 0.05,
      velocity: 'slow',
      holdDuration: 1.5,
      captureDuring: true,
      captureAfter: true,
    },
    {
      caseId: `${prefix}__1b_right`,
      version,
      surface,
      tab: 'all',
      label: '1b. unread right (>1/3)',
      selector: '[data-inbox-session-id="session-3"]',
      part: 'left',
      dxFrac: 0.45,
      dyPx: 0,
      pressDuration: 0.05,
      velocity: 'slow',
      holdDuration: 1.5,
      captureDuring: true,
      captureAfter: true,
    },
    {
      caseId: `${prefix}__2_short`,
      version,
      surface,
      tab: 'all',
      label: '2. unread short pull (~16%)',
      selector: '[data-inbox-session-id="session-4"]',
      part: 'left',
      dxFrac: 0.17,
      dyPx: 0,
      pressDuration: 0.05,
      velocity: 'slow',
      holdDuration: 1.5,
      captureDuring: true,
      captureAfter: true,
    },
    {
      caseId: `${prefix}__3_read_left`,
      version,
      surface,
      tab: 'all',
      label: '3. read row left (>1/3)',
      selector: '[data-inbox-session-id="session-1"]',
      part: 'right',
      dxFrac: -0.45,
      dyPx: 0,
      pressDuration: 0.05,
      velocity: 'slow',
      holdDuration: 1.3,
      captureDuring: true,
      captureAfter: true,
    },
    {
      caseId: `${prefix}__4a_title`,
      version,
      surface,
      tab: 'all',
      label: '4a. unread start on title link (>1/3)',
      selector: '[data-inbox-session-id="session-5"]',
      part: 'title',
      dxFrac: 0.45,
      dyPx: 0,
      pressDuration: 0.05,
      velocity: 'slow',
      holdDuration: 1.5,
      captureDuring: true,
      captureAfter: true,
    },
    {
      caseId: `${prefix}__4b_empty`,
      version,
      surface,
      tab: 'all',
      label: '4b. unread start on empty space (>1/3)',
      selector: '[data-inbox-session-id="session-6"]',
      part: 'empty',
      dxFrac: 0.45,
      dyPx: 0,
      pressDuration: 0.05,
      velocity: 'slow',
      holdDuration: 1.5,
      captureDuring: true,
      captureAfter: true,
    },
    {
      caseId: `${prefix}__5_scroll`,
      version,
      surface,
      tab: 'all',
      label: '5. vertical scroll with drift',
      selector: '[data-inbox-session-id="session-4"]',
      part: 'center',
      resetScrollTop: true,
      dxPx: 22,
      dyPx: -260,
      pressDuration: 0.05,
      velocity: 'slow',
      holdDuration: 0.25,
      captureDuring: false,
      captureAfter: true,
    },
  ];
}

const groups = [];
for (const v of versions) {
  for (const surface of surfaces) {
    const unreadToken = `${v.name}_${surface}_unread_${runStamp}`;
    groups.push({
      id: `${v.name}__${surface}__unread`,
      version: v.name,
      surface,
      tab: 'unread',
      token: unreadToken,
      url: makeUrl(v.proxyPort, unreadToken),
      readySelector: '[data-inbox-session-id="session-1"]',
      setup: [],
      strokes: unreadStrokes(v.name, surface),
    });

    if (!v.baselineOnly) {
      const allToken = `${v.name}_${surface}_all_${runStamp}`;
      groups.push({
        id: `${v.name}__${surface}__all`,
        version: v.name,
        surface,
        tab: 'all',
        token: allToken,
        url: makeUrl(v.proxyPort, allToken),
        readySelector: '[data-inbox-session-id="session-1"]',
        // Open session-1 -> Chat marks it read -> Back -> switch to 全部 tab.
        // Now session-1 is genuinely READ while session-2..60 remain UNREAD.
        setup: [
          { action: 'tap', selector: '[data-inbox-session-id="session-1"] a', part: 'center', waitSelector: '[data-testid="chat-detail"]' },
          { action: 'tap', selector: 'button[aria-label="Back"]', part: 'center', waitSelector: '[data-inbox-session-id="session-2"]' },
          { action: 'tapTab', tab: 'all', waitSelector: '[data-inbox-session-id="session-1"]' },
        ],
        strokes: allTabStrokes(v.name, surface),
      });
    }
  }
}

const fullConfig = {
  controlPort: 4190,
  targets: versions.map(({ name, vitePort, proxyPort }) => ({ name, vitePort, proxyPort })),
  plan: {
    controlBaseUrl: 'http://127.0.0.1:4190',
    groups,
  },
};

fs.writeFileSync(outPath, JSON.stringify(fullConfig, null, 2));
console.log(`Wrote plan with ${groups.length} groups (${groups.reduce((n, g) => n + g.strokes.length, 0)} strokes) to ${outPath}`);
