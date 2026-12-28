import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import test from 'node:test';
import { liveUpdatePlan, liveUpdateTarget, parseLiveScenario } from './target.mjs';
import {
  STABLE_CHECK_CONTROL,
  buildCheckClickExpression,
  buildPanelExpression,
  buildUpdateClickExpression,
  buildWorkbenchExpression,
  isExpectedWorkbenchOrigin,
  isExpectedWorkbenchUrl,
  parseCliArgs,
  parsePanelVersion,
  runPanelSession,
} from './cdp.mjs';

const stableTag = 'v3.2.12';
const stableUrl = 'https://github.com/avibe-bot/avibe/releases/download/v3.2.12/Avibe_3.2.12_x86_64-pc-windows-msvc.exe';
const rcTag = 'gh-v3.2.12rc9';
const rcUrl = 'https://github.com/avibe-bot/avibe/releases/download/gh-v3.2.12rc9/Avibe_3.2.12-rc.9_x86_64-pc-windows-msvc.exe';

function createFakeDom(initial = {}) {
  const state = {
    href: 'http://tauri.localhost/account/index.html?view=updates',
    visibilityState: 'visible',
    busy: false,
    backEnabled: true,
    panelCount: 1,
    currentText: '3.2.11',
    offerText: null,
    status: 'current',
    checkedAt: '2026-12-08T04:00:00Z',
    prereleases: 'false',
    autoUpdate: 'false',
    checkButtons: [{ visible: true, disabled: false }],
    updateButtons: [{ visible: true, disabled: false, text: 'Update' }],
    panelAlert: false,
    bridgeAlert: false,
    onCheckClick: null,
    onUpdateClick: null,
    ...initial,
  };
  let checkClicks = 0;
  let updateClicks = 0;

  const rectOf = (visible) => ({ getClientRects: () => (visible ? [{}] : []) });

  const makePanel = () => {
    const panelAlerts = state.panelAlert ? [{ __inPanel: true }] : [];
    const currentValue = { textContent: state.currentText };
    const spans = [{ textContent: 'Current version', nextElementSibling: currentValue }];
    const checkEls = state.checkButtons.map((b) => ({
      ...rectOf(b.visible !== false),
      disabled: !!b.disabled,
      click: () => {
        checkClicks += 1;
        state.onCheckClick?.(state);
      },
    }));
    const updateEls = state.updateButtons.map((b) => ({
      ...rectOf(b.visible !== false),
      disabled: !!b.disabled,
      textContent: b.text ?? 'Update',
      click: () => {
        updateClicks += 1;
        state.onUpdateClick?.(state);
      },
    }));
    return {
      ...rectOf(true),
      __alerts: panelAlerts,
      contains: (node) => panelAlerts.includes(node),
      getAttribute: (name) => (name === 'data-update-status' ? state.status : null),
      querySelector: (selector) => {
        if (selector === 'time[datetime]') {
          return state.checkedAt === null ? null : { getAttribute: (n) => (n === 'datetime' ? state.checkedAt : null) };
        }
        if (selector === '[role="switch"][aria-label="Get pre-release updates"]') {
          return state.prereleases === undefined ? null : { getAttribute: () => state.prereleases };
        }
        if (selector === '[role="switch"][aria-label="Update automatically"]') {
          return state.autoUpdate === undefined ? null : { getAttribute: () => state.autoUpdate };
        }
        if (selector === 'a[href*="/releases/"] span') {
          return state.offerText === null ? null : { textContent: state.offerText };
        }
        return null;
      },
      querySelectorAll: (selector) => {
        if (selector === 'span') return spans;
        if (selector === 'button[aria-label="Check for updates"]') return checkEls;
        if (selector === 'button') return updateEls;
        return [];
      },
    };
  };

  // Run serialized expressions outside this module's lexical scope.
  const evaluate = async (expression) => {
    const panels = Array.from({ length: state.panelCount }, makePanel);
    const bridgeAlerts = state.bridgeAlert ? [{ __bridge: true }] : [];
    const main = state.busy
      ? null
      : {
          querySelector: (selector) => (selector === '[data-account-login]' ? rectOf(true) : null),
          querySelectorAll: (selector) => (selector === '[role="alert"]' ? [...panels.flatMap((p) => p.__alerts), ...bridgeAlerts] : []),
        };
    const fakeDocument = {
      visibilityState: state.visibilityState,
      querySelector: (selector) => (selector === 'main[aria-busy="false"]' ? main : null),
      querySelectorAll: (selector) => {
        if (selector === 'header button') {
          return [{ ...rectOf(true), disabled: !state.backEnabled, textContent: 'Back to Workbench' }];
        }
        if (selector === '[data-update-panel]:not([data-update-subjects])') return panels;
        return [];
      },
    };
    const fn = new Function('location', 'document', `return (${expression});`);
    return fn({ href: state.href }, fakeDocument);
  };

  return {
    state,
    evaluate,
    get checkClicks() { return checkClicks; },
    get updateClicks() { return updateClicks; },
  };
}

