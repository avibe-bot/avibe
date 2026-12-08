// Read and exercise only the installed shell's native-owned Account/Updates
// documents. Never navigate them, invoke Tauri commands or write updater state.
import { parseArgs } from 'node:util';

const versionComponent = '(?:0|[1-9][0-9]{0,3})';
const stableVersionSource = `${versionComponent}\\.${versionComponent}\\.${versionComponent}`;
const rcVersionSource = `3\\.${versionComponent}\\.${versionComponent}rc[1-9][0-9]{0,3}`;
export const stableVersionPattern = new RegExp(`^${stableVersionSource}$`);
export const rcVersionPattern = new RegExp(`^${rcVersionSource}$`);
export const runtimeVersionPattern = new RegExp(`^(?:${stableVersionSource}|${rcVersionSource})$`);
export const STABLE_CHECK_CONTROL = 'Trusted Desktop panel > Check for updates';
export const terminalStatuses = ['current', 'available', 'check-failed', 'update-failed', 'disabled', 'cutover-hold'];

const knownStatuses = [...terminalStatuses, 'checking', 'not-checked', 'downloading', 'installing'];
const rfc3339Pattern = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$/;
const SECOND_SEPARATION_MS = 1100;

function matchPanelVersion(text, pattern) {
  if (typeof text !== 'string') return null;
  const normalized = text.trim().replace(/^v/, '').replace(/-rc\./, 'rc');
  return pattern.test(normalized) ? normalized : null;
}

export function parsePanelVersion(text) {
  return matchPanelVersion(text, runtimeVersionPattern);
}

export function isExpectedUrl(raw, expectedView) {
  try {
    const url = new URL(raw);
    return url.origin === 'http://tauri.localhost' && url.pathname === '/account/index.html' &&
      url.searchParams.get('view') === expectedView && !url.username && !url.password && !url.hash;
  } catch { return false; }
}

export function parseCliArgs(args = process.argv.slice(2)) {
  const { values } = parseArgs({
    args,
    options: {
      port: { type: 'string' },
      action: { type: 'string' },
      channel: { type: 'string' },
      seconds: { type: 'string' },
      'current-version': { type: 'string' },
      'target-version': { type: 'string' },
      'previous-check': { type: 'string' },
    },
  });
  const { action, channel } = values;
  const current = values['current-version'];
  const offer = values['target-version'];
  const port = Number(values.port);
  const seconds = Number(values.seconds);
  const previousCheck = Number(values['previous-check'] ?? 0);
  if (!Number.isInteger(port) || port < 1 || port > 65535 ||
      !Number.isInteger(seconds) || seconds < 1 || seconds > 100 ||
      !Number.isFinite(previousCheck) || previousCheck < 0) {
    throw new Error('cdp_invalid_bounds');
  }
  if (!['account', 'verify', 'install'].includes(action) || !runtimeVersionPattern.test(current ?? '')) {
    throw new Error('cdp_invalid_action');
  }
  if (action === 'install') {
    if (channel !== 'stable' && channel !== 'rc') throw new Error('cdp_invalid_action');
    const offerPattern = channel === 'stable' ? stableVersionPattern : rcVersionPattern;
    if (!offerPattern.test(offer ?? '')) throw new Error('cdp_invalid_action');
  } else if (channel !== undefined) {
    throw new Error('cdp_invalid_action');
  }
  return { port, action, channel: channel ?? null, current, offer: offer ?? null, seconds, previousCheck };
}

