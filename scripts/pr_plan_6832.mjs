#!/usr/bin/env node
/**
 * Complete real-finger verification plan for PR #6832 (head 136fa12b61a9f850e9168e1482b33864a2d38310)
 * matching UI lead sesj9ptdac2mk/20521 and writer sesu5wvcqdwvd/20640 & 20976.
 */
import fs from 'node:fs';

const outPath = process.argv[2] || 'plan.json';
const mode = process.argv[3] || 'iphone';
const stamp = Date.now().toString(36);

function entryUrl(proxyPort, targetPath, token, manual = false) {
  return `http://127.0.0.1:${proxyPort}/__entry?to=${encodeURIComponent(targetPath)}&token=${encodeURIComponent(token)}&lang=zh&clear=1${manual ? '&manual=1' : ''}`;
}

function makeDrag({
  caseId,
  bucket,
  label,
  selector,
  part = 'center',
  dxPx,
  dyPx,
  angleDeg = 0,
  velocityPxPerSec = 250,
  startScreenXPx = undefined,
  scrollTopValue = undefined,
  reuseCal = true,
  captureAfter = false,
  skipHitCheck = false,
  waitAfterSec = 0.55,
}) {
  const s = {
    caseId,
    bucket,
    angleDeg,
    speedLabel: velocityPxPerSec >= 600 ? 'quick900' : 'slow250',
    version: 'target',
    surface: 'wkwebview',
    label,
    selector,
    part,
    dxPx,
    dyPx,
    pressDuration: 0.03,
    velocityPxPerSec,
    holdDuration: 0.0,
    waitAfterSec,
    reuseCal,
    autoDismissDialog: true,
    captureDuring: false,
    captureAfter,
    skipHitCheck,
  };
  if (startScreenXPx !== undefined) s.startScreenXPx = startScreenXPx;
  if (scrollTopValue !== undefined) s.scrollTopValue = scrollTopValue;
  return s;
}

const rad30 = (30 * Math.PI) / 180;
const dx30 = Math.round(240 * Math.cos(rad30) * 10) / 10;
const dy30 = Math.round(240 * Math.sin(rad30) * 10) / 10;
const rad45 = (45 * Math.PI) / 180;
const dx45 = Math.round(150 * Math.cos(rad45) * 10) / 10;
const dy45 = Math.round(150 * Math.sin(rad45) * 10) / 10;

let seq = 0;
const nextScroll = () => {
  seq += 1;
  return seq % 2 === 1 ? 180 : 184;
};