function createClock(startMs) {
  let currentMs = startMs;
  const sleeps = [];
  return {
    now: () => currentMs,
    sleep: async (ms) => {
      sleeps.push(ms);
      currentMs += ms;
    },
    sleeps,
  };
}

test('stable stays on Stable and selects explicit check, never prerelease opt-in', () => {
  assert.deepEqual(liveUpdateTarget(stableTag, stableUrl), {
    mode: 'stable', check_action: 'stable_explicit_check', target: '3.2.12', runtime: '3.2.12', url: stableUrl,
  });
});

test('RC selects the existing prerelease opt-in and keeps distinct PE and Runtime versions', () => {
  assert.deepEqual(liveUpdateTarget(rcTag, rcUrl), {
    mode: 'rc', check_action: 'prerelease_opt_in', target: '3.2.12-rc.9', runtime: '3.2.12rc9', url: rcUrl,
  });
});

test('rejects noncanonical and malformed tags', () => {
  for (const tag of [undefined, '3.2.12', 'V3.2.12', 'v3.02.12', 'v3.2.012', 'v3.2.12-rc.9', 'v3.2.12+meta', 'v3.2.12\n', 'gh-v3.2.12', 'gh-v3.2.12rc0', 'gh-v3.2.12rc09', 'gh-v3.2.12rc9-extra', 'gh-v3.2.12rc9\n']) {
    assert.throws(() => liveUpdateTarget(tag, stableUrl), { message: 'invalid_target_tag' });
  }
  for (const tag of ['v3.2.11', 'v2.9.9999', 'gh-v3.2.11rc9']) {
    assert.throws(() => liveUpdateTarget(tag, stableUrl), { message: 'target_not_forward_from_3_2_11' });
  }
});

test('binds the installer URL to the literal host, repository, tag, and filename', () => {
  for (const [tag, url, other] of [[stableTag, stableUrl, rcUrl], [rcTag, rcUrl, stableUrl]]) {
    for (const invalid of [other, undefined, `${url}?x=1`, `${url}#x`, `${url}\n`, url.replace('/avibe-bot/avibe/', '/other/avibe/'), url.replace('github.com', 'github.com.example.org'), url.replace('github.com/', 'github.com:443/'), url.replace('https:', 'http:'), url.replace('.exe', '.exe.zip')]) {
      assert.throws(() => liveUpdateTarget(tag, invalid), { message: 'invalid_release_asset_input' });
    }
  }
});

test('CDP version parser aligns with strict Stable vX.Y.Z and shipped RC PE/Runtime forms', () => {
  assert.equal(parsePanelVersion('3.2.12'), '3.2.12');
  assert.equal(parsePanelVersion('v3.2.12'), '3.2.12');
  assert.equal(parsePanelVersion('4.0.0'), '4.0.0');
  assert.equal(parsePanelVersion('v10.20.30'), '10.20.30');
  assert.equal(parsePanelVersion('3.2.12-rc.9'), '3.2.12rc9');
  assert.equal(parsePanelVersion('v3.2.12-rc.9'), '3.2.12rc9');
  assert.equal(parsePanelVersion('3.2.12rc9'), '3.2.12rc9');
  for (const invalid of [null, undefined, '', 'V3.2.12', '3.02.12', '3.2.012', '3.2.12-rc.0', '3.2.12-rc.09', '3.2.12-beta.1', '3.2.12+meta', '3.2.12rc9-extra', '4.0.0-rc.1', 'gh-v3.2.12rc9']) {
    assert.equal(parsePanelVersion(invalid), null, `expected null for ${String(invalid)}`);
  }
});