export function buildPanelExpression(view) {
  return `(() => {
    if (!(${isExpectedUrl.toString()})(location.href, ${JSON.stringify(view)}) || document.visibilityState !== 'visible') return null;
    const visible = e => !!e?.getClientRects().length;
    const enabled = e => visible(e) && !e.disabled;
    const main = document.querySelector('main[aria-busy="false"]');
    const loaded = !!main && [...document.querySelectorAll('header button')].some(e => enabled(e) && e.textContent.trim() === 'Back to Workbench');
    if (${JSON.stringify(view)} === 'account') return { account_ready: loaded && visible(main?.querySelector('[data-account-login]')) };
    const panels = [...document.querySelectorAll('[data-update-panel]:not([data-update-subjects])')].filter(visible);
    if (panels.length !== 1) return null;
    const panel = panels[0];
    const version = text => (${matchPanelVersion.toString()})(text, ${runtimeVersionPattern});
    const status = panel.getAttribute('data-update-status');
    const stamp = panel.querySelector('time[datetime]')?.getAttribute('datetime');
    const stampMs = Date.parse(stamp ?? '');
    const validStamp = ${rfc3339Pattern}.test(stamp ?? '') && Number.isFinite(stampMs) && stampMs > 0;
    const setting = name => panel.querySelector('[role="switch"][aria-label="' + name + '"]')?.getAttribute('aria-checked');
    const flag = value => value === 'true' ? true : value === 'false' ? false : null;
    const label = [...panel.querySelectorAll('span')].find(e => e.textContent.trim() === 'Current version');
    const offerText = panel.querySelector('a[href*="/releases/"] span')?.textContent;
    const checkButtons = [...panel.querySelectorAll('button[aria-label="Check for updates"]')].filter(visible);
    const bridgeError = [...(main?.querySelectorAll('[role="alert"]') ?? [])].some(e => !panel.contains(e));
    return {
      panel_view: 'trusted_shell',
      loaded,
      current: version(label?.nextElementSibling?.textContent),
      offered: version(offerText),
      offered_present: !!(offerText && offerText.trim()),
      status: ${JSON.stringify(knownStatuses)}.includes(status) ? status : 'other',
      checked_at: validStamp ? stamp : null,
      checked_at_ms: validStamp ? stampMs : null,
      bridge_error: bridgeError,
      check_enabled: checkButtons.length === 1 && !checkButtons[0].disabled,
      prereleases: flag(setting('Get pre-release updates')),
      auto_update: flag(setting('Update automatically')),
    };
  })()`;
}

export function buildCheckClickExpression(current) {
  const readPanel = buildPanelExpression('updates');
  return `(() => {
    const fresh = ${readPanel};
    if (!fresh) return { ok: false, reason: 'stable_check_not_actionable', panel: null };
    if (fresh.bridge_error) return { ok: false, reason: 'update_bridge_request_failed', panel: fresh };
    if (fresh.prereleases !== false) return { ok: false, reason: 'update_stable_channel_not_observed', panel: fresh };
    if (fresh.auto_update !== false) return { ok: false, reason: 'update_auto_setting_changed', panel: fresh };
    if (!fresh.loaded || fresh.current !== ${JSON.stringify(current)} || !fresh.check_enabled) {
      return { ok: false, reason: 'stable_check_not_actionable', panel: fresh };
    }
    const visible = e => !!e?.getClientRects().length;
    const panels = [...document.querySelectorAll('[data-update-panel]:not([data-update-subjects])')].filter(visible);
    if (panels.length !== 1) return { ok: false, reason: 'stable_check_not_actionable', panel: fresh };
    const buttons = [...panels[0].querySelectorAll('button[aria-label="Check for updates"]')].filter(visible);
    if (buttons.length !== 1 || buttons[0].disabled) {
      return { ok: false, reason: 'stable_check_not_actionable', panel: fresh };
    }
    const baseline_ms = Number.isFinite(fresh.checked_at_ms) ? fresh.checked_at_ms : 0;
    buttons[0].click();
    return { ok: true, clicked: true, baseline_ms, baseline_checked_at: fresh.checked_at, panel: fresh };
  })()`;
}

export function buildUpdateClickExpression({ current, offer, expectedPrereleases, checkedAt, checkedAtMs }) {
  const readPanel = buildPanelExpression('updates');
  return `(() => {
    const fresh = ${readPanel};
    if (!fresh?.loaded || !fresh.check_enabled || fresh.bridge_error ||
        fresh.current !== ${JSON.stringify(current)} || fresh.offered !== ${JSON.stringify(offer)} ||
        fresh.status !== 'available' || fresh.prereleases !== ${JSON.stringify(expectedPrereleases)} ||
        fresh.auto_update !== false || fresh.checked_at !== ${JSON.stringify(checkedAt)} ||
        fresh.checked_at_ms !== ${JSON.stringify(checkedAtMs)}) return false;
    const visible = e => !!e?.getClientRects().length;
    const panels = [...document.querySelectorAll('[data-update-panel]:not([data-update-subjects])')].filter(visible);
    if (panels.length !== 1) return false;
    const buttons = [...panels[0].querySelectorAll('button')]
      .filter(e => e.textContent.trim() === 'Update' && !e.disabled && visible(e));
    if (buttons.length !== 1) return false;
    buttons[0].click();
    return true;
  })()`;
}