if (mode === 'iphone') {
  const sel = (id) => `a[data-topic="${id}"]`;
  const ROW_IDS = ['top_end_1', 'top_end_2', 'top_chat_1', 'top_fill_0'];
  const edgeStrokes = [];

  // 1. Left-edge level right-pulls (dx=+240px > 55% of 402pt width so slow Back commits too):
  //    x = 2, 6, 10, 14, 18, 22, 26, 32, 40, 60 px (5 each: 3 slow 250, 2 quick 900)
  for (const screenX of [2, 6, 10, 14, 18, 22, 26, 32, 40, 60]) {
    const bucket = `p6832_edge_x${String(screenX).padStart(2, '0')}_level`;
    for (let i = 0; i < 5; i += 1) {
      const isQuick = i >= 3;
      const rowId = ROW_IDS[i % ROW_IDS.length];
      edgeStrokes.push(makeDrag({
        caseId: `${bucket}__n0${i + 1}`,
        bucket,
        label: `x=${screenX}px level right ${isQuick ? 'quick900' : 'slow250'} on ${rowId}`,
        selector: sel(rowId),
        part: 'left',
        startScreenXPx: screenX,
        scrollTopValue: nextScroll(),
        dxPx: 240,
        dyPx: 0,
        angleDeg: 0,
        velocityPxPerSec: isQuick ? 900 : 250,
        waitAfterSec: 0.65,
        reuseCal: edgeStrokes.length > 0,
        captureAfter: i === 0,
      }));
    }
  }

  // 2. Left-edge 30 deg down right-pulls (240 px): x = 10, 20, 30 px (3 each: 2 slow, 1 quick)
  for (const screenX of [10, 20, 30]) {
    const bucket = `p6832_edge_x${String(screenX).padStart(2, '0')}_30deg`;
    for (let i = 0; i < 3; i += 1) {
      const isQuick = i >= 2;
      const rowId = ROW_IDS[i % ROW_IDS.length];
      edgeStrokes.push(makeDrag({
        caseId: `${bucket}__n0${i + 1}`,
        bucket,
        label: `x=${screenX}px 30deg right-down ${isQuick ? 'quick900' : 'slow250'} on ${rowId}`,
        selector: sel(rowId),
        part: 'left',
        startScreenXPx: screenX,
        scrollTopValue: nextScroll(),
        dxPx: dx30,
        dyPx: dy30,
        angleDeg: 30,
        velocityPxPerSec: isQuick ? 900 : 250,
        waitAfterSec: 0.65,
        reuseCal: true,
        captureAfter: i === 0,
      }));
    }
  }

  const midStrokes = [];

  // 3a. Middle of row: Left 10 (5 at 0 deg + 5 at 45 deg left-down) -> uncovers 标为未读
  for (let i = 0; i < 5; i += 1) {
    const rowId = ROW_IDS[i % ROW_IDS.length];
    midStrokes.push(makeDrag({
      caseId: `p6832_mid_left_0deg__n0${i + 1}`,
      bucket: 'p6832_mid_left_0deg',
      label: `middle left 0deg #${i + 1} on ${rowId}`,
      selector: sel(rowId),
      part: 'center',
      scrollTopValue: nextScroll(),
      dxPx: -150,
      dyPx: 0,
      angleDeg: 0,
      velocityPxPerSec: i >= 3 ? 900 : 250,
      reuseCal: midStrokes.length > 0,
      captureAfter: i === 0,
    }));
  }
  for (let i = 0; i < 5; i += 1) {
    const rowId = ROW_IDS[i % ROW_IDS.length];
    midStrokes.push(makeDrag({
      caseId: `p6832_mid_left_45deg__n0${i + 1}`,
      bucket: 'p6832_mid_left_45deg',
      label: `middle left 45deg-down #${i + 1} on ${rowId}`,
      selector: sel(rowId),
      part: 'center',
      scrollTopValue: nextScroll(),
      dxPx: -dx45,
      dyPx: dy45,
      angleDeg: 45,
      velocityPxPerSec: i >= 3 ? 900 : 250,
      reuseCal: true,
      captureAfter: i === 0,
    }));
  }

  // 3b. Middle of row: Right 10 (5 at 0 deg + 5 at 45 deg right-down, partner 结束 + chat 归档)
  const rightRows = ['top_end_1', 'top_chat_1', 'top_end_2', 'top_chat_1', 'top_fill_0'];
  for (let i = 0; i < 5; i += 1) {
    const rowId = rightRows[i];
    midStrokes.push(makeDrag({
      caseId: `p6832_mid_right_0deg__n0${i + 1}`,
      bucket: 'p6832_mid_right_0deg',
      label: `middle right 0deg #${i + 1} on ${rowId}`,
      selector: sel(rowId),
      part: 'center',
      scrollTopValue: nextScroll(),
      dxPx: 150,
      dyPx: 0,
      angleDeg: 0,
      velocityPxPerSec: i >= 3 ? 900 : 250,
      reuseCal: true,
      captureAfter: i <= 1,
    }));
  }
  for (let i = 0; i < 5; i += 1) {
    const rowId = rightRows[i];
    midStrokes.push(makeDrag({
      caseId: `p6832_mid_right_45deg__n0${i + 1}`,
      bucket: 'p6832_mid_right_45deg',
      label: `middle right 45deg-down #${i + 1} on ${rowId}`,
      selector: sel(rowId),
      part: 'center',
      scrollTopValue: nextScroll(),
      dxPx: dx45,
      dyPx: dy45,
      angleDeg: 45,
      velocityPxPerSec: i >= 3 ? 900 : 250,
      reuseCal: true,
      captureAfter: i === 0,
    }));
  }

  // 3c. Mark toggle flow (136fa12b: slow AND immediate flick re-pull + no focus stays in row!)
  midStrokes.push(
    makeDrag({
      caseId: 'p6832_mark_flow__01_open_unread',
      bucket: 'p6832_mark_flow',
      label: 'pull left on top_end_2 -> 标为未读',
      selector: sel('top_end_2'),
      part: 'center',
      scrollTopValue: nextScroll(),
      dxPx: -150,
      dyPx: 0,
      reuseCal: true,
      captureAfter: true,
    }),
    {
      action: 'tap',
      caseId: 'p6832_mark_flow__02_tap_unread',
      bucket: 'p6832_mark_flow',
      version: 'target',
      surface: 'wkwebview',
      label: 'tap 标为未读 on top_end_2 (no focus stays in row)',
      selector: '[data-flip-id="top_end_2"] [data-topic-swipe-action="unread"]',
      inspectAfterSelector: sel('top_end_2'),
      checkSliderSelector: sel('top_end_2'),
      part: 'center',
      reuseCal: true,
      waitAfterSec: 0.15, // pull again AT ONCE!
      captureAfter: true,
    },
    makeDrag({
      caseId: 'p6832_mark_flow__03_immediate_slow_open_read',
      bucket: 'p6832_mark_flow',
      label: 'AT ONCE pull left SLOW (250) on top_end_2 -> word flipped to 已读',
      selector: sel('top_end_2'),
      part: 'center',
      dxPx: -150,
      dyPx: 0,
      velocityPxPerSec: 250,
      reuseCal: true,
      captureAfter: true,
    }),
    {
      action: 'tap',
      caseId: 'p6832_mark_flow__04_tap_read',
      bucket: 'p6832_mark_flow',
      version: 'target',
      surface: 'wkwebview',
      label: 'tap 已读 on top_end_2',
      selector: '[data-flip-id="top_end_2"] [data-topic-swipe-action="read"]',
      inspectAfterSelector: sel('top_end_2'),
      checkSliderSelector: sel('top_end_2'),
      part: 'center',
      reuseCal: true,
      waitAfterSec: 0.15, // flick again AT ONCE!
      captureAfter: true,
    },
    makeDrag({
      caseId: 'p6832_mark_flow__05_immediate_flick_open_unread',
      bucket: 'p6832_mark_flow',
      label: 'AT ONCE FLICK left (950) on top_end_2 -> flipped back to 标为未读',
      selector: sel('top_end_2'),
      part: 'center',
      dxPx: -110,
      dyPx: 0,
      velocityPxPerSec: 950,
      reuseCal: true,
      captureAfter: true,
    }),
    {
      action: 'tap',
      caseId: 'p6832_mark_flow__06_tap_unread_again',
      bucket: 'p6832_mark_flow',
      version: 'target',
      surface: 'wkwebview',
      label: 'tap 标为未读 again -> test immediate flick to 已读',
      selector: '[data-flip-id="top_end_2"] [data-topic-swipe-action="unread"]',
      inspectAfterSelector: sel('top_end_2'),
      checkSliderSelector: sel('top_end_2'),
      part: 'center',
      reuseCal: true,
      waitAfterSec: 0.12,
      captureAfter: false,
    },
    makeDrag({
      caseId: 'p6832_mark_flow__07_immediate_flick_open_read',
      bucket: 'p6832_mark_flow',
      label: 'AT ONCE FLICK left (950) on top_end_2 -> flipped to 已读',
      selector: sel('top_end_2'),
      part: 'center',
      dxPx: -110,
      dyPx: 0,
      velocityPxPerSec: 950,
      reuseCal: true,
      captureAfter: true,
    }),
    {
      action: 'tap',
      caseId: 'p6832_mark_flow__08_tap_read_cleanup',
      bucket: 'p6832_mark_flow',
      version: 'target',
      surface: 'wkwebview',
      label: 'tap 已读 cleanup on top_end_2',
      selector: '[data-flip-id="top_end_2"] [data-topic-swipe-action="read"]',
      inspectAfterSelector: sel('top_end_2'),
      checkSliderSelector: sel('top_end_2'),
      part: 'center',
      reuseCal: true,
      waitAfterSec: 0.4,
      captureAfter: false,
    },
  );

  // 3d. Open to one side -> pull back past rest (both sides) + catch while springing shut!
  midStrokes.push(
    makeDrag({
      caseId: 'p6832_past_rest__01_open_left',
      bucket: 'p6832_past_rest_setup',
      label: 'open top_fill_0 to left (tx=-78)',
      selector: sel('top_fill_0'),
      part: 'center',
      scrollTopValue: nextScroll(),
      dxPx: -150,
      dyPx: 0,
      reuseCal: true,
    }),
    makeDrag({
      caseId: 'p6832_past_rest__02_pull_right_past_rest',
      bucket: 'p6832_past_rest_check',
      label: 'pull open-left top_fill_0 far right (+220px) past rest -> must stop at 0',
      selector: sel('top_fill_0'),
      part: 'center',
      dxPx: 220,
      dyPx: 0,
      velocityPxPerSec: 350,
      reuseCal: true,
      captureAfter: true,
    }),
    makeDrag({
      caseId: 'p6832_past_rest__03_open_right',
      bucket: 'p6832_past_rest_setup',
      label: 'open top_end_1 to right (tx=+78)',
      selector: sel('top_end_1'),
      part: 'center',
      scrollTopValue: nextScroll(),
      dxPx: 150,
      dyPx: 0,
      reuseCal: true,
    }),
    makeDrag({
      caseId: 'p6832_past_rest__04_pull_left_past_rest',
      bucket: 'p6832_past_rest_check',
      label: 'pull open-right top_end_1 far left (-220px) past rest -> must stop at 0',
      selector: sel('top_end_1'),
      part: 'center',
      dxPx: -220,
      dyPx: 0,
      velocityPxPerSec: 350,
      reuseCal: true,
      captureAfter: true,
    }),
    // Catch while springing shut (136fa12b fix #1): open left -> nudge right to trigger 280ms spring-close -> catch mid-spring & pull far right!
    makeDrag({
      caseId: 'p6832_spring_catch__01_open_left',
      bucket: 'p6832_spring_catch_setup',
      label: 'open top_fill_0 left before mid-spring catch',
      selector: sel('top_fill_0'),
      part: 'center',
      scrollTopValue: nextScroll(),
      dxPx: -150,
      dyPx: 0,
      reuseCal: true,
    }),
    makeDrag({
      caseId: 'p6832_spring_catch__02_start_spring_close',
      bucket: 'p6832_spring_catch_setup',
      label: 'push right +45px to start spring-shut (waitAfter=0.03s)',
      selector: sel('top_fill_0'),
      part: 'center',
      dxPx: 45,
      dyPx: 0,
      velocityPxPerSec: 700,
      waitAfterSec: 0.03,
      reuseCal: true,
    }),
    makeDrag({
      caseId: 'p6832_spring_catch__03_catch_pull_far_right',
      bucket: 'p6832_spring_catch_check',
      label: 'catch springing-shut top_fill_0 & pull far right (+220px) -> stops at 0',
      selector: sel('top_fill_0'),
      part: 'center',
      dxPx: 220,
      dyPx: 0,
      velocityPxPerSec: 500,
      reuseCal: true,
      skipHitCheck: true, // row is mid-spring
      captureAfter: true,
    }),
    makeDrag({
      caseId: 'p6832_spring_catch__04_open_right',
      bucket: 'p6832_spring_catch_setup',
      label: 'open top_end_1 right before mid-spring catch',
      selector: sel('top_end_1'),
      part: 'center',
      scrollTopValue: nextScroll(),
      dxPx: 150,
      dyPx: 0,
      reuseCal: true,
    }),
    makeDrag({
      caseId: 'p6832_spring_catch__05_start_spring_close',
      bucket: 'p6832_spring_catch_setup',
      label: 'push left -45px to start spring-shut (waitAfter=0.03s)',
      selector: sel('top_end_1'),
      part: 'center',
      dxPx: -45,
      dyPx: 0,
      velocityPxPerSec: 700,
      waitAfterSec: 0.03,
      reuseCal: true,
    }),
    makeDrag({
      caseId: 'p6832_spring_catch__06_catch_pull_far_left',
      bucket: 'p6832_spring_catch_check',
      label: 'catch springing-shut top_end_1 & pull far left (-220px) -> stops at 0',
      selector: sel('top_end_1'),
      part: 'center',
      dxPx: -220,
      dyPx: 0,
      velocityPxPerSec: 500,
      reuseCal: true,
      skipHitCheck: true,
      captureAfter: true,
    }),
  );

  // 3e. Archive -> Cancel on ordinary chat (top_chat_1): no pink tile stays + row has focus!
  midStrokes.push(
    makeDrag({
      caseId: 'p6832_archive_cancel__01_open_archive',
      bucket: 'p6832_archive_cancel',
      label: 'pull right on ordinary chat top_chat_1 -> 归档',
      selector: sel('top_chat_1'),
      part: 'center',
      scrollTopValue: nextScroll(),
      dxPx: 150,
      dyPx: 0,
      reuseCal: true,
      captureAfter: true,
    }),
    {
      action: 'tap',
      caseId: 'p6832_archive_cancel__02_tap_archive',
      bucket: 'p6832_archive_cancel',
      version: 'target',
      surface: 'wkwebview',
      label: 'tap 归档 on top_chat_1 -> opens ArchiveSessionDialog',
      selector: '[data-flip-id="top_chat_1"] [data-topic-swipe-action="archive"]',
      inspectAfterSelector: sel('top_chat_1'),
      checkSliderSelector: sel('top_chat_1'),
      part: 'center',
      reuseCal: true,
      waitAfterSec: 0.7,
      captureAfter: true,
    },
    {
      action: 'tap',
      caseId: 'p6832_archive_cancel__03_tap_cancel',
      bucket: 'p6832_archive_cancel',
      version: 'target',
      surface: 'wkwebview',
      label: 'tap 取消 in ArchiveSessionDialog -> no pink tile + row focused',
      selector: '[role="dialog"] button',
      textMatch: ['取消', 'Cancel'],
      inspectAfterSelector: sel('top_chat_1'),
      checkSliderSelector: sel('top_chat_1'),
      part: 'center',
      reuseCal: false,
      waitAfterSec: 0.8,
      captureAfter: true,
    },
  );

  // 3f. Empty topic (top_empty_1, sentence: null): no mark on left pull, still 结束 on right pull, no mark in long-press menu!
  midStrokes.push(
    makeDrag({
      caseId: 'p6832_empty_topic__01_left_still',
      bucket: 'p6832_empty_topic',
      label: 'empty topic top_empty_1 pull left -> must stay still (no mark)',
      selector: sel('top_empty_1'),
      part: 'center',
      scrollTopValue: nextScroll(),
      dxPx: -150,
      dyPx: 0,
      reuseCal: false,
      captureAfter: true,
    }),
    makeDrag({
      caseId: 'p6832_empty_topic__02_right_end',
      bucket: 'p6832_empty_topic',
      label: 'empty topic top_empty_1 pull right -> uncovers 结束',
      selector: sel('top_empty_1'),
      part: 'center',
      dxPx: 150,
      dyPx: 0,
      reuseCal: true,
      captureAfter: true,
    }),
    {
      action: 'tap',
      caseId: 'p6832_empty_topic__03_close',
      bucket: 'p6832_empty_topic',
      version: 'target',
      surface: 'wkwebview',
      label: 'close open empty topic top_empty_1',
      selector: sel('top_empty_1'),
      part: 'center',
      reuseCal: true,
      waitAfterSec: 0.45,
      captureAfter: false,
    },
    {
      action: 'longPress',
      holdDuration: 0.72,
      caseId: 'p6832_empty_topic__04_long_press',
      bucket: 'p6832_empty_topic',
      version: 'target',
      surface: 'wkwebview',
      label: 'empty topic top_empty_1 long press -> no mark item in sheet',
      selector: sel('top_empty_1'),
      part: 'center',
      reuseCal: true,
      waitAfterSec: 0.7,
      captureAfter: true,
    },
    {
      action: 'tapPoint',
      caseId: 'p6832_empty_topic__05_dismiss',
      bucket: 'p6832_empty_topic',
      version: 'target',
      surface: 'wkwebview',
      label: 'dismiss empty topic sheet',
      domX: 200,
      domY: 110,
      reuseCal: true,
      waitAfterSec: 0.55,
      captureAfter: false,
    },
  );

  // 3g. Long press menu order on normal topic top_end_1: 标为未读 first
  midStrokes.push(
    {
      action: 'longPress',
      holdDuration: 0.72,
      caseId: 'p6832_long_press__01_open_sheet',
      bucket: 'p6832_long_press',
      version: 'target',
      surface: 'wkwebview',
      label: 'long press top_end_1 -> sheet opens with 标为未读 first',
      selector: sel('top_end_1'),
      part: 'center',
      reuseCal: false,
      waitAfterSec: 0.7,
      captureAfter: true,
    },
    {
      action: 'tapPoint',
      caseId: 'p6832_long_press__02_dismiss_sheet',
      bucket: 'p6832_long_press_dismiss',
      version: 'target',
      surface: 'wkwebview',
      label: 'tap scrim to dismiss long-press sheet',
      domX: 200,
      domY: 110,
      reuseCal: true,
      waitAfterSec: 0.55,
      captureAfter: false,
    },
  );

  // 4a. 5 taps on a resting row (opens chat 5/5)
  for (let i = 0; i < 5; i += 1) {
    const rowId = i % 2 === 0 ? 'top_fill_0' : 'top_end_1';
    midStrokes.push({
      action: 'tap',
      caseId: `p6832_tap_resting__n0${i + 1}`,
      bucket: 'p6832_tap_resting',
      version: 'target',
      surface: 'wkwebview',
      label: `tap resting row ${rowId} #${i + 1} -> opens chat`,
      selector: sel(rowId),
      part: 'center',
      reuseCal: i > 0,
      autoBackOnChat: true,
      returnSelector: sel('top_fill_0'),
      waitAfterSec: 0.65,
      captureAfter: i === 0,
    });
  }

  // 4b. 5 taps on an open row (alternating left-open and right-open -> closes 5/5, no chat)
  for (let i = 0; i < 5; i += 1) {
    const rowId = i % 2 === 0 ? 'top_fill_0' : 'top_end_1';
    const openRight = i % 2 === 1;
    midStrokes.push(
      makeDrag({
        caseId: `p6832_tap_open__setup0${i + 1}`,
        bucket: 'p6832_tap_open_setup',
        label: `open ${rowId} ${openRight ? 'right' : 'left'} before open-row tap #${i + 1}`,
        selector: sel(rowId),
        part: 'center',
        dxPx: openRight ? 150 : -150,
        dyPx: 0,
        reuseCal: true,
      }),
      {
        action: 'tap',
        caseId: `p6832_tap_open__n0${i + 1}`,
        bucket: 'p6832_tap_open',
        version: 'target',
        surface: 'wkwebview',
        label: `tap open (${openRight ? 'right' : 'left'}) row ${rowId} #${i + 1} -> closes, no chat`,
        selector: sel(rowId),
        part: 'center',
        inspectAfterSelector: sel(rowId),
        checkSliderSelector: sel(rowId),
        reuseCal: true,
        autoBackOnChat: true,
        returnSelector: sel('top_fill_0'),
        waitAfterSec: 0.55,
        captureAfter: i === 0 || i === 1,
      },
    );
  }

  const tok1 = `p6832_edge_${stamp}`;
  const tok2 = `p6832_mid_${stamp}`;
  const fullConfig = {
    controlPort: 4190,
    targets: [
      { name: 'target', vitePort: 5176, proxyPort: 4196, mockMode: 'topic-swipe', lang: 'zh' },
    ],
    plan: {
      controlBaseUrl: 'http://127.0.0.1:4190',
      groups: [
        {
          id: 'p6832__iphone__left_edge',
          version: 'target',
          surface: 'wkwebview',
          orientation: 'portrait',
          manualEntry: true,
          token: tok1,
          resetMock: true,
          url: entryUrl(4196, `/projects?__probe=${encodeURIComponent(tok1)}&__lang=zh&__clear=1&theme=light`, tok1, true),
          readySelector: sel('top_fill_0'),
          setup: [],
          strokes: edgeStrokes,
        },
        {
          id: 'p6832__iphone__middle_and_flows',
          version: 'target',
          surface: 'wkwebview',
          orientation: 'portrait',
          manualEntry: false,
          token: tok2,
          resetMock: true,
          url: entryUrl(4196, `/projects?__probe=${encodeURIComponent(tok2)}&__lang=zh&__clear=1&theme=light`, tok2, false),
          readySelector: sel('top_fill_0'),
          setup: [],
          strokes: midStrokes,
        },
      ],
    },
  };

  fs.writeFileSync(outPath, JSON.stringify(fullConfig, null, 2));
  console.log(`Wrote PR #6832 iPhone plan: ${edgeStrokes.length} edge + ${midStrokes.length} middle/flow strokes -> ${outPath}`);
} else if (mode === 'ipad-landscape') {
  const sel = (id) => `aside [data-topic="${id}"]`;
  const ROW_IDS = ['top_end_1', 'top_end_2', 'top_chat_1', 'top_fill_0'];
  const strokes = [];

  // 2 unbucketed cold-start warmup strokes
  for (let w = 0; w < 2; w += 1) {
    strokes.push(makeDrag({
      caseId: `p6832_ipad_warmup__n0${w + 1}`,
      bucket: '',
      label: `iPad landscape cold warmup #${w + 1}`,
      selector: sel('top_fill_0'),
      part: 'center',
      dxPx: -120,
      dyPx: 0,
      velocityPxPerSec: 300,
      reuseCal: false,
      skipHitCheck: true,
      waitAfterSec: 0.45,
    }));
  }

  // Close top_fill_0 before edge sweep
  strokes.push({
    action: 'tap',
    caseId: 'p6832_ipad_warmup__close',
    bucket: '',
    version: 'target',
    surface: 'wkwebview',
    label: 'close warmup row',
    selector: sel('top_fill_0'),
    part: 'center',
    reuseCal: true,
    waitAfterSec: 0.4,
    captureAfter: false,
  });

  // iPad landscape left-edge right-pull sweep across x = 4, 10, 16, 20, 22, 26, 32, 48, 80 px (3 each: 2 slow 450, 1 quick 1100, dx=+280px)
  for (const screenX of [4, 10, 16, 20, 22, 26, 32, 48, 80]) {
    const bucket = `p6832_ipad_edge_x${String(screenX).padStart(2, '0')}`;
    for (let i = 0; i < 3; i += 1) {
      const isQuick = i >= 2;
      const rowId = ROW_IDS[i % ROW_IDS.length];
      strokes.push(makeDrag({
        caseId: `${bucket}__n0${i + 1}`,
        bucket,
        label: `iPad landscape x=${screenX}px right ${isQuick ? 'quick1100' : 'slow450'} on ${rowId}`,
        selector: sel(rowId),
        part: 'left',
        startScreenXPx: screenX,
        dxPx: 280,
        dyPx: 0,
        angleDeg: 0,
        velocityPxPerSec: isQuick ? 1100 : 450,
        waitAfterSec: 0.65,
        reuseCal: true,
        captureAfter: i === 0,
      }));
    }
  }

  // Middle of sidebar row: Left 6 (3 at 0 deg + 3 at 45 deg), Right 6 (3 at 0 deg + 3 at 45 deg)
  for (let i = 0; i < 3; i += 1) {
    const rowId = ROW_IDS[i];
    strokes.push(makeDrag({
      caseId: `p6832_ipad_mid_left_0deg__n0${i + 1}`,
      bucket: 'p6832_ipad_mid_left_0deg',
      label: `iPad sidebar middle left 0deg #${i + 1} on ${rowId}`,
      selector: sel(rowId),
      part: 'center',
      dxPx: -150,
      dyPx: 0,
      angleDeg: 0,
      velocityPxPerSec: i === 2 ? 900 : 250,
      reuseCal: true,
      captureAfter: i === 0,
    }));
  }
  for (let i = 0; i < 3; i += 1) {
    const rowId = ROW_IDS[i];
    strokes.push(makeDrag({
      caseId: `p6832_ipad_mid_left_45deg__n0${i + 1}`,
      bucket: 'p6832_ipad_mid_left_45deg',
      label: `iPad sidebar middle left 45deg-down #${i + 1} on ${rowId}`,
      selector: sel(rowId),
      part: 'center',
      dxPx: -dx45,
      dyPx: dy45,
      angleDeg: 45,
      velocityPxPerSec: i === 2 ? 900 : 250,
      reuseCal: true,
      captureAfter: i === 0,
    }));
  }
  const ipadRightRows = ['top_end_1', 'top_chat_1', 'top_end_2'];
  for (let i = 0; i < 3; i += 1) {
    const rowId = ipadRightRows[i];
    strokes.push(makeDrag({
      caseId: `p6832_ipad_mid_right_0deg__n0${i + 1}`,
      bucket: 'p6832_ipad_mid_right_0deg',
      label: `iPad sidebar middle right 0deg #${i + 1} on ${rowId}`,
      selector: sel(rowId),
      part: 'center',
      dxPx: 150,
      dyPx: 0,
      angleDeg: 0,
      velocityPxPerSec: i === 2 ? 900 : 250,
      reuseCal: true,
      captureAfter: i <= 1,
    }));
  }
  for (let i = 0; i < 3; i += 1) {
    const rowId = ipadRightRows[i];
    strokes.push(makeDrag({
      caseId: `p6832_ipad_mid_right_45deg__n0${i + 1}`,
      bucket: 'p6832_ipad_mid_right_45deg',
      label: `iPad sidebar middle right 45deg-down #${i + 1} on ${rowId}`,
      selector: sel(rowId),
      part: 'center',
      dxPx: dx45,
      dyPx: dy45,
      angleDeg: 45,
      velocityPxPerSec: i === 2 ? 900 : 250,
      reuseCal: true,
      captureAfter: i === 0,
    }));
  }

  // Close top_end_2 (opened by ipad_mid_right_45deg__n03!) BEFORE ipad_mark!
  strokes.push({
    action: 'tap',
    caseId: 'p6832_ipad_mark__00_close_prev',
    bucket: '',
    version: 'target',
    surface: 'wkwebview',
    label: 'close open top_end_2 before mark flow',
    selector: sel('top_end_2'),
    part: 'center',
    reuseCal: true,
    waitAfterSec: 0.4,
    captureAfter: false,
  });

  // Mark toggle flow in iPad sidebar (verify unread badge visible, no focus stays in row, immediate flick!)
  strokes.push(
    makeDrag({
      caseId: 'p6832_ipad_mark__01_open_unread',
      bucket: 'p6832_ipad_mark',
      label: 'iPad sidebar pull left top_end_2 -> 标为未读',
      selector: sel('top_end_2'),
      part: 'center',
      dxPx: -150,
      dyPx: 0,
      reuseCal: true,
      captureAfter: true,
    }),
    {
      action: 'tap',
      caseId: 'p6832_ipad_mark__02_tap_unread',
      bucket: 'p6832_ipad_mark',
      version: 'target',
      surface: 'wkwebview',
      label: 'iPad sidebar tap 标为未读 (badge visible, no focus stays in row)',
      selector: 'aside [data-flip-id="top_end_2"] [data-topic-swipe-action="unread"]',
      inspectAfterSelector: sel('top_end_2'),
      checkSliderSelector: sel('top_end_2'),
      part: 'center',
      reuseCal: true,
      waitAfterSec: 0.2,
      captureAfter: true,
    },
    makeDrag({
      caseId: 'p6832_ipad_mark__03_immediate_flick_open_read',
      bucket: 'p6832_ipad_mark',
      label: 'iPad sidebar AT ONCE flick left -> 已读',
      selector: sel('top_end_2'),
      part: 'center',
      dxPx: -120,
      dyPx: 0,
      velocityPxPerSec: 950,
      reuseCal: true,
      captureAfter: true,
    }),
    {
      action: 'tap',
      caseId: 'p6832_ipad_mark__04_tap_read',
      bucket: 'p6832_ipad_mark',
      version: 'target',
      surface: 'wkwebview',
      label: 'iPad sidebar tap 已读',
      selector: 'aside [data-flip-id="top_end_2"] [data-topic-swipe-action="read"]',
      inspectAfterSelector: sel('top_end_2'),
      checkSliderSelector: sel('top_end_2'),
      part: 'center',
      reuseCal: true,
      waitAfterSec: 0.5,
      captureAfter: true,
    },
  );

  // Open one side -> pull back past rest (both sides) in iPad sidebar
  strokes.push(
    makeDrag({
      caseId: 'p6832_ipad_past_rest__01_open_left',
      bucket: 'p6832_ipad_past_rest_setup',
      label: 'iPad sidebar open top_fill_0 left',
      selector: sel('top_fill_0'),
      part: 'center',
      dxPx: -150,
      dyPx: 0,
      reuseCal: true,
    }),
    makeDrag({
      caseId: 'p6832_ipad_past_rest__02_pull_right_past_rest',
      bucket: 'p6832_ipad_past_rest_check',
      label: 'iPad sidebar pull open-left far right (+220) -> stops at 0',
      selector: sel('top_fill_0'),
      part: 'center',
      dxPx: 220,
      dyPx: 0,
      velocityPxPerSec: 350,
      reuseCal: true,
      captureAfter: true,
    }),
    makeDrag({
      caseId: 'p6832_ipad_past_rest__03_open_right',
      bucket: 'p6832_ipad_past_rest_setup',
      label: 'iPad sidebar open top_end_1 right',
      selector: sel('top_end_1'),
      part: 'center',
      dxPx: 150,
      dyPx: 0,
      reuseCal: true,
    }),
    makeDrag({
      caseId: 'p6832_ipad_past_rest__04_pull_left_past_rest',
      bucket: 'p6832_ipad_past_rest_check',
      label: 'iPad sidebar pull open-right far left (-220) -> stops at 0',
      selector: sel('top_end_1'),
      part: 'center',
      dxPx: -220,
      dyPx: 0,
      velocityPxPerSec: 350,
      reuseCal: true,
      captureAfter: true,
    }),
  );

  // Archive -> Cancel in iPad sidebar
  strokes.push(
    makeDrag({
      caseId: 'p6832_ipad_archive_cancel__01_open',
      bucket: 'p6832_ipad_archive_cancel',
      label: 'iPad sidebar pull right top_chat_1 -> 归档',
      selector: sel('top_chat_1'),
      part: 'center',
      dxPx: 150,
      dyPx: 0,
      reuseCal: true,
      captureAfter: true,
    }),
    {
      action: 'tap',
      caseId: 'p6832_ipad_archive_cancel__02_tap_archive',
      bucket: 'p6832_ipad_archive_cancel',
      version: 'target',
      surface: 'wkwebview',
      label: 'iPad sidebar tap 归档',
      selector: 'aside [data-flip-id="top_chat_1"] [data-topic-swipe-action="archive"]',
      inspectAfterSelector: sel('top_chat_1'),
      checkSliderSelector: sel('top_chat_1'),
      part: 'center',
      reuseCal: true,
      waitAfterSec: 0.7,
      captureAfter: true,
    },
    {
      action: 'tap',
      caseId: 'p6832_ipad_archive_cancel__03_tap_cancel',
      bucket: 'p6832_ipad_archive_cancel',
      version: 'target',
      surface: 'wkwebview',
      label: 'iPad sidebar tap 取消 -> no pink tile',
      selector: '[role="dialog"] button',
      textMatch: ['取消', 'Cancel'],
      inspectAfterSelector: sel('top_chat_1'),
      checkSliderSelector: sel('top_chat_1'),
      part: 'center',
      reuseCal: false,
      waitAfterSec: 0.8,
      captureAfter: true,
    },
  );

  // Empty topic in iPad sidebar
  strokes.push(
    makeDrag({
      caseId: 'p6832_ipad_empty_topic__01_left_still',
      bucket: 'p6832_ipad_empty_topic',
      label: 'iPad sidebar empty topic left pull -> stays still',
      selector: sel('top_empty_1'),
      part: 'center',
      dxPx: -150,
      dyPx: 0,
      reuseCal: false,
      captureAfter: true,
    }),
  );

  // Long press in iPad sidebar
  strokes.push(
    {
      action: 'longPress',
      holdDuration: 0.72,
      caseId: 'p6832_ipad_long_press__01_open_sheet',
      bucket: 'p6832_ipad_long_press',
      version: 'target',
      surface: 'wkwebview',
      label: 'iPad sidebar long press top_end_1 -> 标为未读 first',
      selector: sel('top_end_1'),
      part: 'center',
      reuseCal: true,
      waitAfterSec: 0.7,
      captureAfter: true,
    },
    {
      action: 'tapPoint',
      caseId: 'p6832_ipad_long_press__02_dismiss',
      bucket: 'p6832_ipad_long_press_dismiss',
      version: 'target',
      surface: 'wkwebview',
      label: 'dismiss iPad sidebar sheet',
      domX: 600,
      domY: 110,
      reuseCal: true,
      waitAfterSec: 0.55,
      captureAfter: false,
    },
  );

  // 3 resting taps + 3 open-row taps in iPad sidebar
  for (let i = 0; i < 3; i += 1) {
    const rowId = i % 2 === 0 ? 'top_fill_0' : 'top_end_1';
    strokes.push({
      action: 'tap',
      caseId: `p6832_ipad_tap_resting__n0${i + 1}`,
      bucket: 'p6832_ipad_tap_resting',
      version: 'target',
      surface: 'wkwebview',
      label: `iPad sidebar tap resting ${rowId} #${i + 1}`,
      selector: sel(rowId),
      part: 'center',
      reuseCal: i > 0,
      autoBackOnChat: true,
      returnSelector: sel('top_fill_0'),
      waitAfterSec: 0.65,
      captureAfter: i === 0,
    });
  }
  for (let i = 0; i < 3; i += 1) {
    const rowId = i % 2 === 0 ? 'top_fill_0' : 'top_end_1';
    const openRight = i % 2 === 1;
    strokes.push(
      makeDrag({
        caseId: `p6832_ipad_tap_open__setup0${i + 1}`,
        bucket: 'p6832_ipad_tap_open_setup',
        label: `iPad sidebar open ${rowId} ${openRight ? 'right' : 'left'}`,
        selector: sel(rowId),
        part: 'center',
        dxPx: openRight ? 150 : -150,
        dyPx: 0,
        reuseCal: true,
      }),
      {
        action: 'tap',
        caseId: `p6832_ipad_tap_open__n0${i + 1}`,
        bucket: 'p6832_ipad_tap_open',
        version: 'target',
        surface: 'wkwebview',
        label: `iPad sidebar tap open ${rowId} #${i + 1} -> closes, no chat`,
        selector: sel(rowId),
        part: 'center',
        inspectAfterSelector: sel(rowId),
        checkSliderSelector: sel(rowId),
        reuseCal: true,
        autoBackOnChat: true,
        returnSelector: sel('top_fill_0'),
        waitAfterSec: 0.55,
        captureAfter: i === 0,
      },
    );
  }

  const tok = `p6832_ipad_${stamp}`;
  const fullConfig = {
    controlPort: 4190,
    targets: [
      { name: 'target', vitePort: 5176, proxyPort: 4196, mockMode: 'topic-swipe', lang: 'zh' },
    ],
    plan: {
      controlBaseUrl: 'http://127.0.0.1:4190',
      groups: [
        {
          id: 'p6832__ipad_landscape__sidebar',
          version: 'target',
          surface: 'wkwebview',
          orientation: 'landscape',
          manualEntry: true,
          token: tok,
          resetMock: true,
          url: entryUrl(4196, `/projects?__probe=${encodeURIComponent(tok)}&__lang=zh&__clear=1&theme=light`, tok, true),
          readySelector: sel('top_fill_0'),
          setup: [],
          strokes,
        },
      ],
    },
  };

  fs.writeFileSync(outPath, JSON.stringify(fullConfig, null, 2));
  console.log(`Wrote PR #6832 iPad landscape plan: ${strokes.length} strokes -> ${outPath}`);
} else {
  throw new Error(`Unknown mode: ${mode}`);
}