test('CDP CLI args require explicit channel on install and match target format to channel', () => {
  assert.deepEqual(
    parseCliArgs(['--port', '9222', '--action', 'install', '--channel', 'stable', '--current-version', '3.2.11', '--target-version', '4.0.0', '--seconds', '100', '--previous-check=1000']),
    { port: 9222, action: 'install', channel: 'stable', current: '3.2.11', offer: '4.0.0', seconds: 100, previousCheck: 1000 },
  );
  assert.deepEqual(
    parseCliArgs(['--port', '9222', '--action', 'install', '--channel', 'rc', '--current-version', '3.2.11', '--target-version', '3.2.12rc9', '--seconds', '100', '--previous-check=1000']),
    { port: 9222, action: 'install', channel: 'rc', current: '3.2.11', offer: '3.2.12rc9', seconds: 100, previousCheck: 1000 },
  );
  // Missing channel, mismatched channel/target, or non-canonical versions fail closed.
  assert.throws(() => parseCliArgs(['--port', '9222', '--action', 'install', '--current-version', '3.2.11', '--target-version', '3.2.12', '--seconds', '100']), { message: 'cdp_invalid_action' });
  assert.throws(() => parseCliArgs(['--port', '9222', '--action', 'install', '--channel', 'stable', '--current-version', '3.2.11', '--target-version', '3.2.12rc9', '--seconds', '100']), { message: 'cdp_invalid_action' });
  assert.throws(() => parseCliArgs(['--port', '9222', '--action', 'install', '--channel', 'rc', '--current-version', '3.2.11', '--target-version', '3.2.12', '--seconds', '100']), { message: 'cdp_invalid_action' });
  assert.throws(() => parseCliArgs(['--port', '9222', '--action', 'install', '--channel', 'stable', '--current-version', '3.2.11', '--target-version', '3.2.12', '--seconds', '100', '--previous-check=-1']), { message: 'cdp_invalid_bounds' });
});

test('serialized DOM expressions run outside lexical scope and enforce strict guards', async () => {
  const dom = createFakeDom({
    status: 'available',
    offerText: '3.2.12-beta.1',
    panelAlert: true,
    bridgeAlert: false,
  });
  const panel = await dom.evaluate(buildPanelExpression('updates'));
  assert.equal(panel.current, '3.2.11');
  assert.equal(panel.offered, null);
  assert.equal(panel.offered_present, true);
  assert.equal(panel.bridge_error, false);

  // Ambiguous Check controls refuse to click.
  const ambiguous = createFakeDom({ checkButtons: [{ visible: true, disabled: false }, { visible: true, disabled: false }] });
  const ambiguousClick = await ambiguous.evaluate(buildCheckClickExpression('3.2.11'));
  assert.equal(ambiguousClick.ok, false);
  assert.equal(ambiguousClick.reason, 'stable_check_not_actionable');
  assert.equal(ambiguous.checkClicks, 0);

  // Strict boolean flags on Update click: null is not false.
  const nullFlag = createFakeDom({
    status: 'available',
    offerText: '3.2.12',
    checkedAt: '2026-12-08T04:00:05Z',
    prereleases: null,
  });
  const nullClicked = await nullFlag.evaluate(buildUpdateClickExpression({
    current: '3.2.11',
    offer: '3.2.12',
    expectedPrereleases: false,
    checkedAt: '2026-12-08T04:00:05Z',
    checkedAtMs: Date.parse('2026-12-08T04:00:05Z'),
  }));
  assert.equal(nullClicked, false);
  assert.equal(nullFlag.updateClicks, 0);
});