export async function runPanelSession(config, {
  evaluate,
  now = Date.now,
  sleep = (ms) => new Promise((r) => setTimeout(r, ms)),
  deadline = now() + 1000 * config.seconds,
}) {
  const { action, channel, current, offer, previousCheck } = config;
  const view = action === 'account' ? 'account' : 'updates';
  const panelExpression = buildPanelExpression(view);
  const pause = () => sleep(250);
  const stateRef = { lastPanel: null, checkClicked: false, checkBaselineMs: null };

  const fail = (reason) => {
    const error = new Error(reason);
    error.cdpState = { ...stateRef };
    throw error;
  };

  if (action === 'account') {
    while (now() < deadline) {
      const state = await evaluate(panelExpression);
      if (state?.account_ready) return { ok: true, account_ready: true };
      await pause();
    }
    fail('cdp_trusted_account_not_ready');
  }

  if (action === 'verify') {
    while (now() < deadline) {
      const state = await evaluate(panelExpression);
      if (state) {
        stateRef.lastPanel = state;
        if (state.bridge_error) fail('update_bridge_request_failed');
        const ready = state.loaded && state.current === current && state.check_enabled &&
          typeof state.prereleases === 'boolean' && typeof state.auto_update === 'boolean';
        if (ready) return { ok: true, ...state };
      }
      await pause();
    }
    fail('cdp_trusted_updates_not_ready');
  }

  const expectedPrereleases = channel === 'rc';
  let baselineMs = previousCheck;

  if (channel === 'stable') {
    // Wait only while an in-flight automatic check settles; fail closed immediately
    // if the trusted panel, preferences, or Check control are not actionable.
    let preState = null;
    while (now() < deadline) {
      const state = await evaluate(panelExpression);
      if (!state) fail('stable_check_not_actionable');
      stateRef.lastPanel = state;
      if (state.bridge_error) fail('update_bridge_request_failed');
      if (state.prereleases !== false) fail('update_stable_channel_not_observed');
      if (state.auto_update !== false) fail('update_auto_setting_changed');
      if (state.status === 'checking' && state.loaded && state.current === current) {
        await pause();
        continue;
      }
      if (!state.loaded || state.current !== current || !state.check_enabled) {
        fail('stable_check_not_actionable');
      }
      preState = state;
      break;
    }
    if (!preState) fail('stable_check_not_actionable');

    if (Number.isFinite(preState.checked_at_ms)) {
      const waitMs = preState.checked_at_ms + SECOND_SEPARATION_MS - now();
      if (waitMs > 0) await sleep(Math.min(waitMs, SECOND_SEPARATION_MS));
    }
    if (now() >= deadline) fail('stable_check_not_actionable');

    const clickResult = await evaluate(buildCheckClickExpression(current));
    if (clickResult?.panel) stateRef.lastPanel = clickResult.panel;
    if (!clickResult || clickResult.ok !== true || clickResult.clicked !== true) {
      fail(typeof clickResult?.reason === 'string' ? clickResult.reason : 'stable_explicit_check_unproven');
    }
    const preClickMs = Number.isFinite(clickResult.baseline_ms) ? clickResult.baseline_ms : 0;
    baselineMs = Math.max(previousCheck, preClickMs);
    stateRef.checkClicked = true;
    stateRef.checkBaselineMs = baselineMs;
  }

  let freshState = null;
  while (now() < deadline) {
    const state = await evaluate(panelExpression);
    if (state) {
      stateRef.lastPanel = state;
      if (state.bridge_error) fail('update_bridge_request_failed');
      const ready = state.loaded && state.current === current && state.check_enabled &&
        typeof state.prereleases === 'boolean' && typeof state.auto_update === 'boolean';
      const hasFreshReceipt = ready && !!state.checked_at && Number.isFinite(state.checked_at_ms) &&
        state.checked_at_ms > 0 && state.checked_at_ms > baselineMs && terminalStatuses.includes(state.status);
      if (hasFreshReceipt) {
        if (state.prereleases === expectedPrereleases && state.auto_update === false) {
          freshState = state;
          break;
        }
        if (channel === 'stable') {
          if (state.prereleases !== false) fail('update_stable_channel_not_observed');
          if (state.auto_update !== false) fail('update_auto_setting_changed');
        }
      }
    }
    await pause();
  }

  if (!freshState) {
    if (stateRef.lastPanel?.prereleases !== expectedPrereleases) {
      fail(expectedPrereleases ? 'update_test_channel_not_observed' : 'update_stable_channel_not_observed');
    }
    if (stateRef.lastPanel?.auto_update !== false) fail('update_auto_setting_changed');
    fail('update_fresh_check_receipt_unproven');
  }

  if (['check-failed', 'update-failed', 'disabled'].includes(freshState.status)) fail('update_check_failed');
  if (freshState.status === 'cutover-hold') fail('update_held_by_cutover');
  if (freshState.status !== 'available') fail('update_offer_absent');
  if (freshState.offered !== offer) {
    fail(freshState.offered !== null || freshState.offered_present ? 'update_wrong_offer' : 'update_offer_absent');
  }

  // Same document, preferences, offer, and completed check receipt, verified in the same evaluation as the only Update click.
  const clicked = await evaluate(buildUpdateClickExpression({
    current,
    offer,
    expectedPrereleases,
    checkedAt: freshState.checked_at,
    checkedAtMs: freshState.checked_at_ms,
  }));
  if (clicked !== true) fail('update_button_or_exact_offer_changed');

  if (channel === 'stable') {
    return {
      ok: true,
      channel: 'stable',
      check_action: 'stable_explicit_check',
      check_clicked: true,
      check_via: STABLE_CHECK_CONTROL,
      prerelease_opt_in: false,
      check_baseline_ms: baselineMs,
      update_clicked: true,
      ...freshState,
    };
  }
  return {
    ok: true,
    channel: 'rc',
    check_action: 'prerelease_opt_in',
    prerelease_opt_in: true,
    update_clicked: true,
    ...freshState,
  };
}

