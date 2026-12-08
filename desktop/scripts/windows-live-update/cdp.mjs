// Read and exercise only the installed shell's native-owned Account/Updates
// documents. Never navigate them, invoke Tauri commands or write updater state.
import { parseArgs } from 'node:util';

const { values } = parseArgs({ options: {
  port: { type: 'string' }, action: { type: 'string' }, 'seconds': { type: 'string' },
  'current-version': { type: 'string' }, 'target-version': { type: 'string' }, 'previous-check': { type: 'string' },
} });
const validVersion = /^3\.\d{1,4}\.\d{1,4}(?:rc[1-9]\d{0,3})?$/;
const { action } = values;
const current = values['current-version'];
const offer = values['target-version'];
const port = Number(values.port);
const seconds = Number(values.seconds);
if (!Number.isInteger(port) || port < 1 || port > 65535 || !Number.isInteger(seconds) || seconds < 1 || seconds > 100) throw new Error('cdp_invalid_bounds');
if (!['account', 'verify', 'install'].includes(action) || !validVersion.test(current ?? '') || (action === 'install' && !validVersion.test(offer ?? ''))) throw new Error('cdp_invalid_action');
const previousCheck = Number(values['previous-check'] ?? 0);
const view = action === 'account' ? 'account' : 'updates';
const deadline = Date.now() + 1000 * seconds;
const pause = () => new Promise((resolve) => setTimeout(resolve, 250));
const isExpected = (raw, expectedView) => {
  try {
    const url = new URL(raw);
    return url.origin === 'http://tauri.localhost' && url.pathname === '/account/index.html' &&
      url.searchParams.get('view') === expectedView && !url.username && !url.password && !url.hash;
  } catch { return false; }
};

let socket;
let nextId = 1;
const pending = new Map();
function evaluate(expression) {
  const id = nextId++;
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => { pending.delete(id); reject(new Error('cdp_command_timeout')); }, 5000);
    pending.set(id, { resolve, reject, timer });
    socket.send(JSON.stringify({ id, method: 'Runtime.evaluate', params: { expression, returnByValue: true } }));
  });
}
const panelExpression = `(() => {
  if (!(${isExpected.toString()})(location.href, ${JSON.stringify(view)}) || document.visibilityState !== 'visible') return null;
  const visible = e => !!e?.getClientRects().length;
  const enabled = e => visible(e) && !e.disabled;
  const main = document.querySelector('main[aria-busy="false"]');
  const loaded = !!main && [...document.querySelectorAll('header button')].some(e => enabled(e) && e.textContent.trim() === 'Back to Workbench');
  if (${JSON.stringify(view)} === 'account') return { account_ready: loaded && visible(main?.querySelector('[data-account-login]')) };
  const panels = [...document.querySelectorAll('[data-update-panel]:not([data-update-subjects])')].filter(visible);
  if (panels.length !== 1) return null;
  const panel = panels[0];
  const version = text => {
    const v = text?.trim().replace(/^v/, '').replace(/-rc\\./, 'rc');
    return ${validVersion}.test(v ?? '') ? v : null;
  };
  const status = panel.getAttribute('data-update-status');
  const stamp = panel.querySelector('time[datetime]')?.getAttribute('datetime');
  const stampMs = Date.parse(stamp ?? '');
  const setting = name => panel.querySelector('[role="switch"][aria-label="' + name + '"]')?.getAttribute('aria-checked');
  const flag = value => value === 'true' ? true : value === 'false' ? false : null;
  const label = [...panel.querySelectorAll('span')].find(e => e.textContent.trim() === 'Current version');
  return { panel_view: 'trusted_shell', loaded, current: version(label?.nextElementSibling?.textContent),
    offered: version(panel.querySelector('a[href*="/releases/"] span')?.textContent),
    status: ['current', 'available', 'check-failed', 'update-failed', 'checking', 'not-checked', 'disabled', 'downloading', 'installing', 'cutover-hold'].includes(status) ? status : 'other',
    checked_at: /^\\d{4}-\\d{2}-\\d{2}T[0-9:.+Z-]+$/.test(stamp ?? '') && Number.isFinite(stampMs) ? stamp : null,
    checked_at_ms: Number.isFinite(stampMs) ? stampMs : null,
    bridge_error: !!main?.querySelector('[role="alert"]'), check_enabled: enabled(panel.querySelector('button[aria-label="Check for updates"]')),
    prereleases: flag(setting('Get pre-release updates')), auto_update: flag(setting('Update automatically')) };
})()`;