test('Stable install clicks Check once, binds freshness to pre-click receipt, and updates on exact stable offer', async () => {
  const t0 = Date.parse('2026-12-08T04:00:00Z');
  const t1 = Date.parse('2026-12-08T04:00:02Z');
  const t2 = Date.parse('2026-12-08T04:00:04Z');
  const clock = createClock(t1 + 200);
  let pollsAfterClick = 0;

  const dom = createFakeDom({
    status: 'current',
    checkedAt: '2026-12-08T04:00:02Z',
    prereleases: 'false',
    autoUpdate: 'false',
    onCheckClick: (s) => {
      // First post-click poll still sees stale T1; next poll gets fresh T2 with exact 3.2.12.
      s.status = 'checking';
      s.checkButtons = [{ visible: true, disabled: true }];
    },
  });

  const evaluate = async (expression) => {
    if (dom.checkClicks === 1 && !expression.includes("textContent.trim() === 'Update'")) {
      pollsAfterClick += 1;
      if (pollsAfterClick === 1) {
        dom.state.status = 'available';
        dom.state.offerText = '3.2.12';
        dom.state.checkedAt = '2026-12-08T04:00:02Z'; // Still T1: must be rejected as stale!
        dom.state.checkButtons = [{ visible: true, disabled: false }];
      } else if (pollsAfterClick === 2) {
        dom.state.checkedAt = '2026-12-08T04:00:04Z'; // Fresh T2 > T1
      }
    }
    return dom.evaluate(expression);
  };

  const result = await runPanelSession(
    { action: 'install', channel: 'stable', current: '3.2.11', offer: '3.2.12', seconds: 30, previousCheck: t0 },
    { evaluate, now: clock.now, sleep: clock.sleep },
  );

  assert.equal(dom.checkClicks, 1);
  assert.equal(dom.updateClicks, 1);
  assert.equal(pollsAfterClick, 2);
  assert.equal(clock.sleeps[0], 900); // Waited remaining separation from T1 before clicking Check.
  assert.equal(result.ok, true);
  assert.equal(result.channel, 'stable');
  assert.equal(result.check_action, 'stable_explicit_check');
  assert.equal(result.check_clicked, true);
  assert.equal(result.check_via, STABLE_CHECK_CONTROL);
  assert.equal(result.prerelease_opt_in, false);
  assert.equal(result.prereleases, false);
  assert.equal(result.auto_update, false);
  assert.equal(result.check_baseline_ms, t1);
  assert.equal(result.checked_at_ms, t2);
  assert.equal(result.offered, '3.2.12');
  assert.equal(result.update_clicked, true);
});

test('RC install skips Check click and requires prerelease opt-in plus exact RC offer', async () => {
  const t0 = Date.parse('2026-12-08T04:00:00Z');
  const t1 = Date.parse('2026-12-08T04:00:03Z');
  const clock = createClock(t0 + 1500);
  let polls = 0;

  const dom = createFakeDom({
    status: 'current',
    checkedAt: '2026-12-08T04:00:00Z',
    prereleases: 'false',
    autoUpdate: 'false',
  });

  const evaluate = async (expression) => {
    if (!expression.includes("textContent.trim() === 'Update'")) {
      polls += 1;
      if (polls === 2) {
        dom.state.prereleases = 'true';
        dom.state.status = 'available';
        dom.state.offerText = '3.2.12-rc.9';
        dom.state.checkedAt = '2026-12-08T04:00:03Z';
      }
    }
    return dom.evaluate(expression);
  };

  const result = await runPanelSession(
    { action: 'install', channel: 'rc', current: '3.2.11', offer: '3.2.12rc9', seconds: 30, previousCheck: t0 },
    { evaluate, now: clock.now, sleep: clock.sleep },
  );

  assert.equal(dom.checkClicks, 0);
  assert.equal(dom.updateClicks, 1);
  assert.equal(result.channel, 'rc');
  assert.equal(result.check_action, 'prerelease_opt_in');
  assert.equal(result.prerelease_opt_in, true);
  assert.equal(result.prereleases, true);
  assert.equal(result.auto_update, false);
  assert.equal(result.offered, '3.2.12rc9');
  assert.equal(result.checked_at_ms, t1);
  assert.equal(result.update_clicked, true);
});

test('Stable fails closed with closed reasons and zero Update clicks when Check is not actionable', async () => {
  const t0 = Date.parse('2026-12-08T04:00:00Z');
  for (const [label, overrides] of [
    ['disabled Check button', { checkButtons: [{ visible: true, disabled: true }] }],
    ['wrong trusted view', { href: 'http://tauri.localhost/account/index.html?view=account' }],
  ]) {
    const dom = createFakeDom(overrides);
    const clock = createClock(t0 + 2000);
    await assert.rejects(
      () => runPanelSession(
        { action: 'install', channel: 'stable', current: '3.2.11', offer: '3.2.12', seconds: 5, previousCheck: t0 },
        { evaluate: dom.evaluate, now: clock.now, sleep: clock.sleep },
      ),
      (err) => {
        assert.equal(err.message, 'stable_check_not_actionable', label);
        assert.equal(err.cdpState.checkClicked, false, label);
        return true;
      },
    );
    assert.equal(dom.checkClicks, 0, label);
    assert.equal(dom.updateClicks, 0, label);
  }
});

