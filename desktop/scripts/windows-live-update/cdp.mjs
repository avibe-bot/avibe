// Narrow update path adapted from the hosted signed probe in #3785.
// Actual installed WebView2 automation. No direct Tauri invoke, screenshots,
// external packages, browser replacement, or installed-code modification.
import { parseArgs } from 'node:util';

const { values } = parseArgs({ options: {
  port: { type: 'string' }, origin: { type: 'string' }, action: { type: 'string' },
  'current-version': { type: 'string' }, 'target-version': { type: 'string' },
} });
const origin = new URL(values.origin);
if (origin.protocol !== 'http:' || origin.hostname !== '127.0.0.1' || origin.username || origin.password) {
  throw new Error('fixture_loopback_origin_required');
}
if (!['update-start', 'update-verify'].includes(values.action)) throw new Error('cdp_action_required');
const validVersion = /^3\.\d{1,4}\.\d{1,4}(?:rc[1-9]\d{0,3})?$/;
if (!validVersion.test(values['current-version'] ?? '')) throw new Error('update_current_version_required');
if (values.action === 'update-start' && !validVersion.test(values['target-version'] ?? '')) throw new Error('update_target_version_required');
let lastPanel;
const cleanVersion = (value) => validVersion.test(value ?? '') ? value : null;
const pause = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
let socket;
let nextId = 1;
const pending = new Map();
function command(method, params) {
  const id = nextId++;
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => { pending.delete(id); reject(new Error('cdp_command_timeout')); }, 5000);
    pending.set(id, { resolve, reject, timer });
    socket.send(JSON.stringify({ id, method, params }));
  });
}
async function evaluate(expression) {
  const answer = await command('Runtime.evaluate', { expression, returnByValue: true, awaitPromise: true });
  if (answer.exceptionDetails) throw new Error('cdp_evaluation_failed');
  return answer.result?.value;
}
async function navigateTo(url) {
  await command('Page.enable', {});
  const navigation = await command('Page.navigate', { url });
  if (navigation.errorText || !navigation.loaderId) throw new Error('cdp_navigation_unproven');
  const deadline = Date.now() + 20000;
  while (Date.now() < deadline) {
    const tree = await command('Page.getFrameTree', {});
    if (tree.frameTree?.frame?.loaderId === navigation.loaderId) {
      try { if (await evaluate('document.readyState === "complete"')) return; } catch { /* new execution context */ }
    }
    await pause(100);
  }
  throw new Error('cdp_navigation_not_complete');
}
async function updatePanel() {
  const current = values['current-version'];
  const targetVersion = values['target-version'];
  const normalize = (text) => text.trim().replace(/^v/, '').replace(/-rc\./, 'rc');
  await navigateTo(origin.origin + '/');
  let opened = false;
  const deadline = Date.now() + 100000;
  while (Date.now() < deadline) {
    try {
      opened = await evaluate(`(() => {
        const normalize = ${normalize.toString()};
        const buttons = [...document.querySelectorAll('button[aria-controls]')]
          .filter(e => e.getClientRects().length && normalize(e.textContent ?? '') === ${JSON.stringify(current)});
        if (buttons.length !== 1) return false;
        buttons[0].click(); return true;
      })()`);
    } catch { /* Wait for the actual Workbench, not its navigation placeholder. */ }
    if (opened) break;
    await pause(250);
  }
  if (!opened) throw new Error('update_version_badge_click_unproven');
  const panelExpression = `(() => {
    const workbench = location.origin === ${JSON.stringify(origin.origin)};
    const trusted = location.origin === 'http://tauri.localhost' && location.pathname === '/account/index.html';
    if (!workbench && !trusted) return null;
    const panels = [...document.querySelectorAll('[data-update-panel]')].filter(e => e.getClientRects().length);
    if (panels.length !== 1) return null;
    const panel = panels[0];
    const normalize = ${normalize.toString()};
    const label = [...panel.querySelectorAll('span')].find(e => e.textContent.trim() === 'Current version');
    const current = label?.nextElementSibling?.textContent;
    const offered = panel.querySelector('a[href*="/releases/"] span')?.textContent;
    const setting = name => panel.querySelector('[role="switch"][aria-label="' + name + '"]');
    const state = element => element?.getAttribute('aria-checked') === 'true' ? true : element?.getAttribute('aria-checked') === 'false' ? false : null;
    const check = panel.querySelector('button[aria-label="Check for updates"]');
    const prerelease = setting('Get pre-release updates');
    return { panel_view: trusted ? 'trusted_shell' : 'workbench', current: current ? normalize(current) : null, offered: offered ? normalize(offered) : null,
      status: panel.getAttribute('data-update-status'), checked_at: panel.querySelector('time[datetime]')?.getAttribute('datetime') ?? null,
      bridge_error: trusted && !!document.querySelector('[role="alert"]'), auto_update: state(setting('Update automatically')),
      prereleases: state(prerelease), prerelease_enabled: !!prerelease && !prerelease.disabled && !!prerelease.getClientRects().length,
      check_enabled: !!check && !check.disabled && !!check.getClientRects().length };
  })()`;
  let state;
  while (Date.now() < deadline) {
    try { state = await evaluate(panelExpression); } catch { state = null; }
    if (state?.current === current && typeof state.auto_update === 'boolean' && typeof state.prereleases === 'boolean') break;
    await pause(250);
  }
  if (state?.current !== current) throw new Error('update_current_version_row_unproven');
  if (typeof state.auto_update !== 'boolean' || typeof state.prereleases !== 'boolean') throw new Error('update_settings_unreadable');
  if (state.bridge_error) throw new Error('update_bridge_request_failed');
  // Value-free record of what the panel actually showed at each step.
  const shown = (s) => s ? { panel_view: s.panel_view, current: cleanVersion(s.current), offered: cleanVersion(s.offered),
    status: ['current', 'available', 'check-failed', 'update-failed', 'checking', 'not-checked', 'disabled', 'unknown', 'downloading', 'installing'].includes(s.status) ? s.status : 'other',
    checked_at: /^\d{4}-\d{2}-\d{2}T[0-9:.+Z-]+$/.test(s.checked_at ?? '') ? s.checked_at : null,
    auto_update: s.auto_update, prereleases: s.prereleases, prerelease_enabled: s.prerelease_enabled, check_enabled: s.check_enabled } : null;
  const steps = { opened: shown(state), prerelease_switch_clicked: false };
  lastPanel = steps.opened;
  if (values.action === 'update-verify') return { ok: true, steps, ...lastPanel };
  if (state.auto_update !== false || state.prereleases !== false) throw new Error('update_fresh_preferences_unproven');
  const automatic = false;
  // The Workbench renders old/current status while its first refresh still
  // disables the controls. Wait for the actual switch and Check to be enabled.
  while (!state?.prerelease_enabled || !state.check_enabled) {
    if (Date.now() >= deadline) throw new Error('update_prerelease_or_check_disabled');
    await pause(250);
    state = await evaluate(panelExpression);
    lastPanel = shown(state);
    if (state?.bridge_error) throw new Error('update_bridge_request_failed');
  }
  const toggled = await evaluate(`(() => {
    const fresh = ${panelExpression};
    if (!fresh || !fresh.prerelease_enabled || !fresh.check_enabled || fresh.current !== ${JSON.stringify(current)} ||
        fresh.prereleases !== false || fresh.auto_update !== false) return false;
    const controls = [...document.querySelectorAll('[data-update-panel] [role="switch"][aria-label="Get pre-release updates"]')].filter(e => e.getClientRects().length);
    if (controls.length !== 1) return false;
    controls[0].click(); return true;
  })()`);
  if (!toggled) throw new Error('update_prerelease_switch_click_unproven');
  steps.prerelease_switch_clicked = true;
  while (Date.now() < deadline) {
    state = await evaluate(panelExpression);
    lastPanel = shown(state);
    if (state?.check_enabled && state.prereleases) break;
    await pause(250);
  }
  if (!state?.check_enabled || !state.prereleases) throw new Error('update_test_channel_check_unavailable');
  if (state.auto_update !== automatic) throw new Error('update_auto_setting_changed');
  const previousReceipt = state.checked_at;
  // A timestamp may have only second precision (including the channel-change
  // check). Keep the explicit Check distinguishable from that previous receipt.
  await pause(1100);
  const checked = await evaluate(`(() => {
    const e = document.querySelector('[data-update-panel] button[aria-label="Check for updates"]');
    if (!e || e.disabled || !e.getClientRects().length) return false;
    e.click(); return true;
  })()`);
  if (!checked) throw new Error('update_check_click_unproven');
  await pause(250);
  while (Date.now() < deadline) {
    state = await evaluate(panelExpression);
    lastPanel = shown(state);
    if (state?.bridge_error) throw new Error('update_bridge_request_failed');
    if (state && ['check-failed', 'update-failed', 'disabled', 'unknown'].includes(state.status)) throw new Error('update_check_failed');
    if (state?.check_enabled && ['current', 'available'].includes(state.status) && state.checked_at && state.checked_at !== previousReceipt) break;
    await pause(250);
  }
  if (!state?.check_enabled || !['current', 'available'].includes(state.status) || !state.checked_at || state.checked_at === previousReceipt) throw new Error('update_fresh_check_receipt_unproven');
  if (state.auto_update !== automatic) throw new Error('update_auto_setting_changed');
  steps.after_check = shown(state);
  if (state.status !== 'available' || state.offered !== targetVersion) throw new Error('update_target_not_discoverable');
  const receipt = await evaluate(`(() => {
    // No asynchronous gap between reading this offer and clicking its handler.
    const fresh = ${panelExpression};
    if (!fresh || fresh.bridge_error || fresh.current !== ${JSON.stringify(current)} ||
        fresh.offered !== ${JSON.stringify(targetVersion)} || fresh.status !== 'available' ||
        fresh.auto_update !== ${JSON.stringify(automatic)} || !fresh.prereleases ||
        fresh.checked_at !== ${JSON.stringify(state.checked_at)}) return {clicked: false, reason: 'update_offer_changed_before_click'};
    const panels = [...document.querySelectorAll('[data-update-panel]')].filter(e => e.getClientRects().length);
    if (panels.length !== 1) return {clicked: false, reason: 'update_button_click_unproven'};
    const buttons = [...panels[0].querySelectorAll('button')]
      .filter(e => e.textContent.trim() === 'Update' && !e.disabled && e.getClientRects().length);
    if (buttons.length !== 1) return {clicked: false, reason: 'update_button_click_unproven'};
    buttons[0].click(); return {clicked: true, state: fresh};
  })()`);
  if (!receipt.clicked) throw new Error(receipt.reason);
  steps.at_update_click = shown(receipt.state);
  return { ok: true, badge_clicked: true, check_clicked: true, fresh_check: true, update_clicked: true, steps, ...shown(receipt.state) };
}
try {
  let target;
  const attachDeadline = Date.now() + 25000;
  do {
    let targets;
    try {
      const response = await fetch(`http://127.0.0.1:${Number(values.port)}/json/list`, { signal: AbortSignal.timeout(3000) });
      if (response.ok) targets = await response.json();
    } catch { /* CDP may still be opening while the installed shell boots. */ }
    // The HTTP service can answer before the shell leaves its bootstrap page.
    const workbenches = Array.isArray(targets) ? targets.filter((item) => item.type === 'page' && item.url.startsWith(origin.origin + '/')) : [];
    if (workbenches.length > 1) throw new Error('cdp_workbench_target_ambiguous');
    if (workbenches.length === 1) { [target] = workbenches; break; }
    await pause(250);
  } while (Date.now() < attachDeadline);
  if (!target) throw new Error('cdp_workbench_target_missing');
  const endpoint = new URL(target.webSocketDebuggerUrl);
  if (endpoint.protocol !== 'ws:' || !['127.0.0.1', 'localhost', '[::1]'].includes(endpoint.hostname) || Number(endpoint.port) !== Number(values.port)) {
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
    pending.delete(message.id); clearTimeout(request.timer);
    if (message.error) request.reject(new Error('cdp_protocol_error'));
    else request.resolve(message.result);
  });
  console.log(JSON.stringify(await updatePanel()));
} catch (error) {
  const reason = typeof error.message === 'string' && /^[a-z][a-z0-9_]+$/.test(error.message) ? error.message : 'cdp_fixture_failed';
  console.log(JSON.stringify({ ok: false, reason, last_panel: lastPanel ?? null }));
  process.exitCode = 1;
} finally {
  for (const request of pending.values()) clearTimeout(request.timer);
  socket?.close();
}