async function main() {
  let socket;
  const pending = new Map();
  let nextId = 1;
  try {
    const config = parseCliArgs();
    const view = config.action === 'account' ? 'account' : 'updates';
    const deadline = Date.now() + 1000 * config.seconds;
    const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

    let target;
    while (Date.now() < deadline) {
      let targets;
      try {
        const response = await fetch(`http://127.0.0.1:${config.port}/json/list`, { signal: AbortSignal.timeout(3000), redirect: 'error' });
        if (response.ok) targets = await response.json();
      } catch { /* A new native WebView may not be listed yet. */ }
      const matches = Array.isArray(targets) ? targets.filter(t => t.type === 'page' && isExpectedUrl(t.url, view)) : [];
      if (matches.length > 1) throw new Error('cdp_trusted_target_ambiguous');
      if (matches.length === 1) { [target] = matches; break; }
      await sleep(250);
    }
    if (!target) throw new Error(`cdp_trusted_${view}_target_missing`);
    const endpoint = new URL(target.webSocketDebuggerUrl);
    if (endpoint.protocol !== 'ws:' || !['127.0.0.1', 'localhost', '[::1]'].includes(endpoint.hostname) ||
        Number(endpoint.port) !== config.port || endpoint.username || endpoint.password) {
      throw new Error('cdp_endpoint_not_local');
    }
    socket = new WebSocket(endpoint);
    await new Promise((resolve, reject) => {
      const timer = setTimeout(() => reject(new Error('cdp_attach_timeout')), 5000);
      socket.addEventListener('open', () => { clearTimeout(timer); resolve(); }, { once: true });
      socket.addEventListener('error', () => { clearTimeout(timer); reject(new Error('cdp_attach_failed')); }, { once: true });
    });
    socket.addEventListener('message', ({ data }) => {
      const message = JSON.parse(data);
      const request = pending.get(message.id);
      if (!request) return;
      pending.delete(message.id);
      clearTimeout(request.timer);
      if (message.error || message.result?.exceptionDetails) request.reject(new Error('cdp_evaluation_failed'));
      else request.resolve(message.result?.result?.value);
    });

    const evaluate = (expression) => {
      const id = nextId++;
      return new Promise((resolve, reject) => {
        const timer = setTimeout(() => { pending.delete(id); reject(new Error('cdp_command_timeout')); }, 5000);
        pending.set(id, { resolve, reject, timer });
        socket.send(JSON.stringify({ id, method: 'Runtime.evaluate', params: { expression, returnByValue: true } }));
      });
    };

    console.log(JSON.stringify(await runPanelSession(config, { evaluate, now: Date.now, sleep, deadline })));
  } catch (error) {
    const reason = typeof error.message === 'string' && /^[a-z][a-z0-9_]+$/.test(error.message) ? error.message : 'cdp_journey_failed';
    const cdpState = error.cdpState ?? {};
    const failure = { ok: false, reason, last_panel: cdpState.lastPanel ?? null };
    if (cdpState.checkClicked) {
      failure.check_clicked = true;
      failure.check_via = STABLE_CHECK_CONTROL;
      failure.prerelease_opt_in = false;
      failure.check_baseline_ms = cdpState.checkBaselineMs;
    }
    console.log(JSON.stringify(failure));
    process.exitCode = 1;
  } finally {
    for (const request of pending.values()) clearTimeout(request.timer);
    socket?.close();
  }
}

if (import.meta.main) {
  await main();
}