test('Stable distinguishes stale receipt, channel/auto mismatch, check failure, offer absent, wrong offer, and commitment drift', async () => {
  const t0 = Date.parse('2026-12-08T04:00:00Z');

  // 1. Check dispatched, but receipt stays stale (checked_at_ms unchanged).
  {
    const dom = createFakeDom({ checkedAt: '2026-12-08T04:00:00Z' });
    const clock = createClock(t0 + 2000);
    await assert.rejects(
      () => runPanelSession(
        { action: 'install', channel: 'stable', current: '3.2.11', offer: '3.2.12', seconds: 2, previousCheck: t0 },
        { evaluate: dom.evaluate, now: clock.now, sleep: clock.sleep },
      ),
      (err) => err.message === 'update_fresh_check_receipt_unproven' && err.cdpState.checkClicked === true,
    );
    assert.equal(dom.checkClicks, 1);
    assert.equal(dom.updateClicks, 0);
  }

  // 2. Channel mismatch (prereleases flipped true after Check).
  {
    const dom = createFakeDom({
      checkedAt: '2026-12-08T04:00:00Z',
      onCheckClick: (s) => {
        s.prereleases = 'true';
        s.status = 'available';
        s.offerText = '3.2.12';
        s.checkedAt = '2026-12-08T04:00:05Z';
      },
    });
    const clock = createClock(t0 + 2000);
    await assert.rejects(
      () => runPanelSession(
        { action: 'install', channel: 'stable', current: '3.2.11', offer: '3.2.12', seconds: 5, previousCheck: t0 },
        { evaluate: dom.evaluate, now: clock.now, sleep: clock.sleep },
      ),
      (err) => err.message === 'update_stable_channel_not_observed' && err.cdpState.checkClicked === true,
    );
    assert.equal(dom.updateClicks, 0);
  }

  // 3. Auto-update enabled before Check.
  {
    const dom = createFakeDom({ autoUpdate: 'true' });
    const clock = createClock(t0 + 2000);
    await assert.rejects(
      () => runPanelSession(
        { action: 'install', channel: 'stable', current: '3.2.11', offer: '3.2.12', seconds: 5, previousCheck: t0 },
        { evaluate: dom.evaluate, now: clock.now, sleep: clock.sleep },
      ),
      (err) => err.message === 'update_auto_setting_changed' && err.cdpState.checkClicked === false,
    );
    assert.equal(dom.checkClicks, 0);
    assert.equal(dom.updateClicks, 0);
  }

  // 4. Check failed (panel alert inside [data-update-panel] must report update_check_failed, not bridge error).
  {
    const dom = createFakeDom({
      checkedAt: '2026-12-08T04:00:00Z',
      onCheckClick: (s) => {
        s.status = 'check-failed';
        s.panelAlert = true;
        s.checkedAt = '2026-12-08T04:00:05Z';
      },
    });
    const clock = createClock(t0 + 2000);
    await assert.rejects(
      () => runPanelSession(
        { action: 'install', channel: 'stable', current: '3.2.11', offer: '3.2.12', seconds: 5, previousCheck: t0 },
        { evaluate: dom.evaluate, now: clock.now, sleep: clock.sleep },
      ),
      (err) => err.message === 'update_check_failed' && err.cdpState.checkClicked === true,
    );
    assert.equal(dom.updateClicks, 0);
  }

  // 5. Offer absent (fresh check reports current / up to date).
  {
    const dom = createFakeDom({
      checkedAt: '2026-12-08T04:00:00Z',
      onCheckClick: (s) => {
        s.status = 'current';
        s.offerText = null;
        s.checkedAt = '2026-12-08T04:00:05Z';
      },
    });
    const clock = createClock(t0 + 2000);
    await assert.rejects(
      () => runPanelSession(
        { action: 'install', channel: 'stable', current: '3.2.11', offer: '3.2.12', seconds: 5, previousCheck: t0 },
        { evaluate: dom.evaluate, now: clock.now, sleep: clock.sleep },
      ),
      (err) => err.message === 'update_offer_absent' && err.cdpState.checkClicked === true,
    );
    assert.equal(dom.updateClicks, 0);
  }

  // 6. Wrong offer (RC or suffixed version offered when expecting Stable 3.2.12).
  for (const wrongOffer of ['3.2.12-rc.9', '3.2.12-beta.1', '3.2.13']) {
    const dom = createFakeDom({
      checkedAt: '2026-12-08T04:00:00Z',
      onCheckClick: (s) => {
        s.status = 'available';
        s.offerText = wrongOffer;
        s.checkedAt = '2026-12-08T04:00:05Z';
      },
    });
    const clock = createClock(t0 + 2000);
    await assert.rejects(
      () => runPanelSession(
        { action: 'install', channel: 'stable', current: '3.2.11', offer: '3.2.12', seconds: 5, previousCheck: t0 },
        { evaluate: dom.evaluate, now: clock.now, sleep: clock.sleep },
      ),
      (err) => err.message === 'update_wrong_offer' && err.cdpState.checkClicked === true,
    );
    assert.equal(dom.updateClicks, 0, wrongOffer);
  }

  // 7. Update button disabled at commitment.
  {
    const dom = createFakeDom({
      checkedAt: '2026-12-08T04:00:00Z',
      updateButtons: [{ visible: true, disabled: true, text: 'Update' }],
      onCheckClick: (s) => {
        s.status = 'available';
        s.offerText = '3.2.12';
        s.checkedAt = '2026-12-08T04:00:05Z';
      },
    });
    const clock = createClock(t0 + 2000);
    await assert.rejects(
      () => runPanelSession(
        { action: 'install', channel: 'stable', current: '3.2.11', offer: '3.2.12', seconds: 5, previousCheck: t0 },
        { evaluate: dom.evaluate, now: clock.now, sleep: clock.sleep },
      ),
      (err) => err.message === 'update_button_or_exact_offer_changed' && err.cdpState.checkClicked === true,
    );
    assert.equal(dom.updateClicks, 0);
  }
});