let lastPanel;
async function observe() {
  let target;
  while (Date.now() < deadline) {
    let targets;
    try {
      const response = await fetch(`http://127.0.0.1:${port}/json/list`, { signal: AbortSignal.timeout(3000), redirect: 'error' });
      if (response.ok) targets = await response.json();
    } catch { /* A new native WebView may not be listed yet. */ }
    const matches = Array.isArray(targets) ? targets.filter(t => t.type === 'page' && isExpected(t.url, view)) : [];
    if (matches.length > 1) throw new Error('cdp_trusted_target_ambiguous');
    if (matches.length === 1) { [target] = matches; break; }
    await pause();
  }
  if (!target) throw new Error(`cdp_trusted_${view}_target_missing`);
  const endpoint = new URL(target.webSocketDebuggerUrl);
  if (endpoint.protocol !== 'ws:' || !['127.0.0.1', 'localhost', '[::1]'].includes(endpoint.hostname) || Number(endpoint.port) !== port || endpoint.username || endpoint.password) throw new Error('cdp_endpoint_not_local');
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
    if (message.error || message.result?.exceptionDetails) request.reject(new Error('cdp_evaluation_failed'));
    else request.resolve(message.result?.result?.value);
  });
  while (Date.now() < deadline) {
    const state = await evaluate(panelExpression);
    if (action === 'account') {
      if (state?.account_ready) return { ok: true, account_ready: true };
    } else if (state) {
      lastPanel = state;
      if (state.bridge_error) throw new Error('update_bridge_request_failed');
      const ready = state.loaded && state.current === current && state.check_enabled && typeof state.prereleases === 'boolean' && typeof state.auto_update === 'boolean';
      if (ready && action === 'verify') return state;
      if (ready && state.prereleases && state.auto_update === false && state.checked_at &&
          state.checked_at_ms > previousCheck && ['current', 'available', 'check-failed', 'update-failed', 'disabled', 'cutover-hold'].includes(state.status)) return state;
    }
    await pause();
  }
  if (action === 'install') {
    if (lastPanel?.prereleases !== true) throw new Error('update_test_channel_not_observed');
    if (lastPanel.auto_update !== false) throw new Error('update_auto_setting_changed');
    throw new Error('update_fresh_check_receipt_unproven');
  }
  throw new Error(`cdp_trusted_${view}_not_ready`);
}

async function run() {
  const state = await observe();
  if (action === 'account') return state;
  if (action === 'verify') return { ok: true, ...state };
  if (['check-failed', 'update-failed', 'disabled'].includes(state.status)) throw new Error('update_check_failed');
  if (state.status === 'cutover-hold') throw new Error('update_held_by_cutover');
  if (state.status !== 'available' || state.offered !== offer) throw new Error('update_target_not_discoverable');
  // Same document and offer, checked in the same evaluation as the only click.
  const clicked = await evaluate(`(() => {
    const fresh = ${panelExpression};
    if (!fresh?.loaded || !fresh.check_enabled || fresh.bridge_error || fresh.current !== ${JSON.stringify(current)} || fresh.offered !== ${JSON.stringify(offer)} ||
        fresh.status !== 'available' || !fresh.prereleases || fresh.auto_update !== false || fresh.checked_at !== ${JSON.stringify(state.checked_at)}) return false;
    const buttons = [...document.querySelectorAll('[data-update-panel] button')]
      .filter(e => e.textContent.trim() === 'Update' && !e.disabled && e.getClientRects().length);
    if (buttons.length !== 1) return false;
    buttons[0].click(); return true;
  })()`);
  if (!clicked) throw new Error('update_button_or_exact_offer_changed');
  return { ok: true, update_clicked: true, ...state };
}

try {
  console.log(JSON.stringify(await run()));
} catch (error) {
  const reason = typeof error.message === 'string' && /^[a-z][a-z0-9_]+$/.test(error.message) ? error.message : 'cdp_journey_failed';
  console.log(JSON.stringify({ ok: false, reason, last_panel: lastPanel ?? null }));
  process.exitCode = 1;
} finally {
  for (const request of pending.values()) clearTimeout(request.timer);
  socket?.close();
}