test('liveUpdatePlan accepts parameterized stable and RC predecessors across all four channel transitions', () => {
  const rc12Url = 'https://github.com/avibe-bot/avibe/releases/download/gh-v3.2.15rc12/Avibe_3.2.15-rc.12_x86_64-pc-windows-msvc.exe';
  const v14Url = 'https://github.com/avibe-bot/avibe/releases/download/v3.2.14/Avibe_3.2.14_x86_64-pc-windows-msvc.exe';
  const v15Url = 'https://github.com/avibe-bot/avibe/releases/download/v3.2.15/Avibe_3.2.15_x86_64-pc-windows-msvc.exe';
  const rc11Url = 'https://github.com/avibe-bot/avibe/releases/download/gh-v3.2.15rc11/Avibe_3.2.15-rc.11_x86_64-pc-windows-msvc.exe';

  assert.deepEqual(liveUpdatePlan('v3.2.15', v15Url, 'v3.2.14', v14Url), {
    mode: 'stable', check_action: 'stable_explicit_check', target: '3.2.15', runtime: '3.2.15', url: v15Url,
    previous_tag: 'v3.2.14', previous_mode: 'stable', previous_target: '3.2.14', previous_runtime: '3.2.14', previous_url: v14Url,
  });
  assert.deepEqual(liveUpdatePlan('gh-v3.2.15rc12', rc12Url, 'v3.2.14', v14Url), {
    mode: 'rc', check_action: 'prerelease_opt_in', target: '3.2.15-rc.12', runtime: '3.2.15rc12', url: rc12Url,
    previous_tag: 'v3.2.14', previous_mode: 'stable', previous_target: '3.2.14', previous_runtime: '3.2.14', previous_url: v14Url,
  });
  assert.deepEqual(liveUpdatePlan('gh-v3.2.15rc12', rc12Url, 'gh-v3.2.15rc11', rc11Url), {
    mode: 'rc', check_action: 'rc_explicit_check', target: '3.2.15-rc.12', runtime: '3.2.15rc12', url: rc12Url,
    previous_tag: 'gh-v3.2.15rc11', previous_mode: 'rc', previous_target: '3.2.15-rc.11', previous_runtime: '3.2.15rc11', previous_url: rc11Url,
  });
  assert.deepEqual(liveUpdatePlan('v3.2.15', v15Url, 'gh-v3.2.15rc12', rc12Url), {
    mode: 'stable', check_action: 'rc_explicit_check', target: '3.2.15', runtime: '3.2.15', url: v15Url,
    previous_tag: 'gh-v3.2.15rc12', previous_mode: 'rc', previous_target: '3.2.15-rc.12', previous_runtime: '3.2.15rc12', previous_url: rc12Url,
  });
  assert.throws(() => liveUpdatePlan('gh-v3.2.15rc11', rc11Url, 'gh-v3.2.15rc12', rc12Url), { message: 'target_not_forward_from_previous' });
  assert.throws(() => liveUpdatePlan('gh-v3.2.15rc12', rc12Url, 'v3.2.15', v15Url), { message: 'target_not_forward_from_previous' });
  assert.throws(() => liveUpdatePlan('gh-v3.2.15rc12', rc12Url, 'v3.2.14', rc11Url), { message: 'invalid_release_asset_input' });
});

test('CDP rc_explicit_check supports both RC->RC and RC->stable on Test channel', async () => {
  const t0 = Date.parse('2026-12-23T02:00:00Z');
  for (const [channel, offer] of [['rc', '3.2.15rc12'], ['stable', '3.2.15']]) {
    const parsed = parseCliArgs([
      '--port', '9222',
      '--action', 'install',
      '--channel', channel,
      '--check-action', 'rc_explicit_check',
      '--current-version', '3.2.15rc11',
      '--target-version', offer,
      '--seconds', '30',
      `--previous-check=${t0}`,
    ]);
    const dom = createFakeDom({
      currentText: '3.2.15rc11',
      prereleases: 'true',
      checkedAt: '2026-12-23T02:00:00Z',
      onCheckClick: (s) => {
        s.status = 'available';
        s.offerText = offer;
        s.checkedAt = '2026-12-23T02:00:04Z';
      },
    });
    const clock = createClock(t0 + 2000);
    const receipt = await runPanelSession(parsed, { evaluate: dom.evaluate, now: clock.now, sleep: clock.sleep });
    assert.equal(receipt.ok, true);
    assert.equal(receipt.channel, channel);
    assert.equal(receipt.check_action, 'rc_explicit_check');
    assert.equal(receipt.check_clicked, true);
    assert.equal(receipt.prerelease_opt_in, false);
    assert.equal(receipt.prereleases, true);
    assert.equal(receipt.offered, offer);
    assert.equal(receipt.update_clicked, true);
    assert.equal(dom.checkClicks, 1);
    assert.equal(dom.updateClicks, 1);
  }
});

test('CDP workbench readiness validates loopback origin and waits past BootSkeleton and migrating gate', async () => {
  assert.equal(isExpectedWorkbenchOrigin('http://127.0.0.1:5123'), true);
  assert.equal(isExpectedWorkbenchOrigin('http://127.0.0.1:5123/'), false);
  assert.equal(isExpectedWorkbenchOrigin('http://tauri.localhost'), false);
  assert.equal(isExpectedWorkbenchOrigin('https://127.0.0.1:5123'), false);
  assert.equal(isExpectedWorkbenchUrl('http://127.0.0.1:5123/', 'http://127.0.0.1:5123'), true);
  assert.equal(isExpectedWorkbenchUrl('http://127.0.0.1:5123/setup', 'http://127.0.0.1:5123'), true);
  assert.equal(isExpectedWorkbenchUrl('http://tauri.localhost/', 'http://127.0.0.1:5123'), false);

  const parsed = parseCliArgs([
    '--port', '9222',
    '--action', 'workbench',
    '--current-version', '3.2.15rc12',
    '--seconds', '25',
    '--origin', 'http://127.0.0.1:5123',
  ]);
  assert.equal(parsed.action, 'workbench');
  assert.equal(parsed.origin, 'http://127.0.0.1:5123');
  assert.throws(() => parseCliArgs([
    '--port', '9222', '--action', 'workbench', '--current-version', '3.2.15rc12', '--seconds', '25',
  ]), { message: 'cdp_invalid_action' });
  assert.throws(() => parseCliArgs([
    '--port', '9222', '--action', 'account', '--current-version', '3.2.15rc12', '--seconds', '25', '--origin', 'http://127.0.0.1:5123',
  ]), { message: 'cdp_invalid_action' });

  const expr = buildWorkbenchExpression('http://127.0.0.1:5123');
  const states = [
    { href: 'http://tauri.localhost/', ready: 'complete', ver: 1, busy: false, main: true },
    { href: 'http://127.0.0.1:5123/', ready: 'interactive', ver: 1, busy: false, main: true },
    { href: 'http://127.0.0.1:5123/', ready: 'complete', ver: 1, busy: true, main: true },
    { href: 'http://127.0.0.1:5123/', ready: 'complete', ver: 1, busy: false, main: true },
  ];
  let idx = 0;
  const evaluate = async (code) => {
    assert.equal(code, expr);
    const cur = states[Math.min(idx++, states.length - 1)];
    const fn = new Function('location', 'document', 'window', `return ${code};`);
    return fn(
      { href: cur.href },
      {
        visibilityState: 'visible',
        readyState: cur.ready,
        querySelector: (sel) => {
          if (sel.includes('aria-busy')) return cur.busy ? {} : null;
          if (sel === 'main') return cur.main ? {} : null;
          return null;
        },
      },
      { __AVIBE_DESKTOP_CLIENT_VERSION__: cur.ver },
    );
  };
  const clock = createClock(1000);
  const receipt = await runPanelSession(parsed, { evaluate, now: clock.now, sleep: clock.sleep });
  assert.deepEqual(receipt, { ok: true, workbench_ready: true });
  assert.equal(idx, 4);
});

test('parseLiveScenario admits only update and rollback, defaults empty to update, and CLI binds scenario cleanly', () => {
  assert.equal(parseLiveScenario(undefined), 'update');
  assert.equal(parseLiveScenario(''), 'update');
  assert.equal(parseLiveScenario('update'), 'update');
  assert.equal(parseLiveScenario('rollback'), 'rollback');
  for (const invalid of ['ROLLBACK', 'rollback ', 'both', 'update;id']) {
    assert.throws(() => parseLiveScenario(invalid), { message: 'invalid_live_scenario' });
  }

  const targetScript = resolve(dirname(fileURLToPath(import.meta.url)), 'target.mjs');
  const rc23Url = 'https://github.com/avibe-bot/avibe/releases/download/gh-v3.2.15rc23/Avibe_3.2.15-rc.23_x86_64-pc-windows-msvc.exe';
  const rc24Url = 'https://github.com/avibe-bot/avibe/releases/download/gh-v3.2.15rc24/Avibe_3.2.15-rc.24_x86_64-pc-windows-msvc.exe';
  const out = JSON.parse(execFileSync(process.execPath, [targetScript], {
    env: {
      ...process.env,
      LIVE_SCENARIO: 'rollback',
      LIVE_PREVIOUS_TAG: 'gh-v3.2.15rc23',
      LIVE_PREVIOUS_URL: rc23Url,
      LIVE_TARGET_TAG: 'gh-v3.2.15rc24',
      LIVE_TARGET_URL: rc24Url,
    },
    encoding: 'utf8',
  }));
  assert.equal(out.scenario, 'rollback');
  assert.equal(out.check_action, 'rc_explicit_check');
  assert.equal(out.previous_runtime, '3.2.15rc23');
  assert.equal(out.runtime, '3.2.15rc24');

  assert.throws(
    () => execFileSync(process.execPath, [targetScript], {
      env: {
        ...process.env,
        LIVE_SCENARIO: 'bogus',
        LIVE_PREVIOUS_TAG: 'gh-v3.2.15rc23',
        LIVE_PREVIOUS_URL: rc23Url,
        LIVE_TARGET_TAG: 'gh-v3.2.15rc24',
        LIVE_TARGET_URL: rc24Url,
      },
      encoding: 'utf8',
    }),
    (err) => err.status === 1 && JSON.parse(err.stdout).reason === 'invalid_live_scenario',
  );
});

test('CDP panel expression recognizes rolled-back status without treating it as an install terminal status', async () => {
  const dom = createFakeDom({
    currentText: '3.2.15rc23',
    status: 'rolled-back',
    prereleases: 'true',
    autoUpdate: 'false',
  });
  const panel = await dom.evaluate(buildPanelExpression('updates'));
  assert.equal(panel.current, '3.2.15rc23');
  assert.equal(panel.status, 'rolled-back');
  assert.equal(panel.bridge_error, false);
  // Rolled-back is observed cleanly by verify, but never treated as a completed install check receipt.
  assert.equal(panel.offered, null);
});
