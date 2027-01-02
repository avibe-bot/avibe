/** @vitest-environment jsdom */

import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { Suspense, lazy } from 'react';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { InstanceAuthorizationContext } from '@/context/InstanceAuthorizationContext';
import { defaultPartnerMailboxClient } from '@/components/workbench/letters/partnerMailboxApi';
import { DENIED_INSTANCE_CAPABILITIES } from '@/lib/sessionInfo';
import i18n from '../../i18n';
import { DevicesApiError, LostAnswer, devicesApi, type RenamePreview } from './api';
import { readClaimMarker, writeClaimMarker } from './claimFlow';
import { ConnectionPage } from './ConnectionPage';
import { ConnectionPageView, type ConnectionPageViewProps } from './ConnectionPageView';
import { said } from './testText';
import type { AddressState, ConnectionState, TunnelChange } from './types';

// ui/design: settings/devices-connection/*, settings/devices-rename/*
// Where the entry is offered at all: ConnectionPage.renameEntry.test.tsx.
const host = 'max-app.avibe.bot';
const settings = { transport_protocol: 'auto', auto_recovery: true, optimization_profile: 'balanced', edge_ip_version: 'auto', edge_bind_address: '' } as const;
const connection = (extra: Partial<ConnectionState> = {}): ConnectionState => ({ settings: { ...settings }, interfaces: [], direct: 'ready', ...extra });
const address = (extra: Partial<AddressState> = {}): AddressState => ({
  hostname: host, eligible: true, holdDays: 30, releaseAtIfChangedNow: '2026-12-23T00:00:00.000Z', retired: [], healthConnected: false, ...extra,
});
const status = { ok: true, enabled: true, paired: true, running: true, public_url: `https://${host}` };

function Where() {
  const location = useLocation();
  return <div data-testid="where">{location.pathname}</div>;
}

function mount(
  path = '/settings/remote-access/connection',
  remote = false,
  letters?: boolean,
  instanceKind: 'personal' | 'organization' = 'personal',
  readerPrincipal?: string | null,
) {
  const capabilities = { ...DENIED_INSTANCE_CAPABILITIES, can_manage_instance: true, is_instance_owner: true };
  return render(
    <InstanceAuthorizationContext.Provider value={{ remote, readerPrincipal, instanceKind, instanceRole: 'owner', capabilities, letters }}>
      <MemoryRouter initialEntries={[path]}>
        <Routes>
          <Route path="/settings/remote-access/connection" element={<><ConnectionPage /><Where /></>} />
          <Route path="/settings/remote-access/connection/address" element={<><ConnectionPage /><Where /></>} />
          <Route path="/settings/remote-access" element={<Where />} />
        </Routes>
      </MemoryRouter>
    </InstanceAuthorizationContext.Provider>,
  );
}

const view = (props: Partial<ConnectionPageViewProps> = {}) => render(
  <ConnectionPageView load="ready" connection={connection()} tunnel={{ state: 'up', active: 'quic' }} remote={false} host={host} address={address()} {...props} />,
);

let read: ReturnType<typeof vi.spyOn>;
beforeEach(async () => {
  await i18n.changeLanguage('zh');
  window.sessionStorage.clear();
  vi.spyOn(devicesApi, 'interfaces').mockResolvedValue([]);
  read = vi.spyOn(devicesApi, 'connection').mockResolvedValue(connection());
  vi.spyOn(devicesApi, 'status').mockResolvedValue(status as never);
  vi.spyOn(devicesApi, 'address').mockResolvedValue(address());
  vi.spyOn(devicesApi, 'rebind').mockResolvedValue({ state: 'ready' });
  vi.spyOn(devicesApi, 'devices').mockResolvedValue({ devices: [], unlinkedHealth: [], signedOut: [], bulk: null });
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
});

describe('ConnectionPage · settings', () => {
  it('puts 「自动」 first in every option order', async () => {
    mount();
    const ip = await screen.findByRole('radiogroup', { name: '边缘网络 IP' });
    expect(within(ip).getAllByRole('radio').map((each) => each.textContent)).toEqual(['自动', 'IPv4', 'IPv6']);
    const protocol = screen.getByRole('radiogroup', { name: '传输协议' });
    expect(within(protocol).getAllByRole('radio')[0].textContent).toBe('自动');
  });

  it('treats a lost answer as unknown: it reads the result again and never sends the change twice', async () => {
    const change = vi.spyOn(devicesApi, 'changeConnection').mockRejectedValue(new LostAnswer());
    mount();
    fireEvent.click(within(await screen.findByRole('radiogroup', { name: '传输协议' })).getByRole('radio', { name: 'HTTP/2' }));

    expect(await screen.findByText(said('没收到结果。重新连上后会自动读取结果，不会重复这次更改。'))).toBeTruthy();
    expect(screen.queryByText(/失败/)).toBeNull();
    const reads = read.mock.calls.length;
    // The instance's own state, read over the tunnel once it answers, says how it ended.
    read.mockResolvedValue(connection({ settings: { ...settings, transport_protocol: 'http2' }, change: { setting: 'protocol', state: 'applied', to: 'http2' } }));
    expect(await screen.findByText('已生效', {}, { timeout: 4000 })).toBeTruthy();
    expect(read.mock.calls.length).toBeGreaterThan(reads);
    expect(change).toHaveBeenCalledTimes(1);
    expect(change).toHaveBeenCalledWith('protocol', 'http2');
  });

  it('refuses a direct switch with one sentence when a healthy tunnel cannot be confirmed', async () => {
    vi.spyOn(devicesApi, 'changeConnection').mockRejectedValue(new DevicesApiError(409, 'tunnel_unhealthy', {}));
    mount('/settings/remote-access/connection', true);
    const direct = await screen.findByRole('switch', { name: '直连' });
    fireEvent.click(direct);

    expect(await screen.findByText(said('没有改：现在确认不了 Cloudflare 隧道是通的，关掉可能让你断开。稍后再试。'))).toBeTruthy();
    expect(screen.getByRole('switch', { name: '直连' }).getAttribute('aria-checked')).toBe('true');
  });

  it('follows a direct switch the instance accepted until it is written, and says a refusal that came after', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    // `202`: accepted, not applied. The state still holds the old value and the change on its way.
    const change = vi.spyOn(devicesApi, 'changeConnection').mockResolvedValue({ operationId: 'op-1' });
    mount('/settings/remote-access/connection', true);
    const direct = await screen.findByRole('switch', { name: '直连' });
    read.mockResolvedValue(connection({ switching: { setting: 'direct', id: 'op-1' } }));
    fireEvent.click(direct);
    await waitFor(() => expect(change).toHaveBeenCalledWith('direct', false));
    await act(async () => { await vi.advanceTimersByTimeAsync(2500); });
    // Still on its way: the row waits, nothing is said, and the page keeps reading.
    expect((screen.getByRole('switch', { name: '直连' }) as HTMLButtonElement).disabled).toBe(true);
    expect(screen.queryByRole('alert')).toBeNull();
    const reads = read.mock.calls.length;
    await act(async () => { await vi.advanceTimersByTimeAsync(2500); });
    expect(read.mock.calls.length).toBeGreaterThan(reads);

    // Written: the switch shows it, and nothing is said.
    read.mockResolvedValue(connection({ direct: 'off', switched: { setting: 'direct', id: 'op-1', failed: false, reason: 'saved' } }));
    await act(async () => { await vi.advanceTimersByTimeAsync(2500); });
    expect(screen.getByRole('switch', { name: '直连' }).getAttribute('aria-checked')).toBe('false');
    expect(screen.queryByRole('alert')).toBeNull();

    // Asked again, accepted, and refused when the instance came to write it: said like a refusal before.
    change.mockResolvedValue({ operationId: 'op-2' });
    read.mockResolvedValue(connection({ direct: 'ready' }));
    for (let second = 0; second < 31; second += 1) {
      await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
    }
    expect(screen.getByRole('switch', { name: '直连' }).getAttribute('aria-checked')).toBe('true');
    read.mockResolvedValue(connection({ direct: 'ready', switching: { setting: 'direct', id: 'op-2' } }));
    fireEvent.click(screen.getByRole('switch', { name: '直连' }));
    await waitFor(() => expect(change).toHaveBeenCalledTimes(2));
    await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
    read.mockResolvedValue(connection({ direct: 'ready', switched: { setting: 'direct', id: 'op-2', failed: true, reason: 'tunnel_unhealthy' } }));
    await act(async () => { await vi.advanceTimersByTimeAsync(2500); });
    expect(await screen.findByText(said('没有改：现在确认不了 Cloudflare 隧道是通的，关掉可能让你断开。稍后再试。'))).toBeTruthy();
    expect(screen.getByRole('switch', { name: '直连' }).getAttribute('aria-checked')).toBe('true');
    expect(change).toHaveBeenCalledTimes(2);
  });

  it('reads at once after a switch whose answer was lost, and says why a refused setting did not change', async () => {
    const change = vi.spyOn(devicesApi, 'changeConnection').mockRejectedValueOnce(new LostAnswer());
    mount();
    fireEvent.click(await screen.findByRole('switch', { name: '直连' }));
    await waitFor(() => expect(change).toHaveBeenCalledWith('direct', false));
    const reads = read.mock.calls.length;
    // The state, read again over whatever path is left, says what became of it.
    read.mockResolvedValue(connection({ direct: 'off' }));
    await waitFor(() => expect(screen.getByRole('switch', { name: '直连' }).getAttribute('aria-checked')).toBe('false'), { timeout: 4000 });
    expect(read.mock.calls.length).toBeGreaterThan(reads);
    expect(change).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole('alert')).toBeNull();

    change.mockRejectedValue(new DevicesApiError(409, 'connection_change_busy', {}));
    fireEvent.click(within(screen.getByRole('radiogroup', { name: '优化策略' })).getByRole('radio', { name: '低延迟' }));
    expect(await screen.findByText(said('没有改：另一项更改还在进行，稍后再试。'))).toBeTruthy();
  });

  it('lets a status it can no longer read again grow too old to call the tunnel available', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const sampled = new Date().toISOString();
    const quality = { state: 'healthy', grade: 'good', sampled_at: sampled, protocol: 'quic', ha_connections: 4, rtt_ms: { min: 90, median: 120, max: 160 }, recovery: { state: 'idle', last_attempt_at: null, next_attempt_at: null } };
    const statusRead = vi.spyOn(devicesApi, 'status').mockResolvedValueOnce({ ...status, tunnel_quality: quality } as never);
    mount();
    const row = (await screen.findByText('Cloudflare 隧道')).closest<HTMLElement>('div[class*="justify-between"]')!;
    await waitFor(() => expect(within(row).getByText('可用')).toBeTruthy());
    // Every later read fails; the sample stays on the page and the clock moves on.
    statusRead.mockRejectedValue(new LostAnswer());
    for (let step = 0; step < 12; step += 1) {
      await act(async () => { await vi.advanceTimersByTimeAsync(15_000); });
    }
    expect(within(row).queryByText('可用')).toBeNull();
    expect(within(row).getByText('未知')).toBeTruthy();
  });

  it('says the state is not readable instead of showing settings it cannot trust', async () => {
    read.mockRejectedValue(new DevicesApiError(503, 'connection_state_unavailable', {}));
    mount();
    expect(await screen.findByText(said('现在读不准连接方式的状态，先不显示这些设置。稍后再试。'))).toBeTruthy();
    expect(screen.queryByRole('radiogroup', { name: '传输协议' })).toBeNull();
  });

  it('sends a viewer back to the Devices page and reads nothing, while a member reads connection settings without owner-only address or rebind', async () => {
    const viewerCapabilities = { ...DENIED_INSTANCE_CAPABILITIES, can_manage_instance: false, is_instance_owner: false };
    render(
      <InstanceAuthorizationContext.Provider value={{ remote: true, instanceKind: 'personal', instanceRole: 'viewer', capabilities: viewerCapabilities }}>
        <MemoryRouter initialEntries={['/settings/remote-access/connection']}>
          <Routes>
            <Route path="/settings/remote-access/connection" element={<ConnectionPage />} />
            <Route path="/settings/remote-access" element={<div>devices</div>} />
          </Routes>
        </MemoryRouter>
      </InstanceAuthorizationContext.Provider>,
    );
    expect(await screen.findByText('devices')).toBeTruthy();
    expect(read).not.toHaveBeenCalled();
    expect(devicesApi.address).not.toHaveBeenCalled();
    expect(devicesApi.rebind).not.toHaveBeenCalled();

    cleanup();
    const memberCapabilities = { ...DENIED_INSTANCE_CAPABILITIES, can_manage_instance: true, is_instance_owner: false };
    render(
      <InstanceAuthorizationContext.Provider value={{ remote: true, instanceKind: 'personal', instanceRole: 'member', capabilities: memberCapabilities }}>
        <MemoryRouter initialEntries={['/settings/remote-access/connection']}>
          <Routes>
            <Route path="/settings/remote-access/connection" element={<ConnectionPage />} />
            <Route path="/settings/remote-access" element={<div>devices</div>} />
          </Routes>
        </MemoryRouter>
      </InstanceAuthorizationContext.Provider>,
    );
    await waitFor(() => expect(read).toHaveBeenCalled());
    expect(devicesApi.address).not.toHaveBeenCalled();
    expect(devicesApi.rebind).not.toHaveBeenCalled();
    expect(screen.queryByRole('button', { name: '解除绑定' })).toBeNull();
  });

  it('lets a remote session see that binding again is done at the computer, not the control', async () => {
    // The instance has binding again and refuses its overview away from the computer.
    vi.spyOn(devicesApi, 'rebind').mockRejectedValue(new DevicesApiError(403, 'direct_loopback_required', {}));
    mount('/settings/remote-access/connection', true);
    expect(await screen.findByText(said('重新绑定远程访问要在运行 Avibe 的那台电脑上做'))).toBeTruthy();
    expect(screen.queryByRole('button', { name: '重新绑定' })).toBeNull();
  });

  it.each([
    ['no such route', () => new DevicesApiError(404, 'not_found', {}), false],
    ['no such route, seen from afar', () => new DevicesApiError(404, 'not_found', {}), true],
    ['an answer that is not the instance\'s JSON', () => new LostAnswer(), false],
    ['the tunnel\'s own error, seen from afar', () => new DevicesApiError(502, 'http_502', {}), true],
    ['the role gate in front of the route', () => new DevicesApiError(403, 'instance_access_forbidden', {}), true],
  ] as const)('shows no bind-again row and says nothing on an instance without it (%s)', async (_name, refusal, away) => {
    vi.spyOn(devicesApi, 'rebind').mockRejectedValue(refusal());
    // Opened at the row's own anchor, as the Devices page's notice would.
    mount('/settings/remote-access/connection#rebind', away);
    expect(await screen.findByText('域名')).toBeTruthy();
    await waitFor(() => expect(devicesApi.rebind).toHaveBeenCalled());
    expect(screen.queryByText('重新绑定远程访问')).toBeNull();
    expect(screen.queryByRole('button', { name: '重新绑定' })).toBeNull();
    expect(document.body.textContent).not.toContain('重新绑定');
    expect(document.body.textContent).not.toContain('vibe remote');
    expect(screen.queryByRole('alert')).toBeNull();
    expect(screen.getByTestId('where').textContent).toBe('/settings/remote-access/connection');
  });

  it('shows only the domain where this Avibe\'s name cannot be changed here, whatever the reason given', async () => {
    // A reason this page has never heard of (an instance that has not read its name's state yet).
    vi.spyOn(devicesApi, 'address').mockResolvedValue(address({ eligible: false, ineligibleReason: 'address_state_unknown', retired: [] }));
    vi.spyOn(devicesApi, 'rebind').mockRejectedValue(new DevicesApiError(404, 'not_found', {}));
    mount();
    expect(await screen.findByText('域名')).toBeTruthy();
    expect(screen.getByText(host)).toBeTruthy();
    await waitFor(() => expect(devicesApi.address).toHaveBeenCalled());
    expect(screen.queryByRole('button', { name: '更改域名' })).toBeNull();
    expect(screen.queryByRole('alert')).toBeNull();
    expect(screen.queryByRole('button', { name: '清理情况' })).toBeNull();
    expect(document.body.textContent).not.toContain('address_state_unknown');
    expect(document.body.textContent).not.toContain('改名');
  });

  it('opens no rename dialog at the rename\'s own address where the name cannot be changed here', async () => {
    vi.spyOn(devicesApi, 'address').mockResolvedValue(address({ eligible: false, ineligibleReason: 'address_state_unknown' }));
    mount('/settings/remote-access/connection/address');
    await waitFor(() => expect(screen.getByTestId('where').textContent).toBe('/settings/remote-access/connection'));
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(screen.queryByRole('textbox', { name: '新名称' })).toBeNull();
  });
});

const cooldown = (extra: Record<string, unknown> = {}) => ({
  schema_version: 2, state: 'degraded', grade: 'poor', sampled_at: new Date().toISOString(),
  protocol: 'quic', connector_count: 1, ha_connections: 4,
  rtt_ms: { min: 200, median: 250, max: 350 }, baseline_median_rtt_ms: 100,
  edge_locations: [], window_seconds: 60, request_errors_per_minute: 0, packet_loss_per_minute: 0,
  recovery: {
    state: 'cooldown', last_attempt_at: new Date(Date.now() - 30_000).toISOString(), last_trigger: 'latency', last_result: 'no_improvement',
    previous_median_rtt_ms: 250, result_median_rtt_ms: 240, next_attempt_at: new Date(Date.now() + 120_000).toISOString(), attempt_count_window: 2,
    ...extra,
  },
});
const withQuality = (quality: unknown, extra: Record<string, unknown> = {}) => (
  { ...status, settings: { ...settings }, tunnel_quality: quality, ...extra }
);

describe('ConnectionPage · 优化线路', () => {
  it('RA-TQ-040 explains automatic waiting without disabling a manual retry', async () => {
    vi.spyOn(devicesApi, 'status').mockResolvedValue(withQuality(cooldown()) as never);
    mount();
    const row = await screen.findByRole('button', { name: /优化线路/ });
    await waitFor(() => expect(row.textContent).toContain('自动优化将在'));
    expect(row.textContent).toContain('现在仍可手动优化。');
    expect((row as HTMLButtonElement).disabled).toBe(false);
  });

  it('keeps an evaluation that is still running visible, and does not start another', async () => {
    vi.spyOn(devicesApi, 'status').mockResolvedValue(withQuality(cooldown({ state: 'evaluating' })) as never);
    const optimize = vi.spyOn(devicesApi, 'optimizeRoute');
    mount();
    const row = await screen.findByRole('button', { name: /优化中/ });
    expect((row as HTMLButtonElement).disabled).toBe(true);
    fireEvent.click(row);
    expect(optimize).not.toHaveBeenCalled();
  });

  it('waits out the short pause after an attempt before a manual one can be asked for again', async () => {
    vi.spyOn(devicesApi, 'status').mockResolvedValue(withQuality(cooldown({ last_attempt_at: new Date().toISOString() })) as never);
    mount();
    const row = await screen.findByRole('button', { name: /优化线路/ });
    await waitFor(() => expect(row.textContent).toContain('再次优化'));
    expect((row as HTMLButtonElement).disabled).toBe(true);
  });

  it.each(['route_optimization_evaluating', 'remote_access_busy', 'route_optimization_debounce', 'route_optimization_evidence_unavailable'])(
    'reports %s instead of claiming an evaluation started', async (error) => {
      vi.spyOn(devicesApi, 'optimizeRoute').mockResolvedValue({ ...status, ok: false, error, retry_after_seconds: 6 } as never);
      mount();
      const row = await screen.findByRole('button', { name: /优化线路/ });
      await waitFor(() => expect((row as HTMLButtonElement).disabled).toBe(false));
      fireEvent.click(row);
      await waitFor(() => expect(row.textContent).toContain('没有开始优化：'));
      expect(row.textContent).toContain(i18n.t(`errors.${error}`, { seconds: 6 }));
      expect(row.textContent).not.toContain(i18n.t('remoteAccess.optimizeStarted'));
    },
  );
});

describe('ConnectionPage · 连接诊断与网络路径', () => {
  const open = async () => {
    mount();
    fireEvent.click(await screen.findByRole('button', { name: '连接诊断与网络路径' }));
    return screen.findByRole('dialog');
  };

  it('carries the direct certificate\'s expiry while direct is on, and never the last connection\'s race', async () => {
    vi.spyOn(devicesApi, 'status').mockResolvedValue({ ...status, direct: { enabled: true, state: 'running', reason: '', certificate_not_after: '2099-02-14T00:00:00Z' } } as never);
    const dialog = await open();
    const rows = await within(dialog).findByTestId('direct-details');
    expect(rows.textContent).toContain('直连证书');
    expect(rows.textContent).toContain('有效期至 2099年2月14日');
    // Its two numbers measured different things: 「测速」 replaces it.
    expect(dialog.textContent).not.toContain('最近一次连接');
    // In a browser the shell cannot measure: no 「测速」.
    expect(within(dialog).queryByTestId('direct-measure')).toBeNull();
  });

  it('direct off: rows absent', async () => {
    vi.spyOn(devicesApi, 'status').mockResolvedValue({ ...status, direct: { enabled: false, state: 'off', reason: '', certificate_not_after: '2099-02-14T00:00:00Z' } } as never);
    const dialog = await open();
    expect(within(dialog).getByText('连接诊断')).toBeTruthy();
    expect(within(dialog).queryByTestId('direct-details')).toBeNull();
    expect(dialog.textContent).not.toContain('直连证书');
    expect(dialog.textContent).not.toContain('最近一次连接');
  });
});

describe('ConnectionPage · the domain', () => {
  it('names the domain with the claim page\'s field and clean-up: lowercase, trimmed, and a name avibe.bot cannot take is never sent', async () => {
    const preview = vi.spyOn(devicesApi, 'previewRename');
    mount('/settings/remote-access/connection/address');
    const input = await screen.findByRole('textbox', { name: '新名称' });
    // The shared field: the prefix in place, then the suffix.
    expect(input.closest('[data-domain-field]')).toBeTruthy();
    fireEvent.change(input, { target: { value: '  Max Well ' } });
    expect((screen.getByRole('textbox', { name: '新名称' }) as HTMLInputElement).value).toBe('max well');
    expect(screen.getByText(i18n.t('domainField.invalid'))).toBeTruthy();
    // One reason at a time, the same sentences as claiming.
    fireEvent.change(screen.getByRole('textbox', { name: '新名称' }), { target: { value: 'm' } });
    expect(screen.getByText(i18n.t('domainField.short'))).toBeTruthy();
    fireEvent.change(screen.getByRole('textbox', { name: '新名称' }), { target: { value: 'ab' } });
    expect(screen.getByText('至少 3 个字符')).toBeTruthy();
    expect(screen.getByRole('button', { name: '继续' }).hasAttribute('disabled')).toBe(true);
    fireEvent.change(screen.getByRole('textbox', { name: '新名称' }), { target: { value: 'max-' } });
    expect(screen.getByText(i18n.t('domainField.hyphenEnds'))).toBeTruthy();
    // Emptied: nothing said, nothing to press.
    fireEvent.change(screen.getByRole('textbox', { name: '新名称' }), { target: { value: '' } });
    expect(document.querySelector('[data-domain-field] [role="status"]')?.textContent).toBe('');
    expect(screen.getByRole('button', { name: '继续' }).hasAttribute('disabled')).toBe(true);
    fireEvent.change(screen.getByRole('textbox', { name: '新名称' }), { target: { value: '  Max Well ' } });
    const next = screen.getByRole('button', { name: '继续' });
    expect(next.hasAttribute('disabled')).toBe(true);
    fireEvent.click(next);
    expect(preview).not.toHaveBeenCalled();
    fireEvent.change(screen.getByRole('textbox', { name: '新名称' }), { target: { value: ' MaxWell ' } });
    expect((screen.getByRole('textbox', { name: '新名称' }) as HTMLInputElement).value).toBe('maxwell');
    expect(screen.queryByText(i18n.t('domainField.invalid'))).toBeNull();
    expect(screen.getByRole('button', { name: '继续' }).hasAttribute('disabled')).toBe(false);
  });

  it('goes back to the form with the one sentence when the name cannot be taken', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    vi.spyOn(devicesApi, 'previewRename').mockResolvedValue({ confirmationId: 'conf-1', hostname: 'maxwell-app.avibe.bot', isReturn: false, holdDays: 30, releaseAt: '2026-12-23T00:00:00.000Z', healthConnected: false });
    const change = vi.spyOn(devicesApi, 'changeAddress').mockRejectedValue(new DevicesApiError(409, 'taken', { ok: false, error: 'taken' }));
    mount('/settings/remote-access/connection/address');

    const input = await screen.findByRole('textbox', { name: '新名称' });
    // What renaming does is said before anything is asked: the old address stops at once, and
    // the day it is kept until is the real one.
    expect(screen.getByText(said(`${host} 给你留到 12月23日，这期间只有你能拿回来。之后，它可能会通到别人那里。`))).toBeTruthy();
    expect(document.body.textContent).not.toContain('48');
    expect(document.body.textContent).not.toContain('不会还给你');
    fireEvent.change(input, { target: { value: 'Maxwell' } });
    fireEvent.click(screen.getByRole('button', { name: '继续' }));
    expect(await screen.findByText('改成 maxwell-app.avibe.bot？')).toBeTruthy();
    expect(devicesApi.previewRename).toHaveBeenCalledWith('maxwell');
    expect(screen.getByText(said(`${host} 立即停用`))).toBeTruthy();

    const confirm = screen.getByRole('button', { name: /更改域名/ });
    expect(confirm.hasAttribute('disabled')).toBe(true);
    for (let second = 0; second < 6; second += 1) {
      await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
    }
    fireEvent.click(screen.getByRole('button', { name: '更改域名' }));

    expect(await screen.findByText(said('这个名字已被注册。'))).toBeTruthy();
    expect(change).toHaveBeenCalledWith('conf-1');
    // Refused: what renaming would do is folded away, and nothing was changed.
    expect(screen.queryByText('改名后')).toBeNull();
  });

  it('allows taking back a held short retired name (ab, a-b) while still rejecting other short names', async () => {
    vi.spyOn(devicesApi, 'address').mockResolvedValue(address({
      retired: [
        { hostname: 'ab-app.avibe.bot', releaseAt: '2026-12-23T00:00:00.000Z' },
        { hostname: 'a-b-app.avibe.bot', releaseAt: '2026-12-23T00:00:00.000Z' },
      ],
    }));
    const preview = vi.spyOn(devicesApi, 'previewRename').mockResolvedValue({
      confirmationId: 'conf-ab', hostname: 'ab-app.avibe.bot', isReturn: true, holdDays: 30, releaseAt: '2026-12-23T00:00:00.000Z', healthConnected: false,
    });
    mount('/settings/remote-access/connection/address');

    const input = await screen.findByRole('textbox', { name: '新名称' });
    for (const shortName of ['xy', 'x-y']) {
      fireEvent.change(input, { target: { value: shortName } });
      expect(screen.getByText('至少 3 个字符')).toBeTruthy();
      expect(screen.getByRole('button', { name: '继续' }).hasAttribute('disabled')).toBe(true);
    }

    // Typing held `a-b` passes and switches the CTA to take back.
    fireEvent.change(input, { target: { value: 'a-b' } });
    expect(screen.queryByText('至少 3 个字符')).toBeNull();
    expect(screen.getByRole('button', { name: '拿回这个名字' }).hasAttribute('disabled')).toBe(false);

    // Clicking the held two-letter take-back chip enables submitting without triggering the 3-char error.
    fireEvent.click(screen.getByRole('button', { name: /\bab\b/ }));
    expect(screen.queryByText('至少 3 个字符')).toBeNull();
    const takeBack = screen.getByRole('button', { name: '拿回这个名字' });
    expect(takeBack.hasAttribute('disabled')).toBe(false);
    fireEvent.click(takeBack);
    await waitFor(() => expect(preview).toHaveBeenCalledWith('ab'));
  });

  it('keeps following a change whose answer was lost after its dialog is closed, and shows where it ended', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const newHost = 'maxwell-app.avibe.bot';
    vi.spyOn(devicesApi, 'previewRename').mockResolvedValue({ confirmationId: 'conf-1', hostname: newHost, isReturn: false, holdDays: 30, releaseAt: '2026-12-23T00:00:00.000Z', healthConnected: false });
    vi.spyOn(devicesApi, 'changeAddress').mockRejectedValue(new LostAnswer());
    const read = vi.spyOn(devicesApi, 'address').mockResolvedValue(address());
    mount('/settings/remote-access/connection/address');

    fireEvent.change(await screen.findByRole('textbox', { name: '新名称' }), { target: { value: 'maxwell' } });
    fireEvent.click(screen.getByRole('button', { name: '继续' }));
    await screen.findByText(`改成 ${newHost}？`);
    for (let second = 0; second < 6; second += 1) {
      await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
    }
    fireEvent.click(screen.getByRole('button', { name: '更改域名' }));
    expect(await screen.findByText(said('avibe.bot 还没有答复，更改还在进行'))).toBeTruthy();

    // Closed before any read has seen the change: the row says it, and the page keeps reading.
    fireEvent.click(screen.getByRole('button', { name: '关闭' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(screen.getByText(`正在把域名改为 ${newHost}…`)).toBeTruthy();
    // It had gone through after all.
    const retired = { hostname: host, releaseAt: '2028-02-01T12:00:00.000Z' };
    read.mockResolvedValue(address({ hostname: newHost, retired: [retired] }));
    await act(async () => { await vi.advanceTimersByTimeAsync(2500); });
    expect(await screen.findByText(`域名已改为 ${newHost}`)).toBeTruthy();
    expect(screen.getAllByText(newHost).length).toBeGreaterThan(0);
    // The done dialog shows only the short kept-until line for the old name.
    expect(screen.getByRole('dialog').textContent).toContain(`${host} 给你留到 2月1日。`);
  });

  it('shows only the short kept line after renaming (dated, undated, or hidden once past due)', async () => {
    const newHost = 'maxwell-app.avibe.bot';
    const retired = { hostname: host, releaseAt: '2028-02-01T12:00:00.000Z' };
    const { unmount } = view({ host: newHost, address: address({ hostname: newHost, retired: [retired] }), rename: { step: 'done', hostname: newHost, previous: host, retired }, now: Date.parse('2028-01-02T12:00:00.000Z') });
    const dated = screen.getByRole('dialog').textContent ?? '';
    expect(dated).toContain(`域名已改为 ${newHost}`);
    expect(dated).toContain(`${host} 给你留到 2月1日。`);
    expect(dated).not.toContain('设备再打开旧地址时会自己清理');
    expect(dated).not.toContain('你的设备');
    unmount();

    // Without a day: short undated line.
    const undated = view({ host: newHost, address: address({ hostname: newHost }), rename: { step: 'done', hostname: newHost, previous: host, retired: null } });
    const plain = screen.getByRole('dialog').textContent ?? '';
    expect(plain).toContain(`${host} 给你留着。`);
    undated.unmount();

    // English dated & undated.
    await i18n.changeLanguage('en');
    const enDated = view({ host: newHost, address: address({ hostname: newHost, retired: [retired] }), rename: { step: 'done', hostname: newHost, previous: host, retired }, now: Date.parse('2028-01-02T12:00:00.000Z') });
    expect(screen.getByRole('dialog').textContent).toContain(`${host} is kept for you until February 1.`);
    enDated.unmount();

    const enUndated = view({ host: newHost, address: address({ hostname: newHost }), rename: { step: 'done', hostname: newHost, previous: host, retired: null } });
    expect(screen.getByRole('dialog').textContent).toContain(`${host} is kept for you.`);
    enUndated.unmount();
  });

  it('drops the answer to a 「继续」 that was closed or retyped before it arrived', async () => {
    const answers: Array<(value: RenamePreview) => void> = [];
    const asked = vi.spyOn(devicesApi, 'previewRename').mockImplementation(() => new Promise((resolve) => { answers.push(resolve); }));
    const previewOf = (name: string): RenamePreview => ({
      confirmationId: `conf-${name}`, hostname: `${name}-app.avibe.bot`, isReturn: false, holdDays: 30,
      releaseAt: '2026-12-23T00:00:00.000Z', healthConnected: false,
    });
    mount('/settings/remote-access/connection/address');

    // Closed while the first answer is on its way: the confirmation does not open on a page
    // that has gone back to the connection settings.
    fireEvent.change(await screen.findByRole('textbox', { name: '新名称' }), { target: { value: 'first' } });
    fireEvent.click(screen.getByRole('button', { name: '继续' }));
    await waitFor(() => expect(asked).toHaveBeenCalledTimes(1));
    fireEvent.click(screen.getByRole('button', { name: '取消' }));
    await waitFor(() => expect(screen.getByTestId('where').textContent).toBe('/settings/remote-access/connection'));
    await act(async () => { answers[0](previewOf('first')); });
    expect(screen.queryByRole('dialog')).toBeNull();

    // Another name typed while an answer is on its way: the older answer cannot replace it.
    fireEvent.click(screen.getByRole('button', { name: '更改域名' }));
    fireEvent.change(await screen.findByRole('textbox', { name: '新名称' }), { target: { value: 'second' } });
    fireEvent.click(screen.getByRole('button', { name: '继续' }));
    await waitFor(() => expect(asked).toHaveBeenCalledTimes(2));
    fireEvent.change(screen.getByRole('textbox', { name: '新名称' }), { target: { value: 'third' } });
    fireEvent.click(screen.getByRole('button', { name: '继续' }));
    await waitFor(() => expect(asked).toHaveBeenCalledTimes(3));
    await act(async () => { answers[1](previewOf('second')); });
    expect(screen.queryByText('改成 second-app.avibe.bot？')).toBeNull();
    await act(async () => { answers[2](previewOf('third')); });
    expect(await screen.findByText('改成 third-app.avibe.bot？')).toBeTruthy();
  });

  it('does not bring back the dialog of a change that was confirmed and then closed, and still follows it', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const newHost = 'maxwell-app.avibe.bot';
    vi.spyOn(devicesApi, 'previewRename').mockResolvedValue({ confirmationId: 'conf-1', hostname: newHost, isReturn: false, holdDays: 30, releaseAt: '2026-12-23T00:00:00.000Z', healthConnected: false });
    let answer!: (value: { state: 'pending' }) => void;
    vi.spyOn(devicesApi, 'changeAddress').mockReturnValue(new Promise((resolve) => { answer = resolve; }) as never);
    const read = vi.spyOn(devicesApi, 'address').mockResolvedValue(address());
    mount('/settings/remote-access/connection/address');

    fireEvent.change(await screen.findByRole('textbox', { name: '新名称' }), { target: { value: 'maxwell' } });
    fireEvent.click(screen.getByRole('button', { name: '继续' }));
    await screen.findByText(`改成 ${newHost}？`);
    for (let second = 0; second < 6; second += 1) {
      await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
    }
    fireEvent.click(screen.getByRole('button', { name: '更改域名' }));
    fireEvent.click(screen.getByRole('button', { name: '取消' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());

    // avibe.bot has not answered yet: said in the row, no dialog returns.
    await act(async () => { answer({ state: 'pending' }); });
    expect(await screen.findByText(`正在把域名改为 ${newHost}…`)).toBeTruthy();
    expect(screen.queryByRole('dialog')).toBeNull();
    // It went through: that is said, because the address is a different one now.
    read.mockResolvedValue(address({ hostname: newHost, retired: [{ hostname: host, releaseAt: '2026-12-23T00:00:00.000Z' }] }));
    await act(async () => { await vi.advanceTimersByTimeAsync(2500); });
    expect(await screen.findByText(`域名已改为 ${newHost}`)).toBeTruthy();
  });

  it('reopens on a change that is still running, and offers no second one', async () => {
    vi.spyOn(devicesApi, 'address').mockResolvedValue(address({ operation: { state: 'pending', hostname: 'maxwell-app.avibe.bot' } }));
    mount('/settings/remote-access/connection/address');
    expect(await screen.findByText(said('avibe.bot 还没有答复，更改还在进行；这一页会自己更新，不用再点一次。'))).toBeTruthy();
    expect(screen.queryByRole('textbox', { name: '新名称' })).toBeNull();

    // Closing it gives the page back; the change is still said in the domain's row.
    fireEvent.click(screen.getByRole('button', { name: '关闭' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(screen.getByTestId('where').textContent).toBe('/settings/remote-access/connection');
    expect(screen.getByText('正在把域名改为 maxwell-app.avibe.bot…')).toBeTruthy();
    expect(screen.getByRole('button', { name: '连接诊断与网络路径' })).toBeTruthy();
  });

  it('closes cleanly on Escape in both rename steps without renaming, restores focus to 更改域名, and ignores Enter while the confirm button counts down', async () => {
    const preview = vi.spyOn(devicesApi, 'previewRename').mockResolvedValue({
      confirmationId: 'conf-kb', hostname: 'maxwell-app.avibe.bot', isReturn: false, holdDays: 30, releaseAt: '2026-12-23T00:00:00.000Z', healthConnected: true,
    });
    const change = vi.spyOn(devicesApi, 'changeAddress').mockResolvedValue({ state: 'pending' });
    mount();

    const trigger = await screen.findByRole('button', { name: '更改域名' });
    trigger.focus();
    fireEvent.click(trigger);
    const input = await screen.findByRole('textbox', { name: '新名称' });
    fireEvent.keyDown(input, { key: 'Escape' });
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(document.activeElement).toBe(trigger);
    expect(change).not.toHaveBeenCalled();

    // Open again, go to confirm step, try Enter during countdown, then Escape.
    fireEvent.click(trigger);
    const input2 = await screen.findByRole('textbox', { name: '新名称' });
    fireEvent.change(input2, { target: { value: 'maxwell' } });
    fireEvent.click(screen.getByRole('button', { name: '继续' }));
    await screen.findByText('改成 maxwell-app.avibe.bot？');
    expect(preview).toHaveBeenCalledWith('maxwell');
    const confirmDialog = screen.getByRole('dialog');
    const confirmBtn = within(confirmDialog).getByRole('button', { name: /更改域名/ });
    expect(confirmBtn.hasAttribute('disabled')).toBe(true);
    fireEvent.keyDown(confirmDialog, { key: 'Enter' });
    expect(change).not.toHaveBeenCalled();
    fireEvent.keyDown(confirmDialog, { key: 'Escape' });
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(document.activeElement).toBe(trigger);
    expect(change).not.toHaveBeenCalled();
  });
});

describe('ConnectionPage · binding again', () => {
  it('confirms with the sentence about copied data, then leaves through the local API\'s own form', async () => {
    let fields: Record<string, string> | null = null;
    vi.spyOn(HTMLFormElement.prototype, 'submit').mockImplementation(function submit(this: HTMLFormElement) {
      fields = Object.fromEntries(Array.from(this.querySelectorAll('input')).map((input) => [input.name, input.value]));
    });
    const start = vi.spyOn(devicesApi, 'startRebind').mockResolvedValue({ claimId: 'rebind-1', action: 'https://avibe.bot/api/v1/claims/redirect-entry', method: 'POST', fields: { user_code: 'CODE', redirect_state: 'STATE' }, referrerPolicy: 'strict-origin' });
    vi.spyOn(devicesApi, 'rebindClaim').mockResolvedValue({ state: 'pending' });
    mount();

    fireEvent.click(await screen.findByRole('button', { name: '重新绑定' }));
    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByText(said('如果这台电脑上的 Avibe 数据可能被人整个复制走过，重新绑定以后，那一份的远程访问就会停止。'))).toBeTruthy();
    // The key is retired when it is done, not before; neither the account nor the address is promised.
    expect(dialog.textContent).toContain('完成后，旧的设备密钥作废；这台电脑上的页面不受影响。重新绑定后，手机和浏览器可能要重新登录一次。');
    expect(dialog.textContent).toContain('地址通常不变；如果变了，完成后这里会显示新地址');
    expect(dialog.textContent).not.toContain('立即作废');
    expect(start).not.toHaveBeenCalled();
    fireEvent.click(within(dialog).getByRole('button', { name: '重新绑定' }));
    await waitFor(() => expect(fields).toEqual({ user_code: 'CODE', redirect_state: 'STATE' }));
  });

  it('lets a bind-again that was left half-way at avibe.bot be cancelled from the row', async () => {
    writeClaimMarker({ kind: 'rebind', id: 'rebind-1', at: Date.now(), away: true });
    const follow = vi.spyOn(devicesApi, 'rebindClaim').mockResolvedValue({ state: 'pending' });
    const cancel = vi.spyOn(devicesApi, 'cancelRebind').mockImplementation(async () => { follow.mockResolvedValue({ state: 'cancelling' }); });
    mount();

    expect(await screen.findByText(said('正在等待 avibe.bot 上的确认…'))).toBeTruthy();
    expect(screen.queryByRole('button', { name: '重新绑定' })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: '取消' }));
    await waitFor(() => expect(cancel).toHaveBeenCalledWith('rebind-1'));
    // Cancelled: said once, and the row offers binding again.
    expect(await screen.findByText(said('已取消，什么都没有绑定。'), {}, { timeout: 4000 })).toBeTruthy();
    expect(await screen.findByRole('button', { name: '重新绑定' })).toBeTruthy();
    expect(readClaimMarker()).toBeNull();
  });

  it('ends the trip when the browser\'s Back restores this page as it was left', async () => {
    mount();
    await screen.findByRole('button', { name: '重新绑定' });
    // The page left for avibe.bot, and Back brings it out of the back-forward cache: nothing mounts.
    writeClaimMarker({ kind: 'rebind', id: 'rebind-1', at: Date.now(), away: true });
    window.dispatchEvent(Object.assign(new Event('pageshow'), { persisted: false }));
    expect(readClaimMarker()?.away).toBe(true);
    window.dispatchEvent(Object.assign(new Event('pageshow'), { persisted: true }));
    // The attempt is kept; only the trip is over, so 「返回设备」 opens Devices.
    expect(readClaimMarker()).toMatchObject({ kind: 'rebind', id: 'rebind-1' });
    expect(readClaimMarker()?.away).toBeUndefined();
  });

  it('offers binding as a new computer only after a refusal that allows it, to the browser that started the attempt', async () => {
    vi.spyOn(devicesApi, 'rebind').mockResolvedValue({ state: 'asNewOffered', reason: 'other_account', hint: 'm***@gmail.com' });
    vi.spyOn(devicesApi, 'rebindClaim').mockResolvedValue({ state: 'error', code: 'installation_unverified', reasonCode: 'other_account' });
    const preview = vi.spyOn(devicesApi, 'previewReset').mockResolvedValue({ confirmationId: 'reset-1', healthConnected: true });
    mount();

    expect(await screen.findByText(said('属于另一个账号（m***@gmail.com）'))).toBeTruthy();
    // Not the browser that started the attempt: nothing to press.
    expect(screen.queryByRole('button', { name: '作为一台新电脑重新绑定' })).toBeNull();
    expect(preview).not.toHaveBeenCalled();
  });

  it('after avibe.bot refused deleting first because this computer\'s key no longer works, asks separately to clear this computer only', async () => {
    vi.spyOn(devicesApi, 'rebind').mockResolvedValue({ state: 'asNewOffered', reason: 'predecessor_unrecoverable' });
    vi.spyOn(devicesApi, 'rebindClaim').mockResolvedValue({ state: 'error', code: 'installation_unverified', reasonCode: 'predecessor_unrecoverable' });
    vi.spyOn(devicesApi, 'devices').mockResolvedValue({ devices: [], unlinkedHealth: [], signedOut: [], bulk: null, unbind: { state: 'notUnbound', reason: 'invalidCredential' } });
    const preview = vi.spyOn(devicesApi, 'previewReset').mockResolvedValue({ confirmationId: 'reset-2', healthConnected: false });
    const reset = vi.spyOn(devicesApi, 'reset').mockResolvedValue('unpaired');
    writeClaimMarker({ kind: 'rebind', id: 'rebind-1', at: Date.now() });
    mount();

    await waitFor(() => expect(devicesApi.devices).toHaveBeenCalled());
    fireEvent.click(await screen.findByRole('button', { name: '作为一台新电脑重新绑定' }));
    const dialog = await screen.findByRole('dialog');
    await waitFor(() => expect(preview).toHaveBeenCalledWith('rebind-1', 'localAfterRefusal'));
    expect(dialog.textContent).toContain('avibe.bot 没有接受这次删除：这台电脑保存的钥匙已经不能用了。');
    expect(dialog.textContent).toContain('这一步不会动 avibe.bot 上的任何东西。');
    fireEvent.click(within(dialog).getByRole('button', { name: '只清除这台电脑上的绑定' }));
    await waitFor(() => expect(reset).toHaveBeenCalledWith('rebind-1', 'reset-2', 'localAfterRefusal'));
    expect(await screen.findByText(said('完成。这台电脑不再绑定任何 Avibe，电脑上的内容原样保留。'))).toBeTruthy();
  });

  it('binding as a new computer deletes the binding at avibe.bot first, saying so as unbinding does', async () => {
    vi.spyOn(devicesApi, 'rebind').mockResolvedValue({ state: 'asNewOffered', reason: 'predecessor_unrecoverable' });
    vi.spyOn(devicesApi, 'rebindClaim').mockResolvedValue({ state: 'error', code: 'installation_unverified', reasonCode: 'predecessor_unrecoverable' });
    const preview = vi.spyOn(devicesApi, 'previewReset').mockResolvedValue({ confirmationId: 'reset-1', healthConnected: false });
    const devices = vi.spyOn(devicesApi, 'devices').mockResolvedValue({ devices: [], unlinkedHealth: [], signedOut: [], bulk: null });
    const reset = vi.spyOn(devicesApi, 'reset').mockImplementation(async () => {
      devices.mockResolvedValue({ devices: [], unlinkedHealth: [], signedOut: [], bulk: null, unbind: { state: 'unbinding' } });
      return 'unbinding';
    });
    writeClaimMarker({ kind: 'rebind', id: 'rebind-1', at: Date.now() });
    mount();

    fireEvent.click(await screen.findByRole('button', { name: '作为一台新电脑重新绑定' }));
    const dialog = await screen.findByRole('dialog');
    await waitFor(() => expect(preview).toHaveBeenCalledWith('rebind-1', 'unbind'));
    expect(dialog.textContent).toContain(`会先在 avibe.bot 上删除 ${host}，和解除绑定一样。`);
    expect(dialog.textContent).toContain('所有设备的远程访问马上结束');
    expect(dialog.textContent).toContain('绑定到你接下来在 avibe.bot 登录的账号');
    fireEvent.click(within(dialog).getByRole('button', { name: '作为一台新电脑重新绑定' }));
    await waitFor(() => expect(reset).toHaveBeenCalledWith('rebind-1', 'reset-1', 'unbind'));
    expect(await screen.findByText(said('正在解除绑定，会自动继续。'))).toBeTruthy();
    // The claim stays this tab's: a refusal after it is asked about here.
    expect(readClaimMarker()).toMatchObject({ kind: 'rebind', id: 'rebind-1' });
  });

  it('unbinds from 连接方式: preview, one confirmation, then the instance carries on', async () => {
    const preview = vi.spyOn(devicesApi, 'unbindPreview').mockResolvedValue('unbind-1');
    const devices = vi.spyOn(devicesApi, 'devices').mockResolvedValue({ devices: [], unlinkedHealth: [], signedOut: [], bulk: null });
    // Accepted: the instance reports it at once.
    const commit = vi.spyOn(devicesApi, 'unbindCommit').mockImplementation(async () => {
      devices.mockResolvedValue({ devices: [], unlinkedHealth: [], signedOut: [], bulk: null, unbind: { state: 'unbinding' } });
    });
    mount();

    fireEvent.click(await screen.findByRole('button', { name: '解除绑定' }));
    await waitFor(() => expect(preview).toHaveBeenCalled());
    const dialog = await screen.findByRole('dialog');
    expect(dialog.textContent).toContain(`解除 ${host} 的绑定？`);
    expect(commit).not.toHaveBeenCalled();
    fireEvent.click(within(dialog).getByRole('button', { name: '解除绑定' }));
    await waitFor(() => expect(commit).toHaveBeenCalledWith('unbind-1'));
    expect(await screen.findByText(said('正在解除绑定，会自动继续。'))).toBeTruthy();
    expect(screen.queryByRole('button', { name: '解除绑定' })).toBeNull();
  });

  it('says unbinding clears Health history kept with no phone linked', async () => {
    vi.spyOn(devicesApi, 'address').mockResolvedValue(address({ healthConnected: false, healthHeld: true }));
    vi.spyOn(devicesApi, 'unbindPreview').mockResolvedValue('unbind-1');
    vi.spyOn(devicesApi, 'devices').mockResolvedValue({ devices: [], unlinkedHealth: [], signedOut: [], bulk: null });
    mount();

    fireEvent.click(await screen.findByRole('button', { name: '解除绑定' }));
    const dialog = await screen.findByRole('dialog');
    expect(dialog.textContent).toContain('已同步的健康数据会清掉');
  });

  it.each(['the question', 'the answer'])('says that an Agent opened this window when the instance refuses at %s, and can be pressed again', async (at) => {
    const refused = new DevicesApiError(403, 'agent_opened_this', {});
    const preview = vi.spyOn(devicesApi, 'unbindPreview').mockResolvedValue('unbind-1');
    if (at === 'the question') preview.mockRejectedValueOnce(refused);
    vi.spyOn(devicesApi, 'unbindCommit').mockRejectedValue(refused);
    vi.spyOn(devicesApi, 'devices').mockResolvedValue({ devices: [], unlinkedHealth: [], signedOut: [], bulk: null });
    mount();

    fireEvent.click(await screen.findByRole('button', { name: '解除绑定' }));
    if (at === 'the answer') {
      fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: '解除绑定' }));
    }
    const alert = await screen.findByText(said('没有解除绑定，什么都没变。这个窗口是 Agent 打开的'));
    expect(alert.closest('[role="alert"]')).toBeTruthy();
    await waitFor(() => expect((screen.getByRole('button', { name: '解除绑定' }) as HTMLButtonElement).disabled).toBe(false));
  });

  it('checks mailboxes lazily only when letters is on, shows lostLetters on all three dialogs, and never blocks unbinding on failure', async () => {
    const openSnapshot = {
      available: true,
      avibe: 'studio',
      bots: [{ bot: 'main', open: true, names: [{ name: 'helper', note: '', writes_from: true, since: '2026-12-24T00:00:00Z', closed_at: null, back_until: null, returns: false }] }],
    };
    const closedSnapshot = {
      available: true,
      avibe: 'studio',
      bots: [{ bot: 'main', open: false, names: [] }],
    };
    const listMailboxes = vi.spyOn(defaultPartnerMailboxClient, 'listMailboxes').mockResolvedValue(openSnapshot);
    vi.spyOn(devicesApi, 'unbindPreview').mockResolvedValue('unbind-1');

    // 1. letters off: zero mailbox requests on mount or dialog open.
    const offMount = mount('/settings/remote-access/connection', false, false);
    fireEvent.click(await screen.findByRole('button', { name: '解除绑定' }));
    const offDialog = await screen.findByRole('dialog');
    expect(offDialog.textContent).not.toContain('邮箱');
    expect(listMailboxes).not.toHaveBeenCalled();
    offMount.unmount();

    // 2. letters on: zero requests on mount; lazy read on Unbind open; shows line when open, omits when closed or failed.
    const onMount = mount('/settings/remote-access/connection', false, true);
    const unbindBtn = await screen.findByRole('button', { name: '解除绑定' });
    expect(listMailboxes).not.toHaveBeenCalled();

    fireEvent.click(unbindBtn);
    const openDialog = await screen.findByRole('dialog');
    expect(listMailboxes).toHaveBeenCalledTimes(1);
    expect(openDialog.textContent).toContain('邮箱会全部关掉，联系人要重新加。还在路上的信可能会丢，已经在这台电脑上的都留着。');
    fireEvent.click(within(openDialog).getByRole('button', { name: '取消' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());

    // All mailboxes closed -> omits the letters line.
    listMailboxes.mockResolvedValueOnce(closedSnapshot);
    fireEvent.click(unbindBtn);
    const closedDialog = await screen.findByRole('dialog');
    expect(closedDialog.textContent).not.toContain('邮箱');
    fireEvent.click(within(closedDialog).getByRole('button', { name: '取消' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());

    // Failed mailbox read or `reason: "later"` STILL opens the dialog and shows the warning line (unknown is not none).
    listMailboxes.mockRejectedValueOnce(new Error('network down'));
    fireEvent.click(unbindBtn);
    const failedReadDialog = await screen.findByRole('dialog');
    expect(failedReadDialog.textContent).toContain(`解除 ${host} 的绑定？`);
    expect(failedReadDialog.textContent).toContain('邮箱会全部关掉，联系人要重新加。还在路上的信可能会丢，已经在这台电脑上的都留着。');
    fireEvent.click(within(failedReadDialog).getByRole('button', { name: '取消' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());

    listMailboxes.mockResolvedValueOnce({ available: false, reason: 'later', avibe: null, bots: [] });
    fireEvent.click(unbindBtn);
    const laterReadDialog = await screen.findByRole('dialog');
    expect(laterReadDialog.textContent).toContain('邮箱会全部关掉，联系人要重新加。还在路上的信可能会丢，已经在这台电脑上的都留着。');
    fireEvent.click(within(laterReadDialog).getByRole('button', { name: '取消' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());

    // While asking, 「解除绑定」 sets aria-disabled (keeping keyboard focus) and ignores repeated taps.
    const unbindPreviewSpy = vi.spyOn(devicesApi, 'unbindPreview').mockResolvedValue('unbind-slow');
    let resolveMailboxes!: (value: typeof openSnapshot) => void;
    let aborted = false;
    listMailboxes.mockImplementationOnce((signal?: AbortSignal) => new Promise((resolve) => {
      signal?.addEventListener('abort', () => { aborted = true; }, { once: true });
      resolveMailboxes = resolve;
    }));
    const callsBeforeTap = listMailboxes.mock.calls.length;
    const previewsBeforeTap = unbindPreviewSpy.mock.calls.length;
    unbindBtn.focus();
    fireEvent.click(unbindBtn);
    expect((unbindBtn as HTMLButtonElement).disabled).toBe(false);
    expect(unbindBtn.getAttribute('aria-disabled')).toBe('true');
    expect(document.activeElement).toBe(unbindBtn);
    expect(unbindBtn.querySelector('svg')).not.toBeNull();
    // Repeated clicks while working do nothing (no abort, no second preview/mailbox call).
    fireEvent.click(unbindBtn);
    fireEvent.click(unbindBtn);
    expect(aborted).toBe(false);
    expect(listMailboxes.mock.calls.length - callsBeforeTap).toBe(1);
    expect(unbindPreviewSpy.mock.calls.length - previewsBeforeTap).toBe(1);
    await act(async () => {
      resolveMailboxes(openSnapshot);
      await Promise.resolve();
    });
    const slowDialog = await screen.findByRole('dialog');
    expect(slowDialog.textContent).toContain('邮箱会全部关掉，联系人要重新加。还在路上的信可能会丢，已经在这台电脑上的都留着。');
    expect(unbindBtn.getAttribute('aria-disabled')).toBeNull();
    fireEvent.click(within(slowDialog).getByRole('button', { name: '取消' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());

    // If unbindPreview fails/times out while devices() hangs, the button STILL recovers immediately for a second try.
    const devicesSpy = vi.spyOn(devicesApi, 'devices');
    const devicesCallsBefore = devicesSpy.mock.calls.length;
    devicesSpy.mockImplementationOnce(() => new Promise(() => {}));
    unbindPreviewSpy.mockRejectedValueOnce(new LostAnswer());
    fireEvent.click(unbindBtn);
    expect(await screen.findByText(said('没有完成，请再试一次。'))).toBeTruthy();
    await waitFor(() => expect(devicesSpy.mock.calls.length).toBeGreaterThan(devicesCallsBefore));
    await waitFor(() => expect(unbindBtn.getAttribute('aria-disabled')).toBeNull());
    unbindPreviewSpy.mockResolvedValueOnce('unbind-retry');
    fireEvent.click(unbindBtn);
    const retryDialog = await screen.findByRole('dialog');
    expect(retryDialog.textContent).toContain(`解除 ${host} 的绑定？`);
    onMount.unmount();

    // 3. asNewCloud and asNewLocal both show lostLetters when letters is on and a mailbox is open;
    //    previewReset failure while rebind() hangs still frees the button for a second try.
    const rebindSpy = vi.spyOn(devicesApi, 'rebind').mockResolvedValue({ state: 'asNewOffered', reason: 'predecessor_unrecoverable' });
    vi.spyOn(devicesApi, 'rebindClaim').mockResolvedValue({ state: 'error', code: 'installation_unverified', reasonCode: 'predecessor_unrecoverable' });
    const previewResetSpy = vi.spyOn(devicesApi, 'previewReset').mockResolvedValue({ confirmationId: 'reset-1', healthConnected: false });
    writeClaimMarker({ kind: 'rebind', id: 'rebind-1', at: Date.now() });

    const cloudMount = mount('/settings/remote-access/connection', false, true);
    const asNewBtn = await screen.findByRole('button', { name: '作为一台新电脑重新绑定' });
    const rebindCallsBefore = rebindSpy.mock.calls.length;
    rebindSpy.mockImplementationOnce(() => new Promise(() => {}));
    previewResetSpy.mockRejectedValueOnce(new LostAnswer());
    fireEvent.click(asNewBtn);
    await waitFor(() => expect(rebindSpy.mock.calls.length).toBeGreaterThan(rebindCallsBefore));
    await waitFor(() => expect((asNewBtn as HTMLButtonElement).disabled).toBe(false));
    fireEvent.click(asNewBtn);
    const cloudDialog = await screen.findByRole('dialog');
    expect(previewResetSpy).toHaveBeenCalledTimes(2);
    expect(cloudDialog.textContent).toContain('邮箱会全部关掉，联系人要重新加。还在路上的信可能会丢，已经在这台电脑上的都留着。');
    cloudMount.unmount();

    vi.spyOn(devicesApi, 'devices').mockResolvedValue({ devices: [], unlinkedHealth: [], signedOut: [], bulk: null, unbind: { state: 'notUnbound', reason: 'invalidCredential' } });
    const localMount = mount('/settings/remote-access/connection', false, true);
    await waitFor(() => expect(devicesApi.devices).toHaveBeenCalled());
    fireEvent.click(await screen.findByRole('button', { name: '作为一台新电脑重新绑定' }));
    const localDialog = await screen.findByRole('dialog');
    expect(localDialog.textContent).toContain('这一步不会动 avibe.bot 上的任何东西。');
    expect(localDialog.textContent).toContain('邮箱会全部关掉，联系人要重新加。还在路上的信可能会丢，已经在这台电脑上的都留着。');
    localMount.unmount();
  });

  it('follows binding as a new computer whose answer was lost, and goes on to Devices once it is unbound', async () => {
    vi.spyOn(devicesApi, 'rebind').mockResolvedValue({ state: 'asNewOffered', reason: 'predecessor_unrecoverable' });
    vi.spyOn(devicesApi, 'rebindClaim').mockResolvedValue({ state: 'error', code: 'installation_unverified', reasonCode: 'predecessor_unrecoverable' });
    vi.spyOn(devicesApi, 'previewReset').mockResolvedValue({ confirmationId: 'reset-1', healthConnected: false });
    const devices = vi.spyOn(devicesApi, 'devices').mockResolvedValue({ devices: [], unlinkedHealth: [], signedOut: [], bulk: null });
    vi.spyOn(devicesApi, 'reset').mockImplementation(async () => {
      // It reached the instance; its answer did not reach the page.
      devices.mockResolvedValue({ devices: [], unlinkedHealth: [], signedOut: [], bulk: null, unbind: { state: 'unbound', host } });
      throw new LostAnswer();
    });
    writeClaimMarker({ kind: 'rebind', id: 'rebind-1', at: Date.now() });
    mount();

    fireEvent.click(await screen.findByRole('button', { name: '作为一台新电脑重新绑定' }));
    fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: '作为一台新电脑重新绑定' }));
    await waitFor(() => expect(screen.getByTestId('where').textContent).toBe('/settings/remote-access'));
    expect(readClaimMarker()).toBeNull();
  });

  it('goes on to the Devices page when the end was read before the confirmation\'s answer arrived', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    vi.spyOn(devicesApi, 'unbindPreview').mockResolvedValue('unbind-1');
    const devices = vi.spyOn(devicesApi, 'devices').mockResolvedValue({ devices: [], unlinkedHealth: [], signedOut: [], bulk: null });
    let answer: () => void = () => undefined;
    vi.spyOn(devicesApi, 'unbindCommit').mockImplementation(() => new Promise<void>((resolve) => {
      // It went through at once; the page reads that before this answer arrives.
      devices.mockResolvedValue({ devices: [], unlinkedHealth: [], signedOut: [], bulk: null, unbind: { state: 'unbound', host } });
      answer = resolve;
    }));
    mount();
    fireEvent.click(await screen.findByRole('button', { name: '解除绑定' }));
    fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: '解除绑定' }));
    await act(async () => { await vi.advanceTimersByTimeAsync(31_000); });
    expect(screen.getByTestId('where').textContent).toBe('/settings/remote-access/connection');
    await act(async () => { answer(); });
    await waitFor(() => expect(screen.getByTestId('where').textContent).toBe('/settings/remote-access'));
    vi.useRealTimers();
  });

  it('sets aside a device read begun before the press that answers after a newer one', async () => {
    vi.spyOn(devicesApi, 'unbindPreview').mockResolvedValue('unbind-1');
    const before = { devices: [], unlinkedHealth: [], signedOut: [], bulk: null };
    let slow: (value: typeof before) => void = () => undefined;
    const devices = vi.spyOn(devicesApi, 'devices').mockResolvedValue(before);
    vi.spyOn(devicesApi, 'unbindCommit').mockImplementation(async () => {
      devices.mockResolvedValue({ ...before, unbind: { state: 'unbinding' } });
    });
    mount();
    fireEvent.click(await screen.findByRole('button', { name: '解除绑定' }));
    const dialog = await screen.findByRole('dialog');
    // A read begun now (before the press) answers only after the press's own read.
    devices.mockImplementationOnce(() => new Promise((resolve) => { slow = resolve; }));
    window.dispatchEvent(new Event('focus'));
    fireEvent.click(within(dialog).getByRole('button', { name: '解除绑定' }));
    expect(await screen.findByText(said('正在解除绑定，会自动继续。'))).toBeTruthy();
    await act(async () => { slow(before); });
    expect(screen.getByText(said('正在解除绑定，会自动继续。'))).toBeTruthy();
    expect(screen.queryByRole('button', { name: '解除绑定' })).toBeNull();
  });

  it('goes back to 「解除绑定」 when a confirmation lost on its way began nothing', async () => {
    vi.spyOn(devicesApi, 'unbindPreview').mockResolvedValue('unbind-1');
    vi.spyOn(devicesApi, 'unbindCommit').mockRejectedValue(new LostAnswer());
    vi.spyOn(devicesApi, 'devices').mockResolvedValue({ devices: [], unlinkedHealth: [], signedOut: [], bulk: null });
    mount();
    fireEvent.click(await screen.findByRole('button', { name: '解除绑定' }));
    fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: '解除绑定' }));
    // The read after it reports no unbinding: nothing began, and the page says so.
    expect(await screen.findByText(said('没有完成，请再试一次。'))).toBeTruthy();
    expect(screen.getByRole('button', { name: '解除绑定' })).toBeTruthy();
    expect(screen.queryByText(said('正在解除绑定，会自动继续。'))).toBeNull();
  });

  it('once an unbinding it started has ended, goes on to the Devices page', async () => {
    vi.spyOn(devicesApi, 'unbindPreview').mockResolvedValue('unbind-1');
    const devices = vi.spyOn(devicesApi, 'devices').mockResolvedValue({ devices: [], unlinkedHealth: [], signedOut: [], bulk: null });
    vi.spyOn(devicesApi, 'unbindCommit').mockImplementation(async () => {
      devices.mockResolvedValue({ devices: [], unlinkedHealth: [], signedOut: [], bulk: null, unbind: { state: 'unbinding' } });
    });
    vi.useFakeTimers({ shouldAdvanceTime: true });
    mount();
    fireEvent.click(await screen.findByRole('button', { name: '解除绑定' }));
    fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: '解除绑定' }));
    expect(await screen.findByText(said('正在解除绑定，会自动继续。'))).toBeTruthy();

    devices.mockResolvedValue({ devices: [], unlinkedHealth: [], signedOut: [], bulk: null, unbind: { state: 'unbound', host } });
    await act(async () => { await vi.advanceTimersByTimeAsync(4000); });
    await waitFor(() => expect(screen.getByTestId('where').textContent).toBe('/settings/remote-access'));
    vi.useRealTimers();
  });

  it('until the Devices page is there, still says that the unbinding goes on, not that it did not finish', async () => {
    vi.spyOn(devicesApi, 'rebind').mockResolvedValue({ state: 'resetting' });
    vi.spyOn(devicesApi, 'unbindPreview').mockResolvedValue('unbind-1');
    const devices = vi.spyOn(devicesApi, 'devices').mockResolvedValue({ devices: [], unlinkedHealth: [], signedOut: [], bulk: null });
    vi.spyOn(devicesApi, 'unbindCommit').mockImplementation(async () => {
      devices.mockResolvedValue({ devices: [], unlinkedHealth: [], signedOut: [], bulk: null, unbind: { state: 'unbinding' } });
    });
    vi.useFakeTimers({ shouldAdvanceTime: true });
    // A page that takes its time: the router keeps this one on the screen for so long.
    const OnItsWay = lazy(() => new Promise<never>(() => undefined));
    const capabilities = { ...DENIED_INSTANCE_CAPABILITIES, can_manage_instance: true, is_instance_owner: true };
    render(
      <InstanceAuthorizationContext.Provider value={{ remote: false, instanceKind: 'personal', instanceRole: 'owner', capabilities }}>
        <MemoryRouter initialEntries={['/settings/remote-access/connection']}>
          <Suspense fallback={<div>fallback</div>}>
            <Routes>
              <Route path="/settings/remote-access/connection" element={<ConnectionPage />} />
              <Route path="/settings/remote-access" element={<OnItsWay />} />
            </Routes>
          </Suspense>
        </MemoryRouter>
      </InstanceAuthorizationContext.Provider>,
    );
    fireEvent.click(await screen.findByRole('button', { name: '解除绑定' }));
    fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: '解除绑定' }));
    expect(await screen.findByText(said('正在解除绑定，会自动继续。'))).toBeTruthy();

    // The instance clears its address first and reports the end after that.
    vi.spyOn(devicesApi, 'address').mockResolvedValue(null);
    vi.spyOn(devicesApi, 'status').mockResolvedValue({ ok: true, enabled: false, paired: false, running: false } as never);
    await act(async () => { await vi.advanceTimersByTimeAsync(4000); });
    expect(screen.getByText(said('正在解除绑定，会自动继续。'))).toBeTruthy();
    expect(screen.queryByText(said(i18n.t('devices.rebind.resetting')))).toBeNull();

    devices.mockResolvedValue({ devices: [], unlinkedHealth: [], signedOut: [], bulk: null, unbind: { state: 'unbound', host } });
    await act(async () => { await vi.advanceTimersByTimeAsync(4000); });
    vi.useRealTimers();
    expect(screen.getByText(said('正在解除绑定，会自动继续。'))).toBeTruthy();
    expect(screen.queryByText(said(i18n.t('devices.rebind.resetting')))).toBeNull();
    expect(screen.queryByRole('button', { name: '解除绑定' })).toBeNull();
  });

  it('whose own unbinding never began, does not take one from elsewhere for it', async () => {
    vi.spyOn(devicesApi, 'unbindPreview').mockResolvedValue('unbind-1');
    vi.spyOn(devicesApi, 'unbindCommit').mockRejectedValue(new LostAnswer());
    const rebind = vi.spyOn(devicesApi, 'rebind').mockResolvedValue({ state: 'ready' });
    const devices = vi.spyOn(devicesApi, 'devices').mockResolvedValue({ devices: [], unlinkedHealth: [], signedOut: [], bulk: null });
    vi.useFakeTimers({ shouldAdvanceTime: true });
    mount();
    fireEvent.click(await screen.findByRole('button', { name: '解除绑定' }));
    fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: '解除绑定' }));
    expect(await screen.findByText(said('没有完成，请再试一次。'))).toBeTruthy();

    const before = rebind.mock.calls.length;
    devices.mockResolvedValue({ devices: [], unlinkedHealth: [], signedOut: [], bulk: null, unbind: { state: 'unbound', host } });
    await act(async () => { await vi.advanceTimersByTimeAsync(40_000); });
    vi.useRealTimers();
    expect(screen.queryByText(said('正在解除绑定，会自动继续。'))).toBeNull();
    expect(rebind.mock.calls.length).toBeGreaterThan(before);
  });

  it('loaded during an unbinding, reads the binding anew when that has ended', async () => {
    const rebind = vi.spyOn(devicesApi, 'rebind').mockResolvedValue({ state: 'resetting' });
    const devices = vi.spyOn(devicesApi, 'devices').mockResolvedValue({ devices: [], unlinkedHealth: [], signedOut: [], bulk: null, unbind: { state: 'unbinding' } });
    vi.useFakeTimers({ shouldAdvanceTime: true });
    mount();
    expect(await screen.findByText(said('正在解除绑定，会自动继续。'))).toBeTruthy();
    rebind.mockResolvedValue(undefined);
    devices.mockResolvedValue({ devices: [], unlinkedHealth: [], signedOut: [], bulk: null, unbind: { state: 'unbound', host } });
    await act(async () => { await vi.advanceTimersByTimeAsync(4000); });
    vi.useRealTimers();
    expect(screen.queryByText(said(i18n.t('devices.rebind.resetting')))).toBeNull();
    expect(screen.getByTestId('where').textContent).toBe('/settings/remote-access/connection');
  });

  it('says a preview that did not go through, and lets 「解除绑定」 be pressed again', async () => {
    vi.spyOn(devicesApi, 'unbindPreview').mockRejectedValue(new DevicesApiError(409, 'operation_in_progress', {}));
    vi.spyOn(devicesApi, 'devices').mockResolvedValue({ devices: [], unlinkedHealth: [], signedOut: [], bulk: null });
    mount();
    fireEvent.click(await screen.findByRole('button', { name: '解除绑定' }));
    expect(await screen.findByText(said('没有完成，请再试一次。'))).toBeTruthy();
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(screen.getByRole('button', { name: '解除绑定' })).toBeTruthy();
  });

  it('says what the instance reports about an unbinding: refused as not eligible, or left for this computer', async () => {
    const devices = vi.spyOn(devicesApi, 'devices').mockResolvedValue({ devices: [], unlinkedHealth: [], signedOut: [], bulk: null, unbind: { state: 'notUnbound', reason: 'ineligible' } });
    const { unmount } = mount();
    expect(await screen.findByText(said('没有解除绑定，什么都没变。'))).toBeTruthy();
    expect(screen.queryByRole('button', { name: '解除绑定' })).toBeNull();
    unmount();

    devices.mockResolvedValue({ devices: [], unlinkedHealth: [], signedOut: [], bulk: null, unbind: { state: 'repair' } });
    mount();
    expect(await screen.findByText(said('这台电脑的绑定记录有问题，这一页处理不了。请在这台电脑的终端运行 vibe remote rebind。'))).toBeTruthy();
    expect(screen.queryByRole('button', { name: '解除绑定' })).toBeNull();
  });

  it('points to the terminal command for a binding record this page cannot handle', async () => {
    vi.spyOn(devicesApi, 'rebind').mockRejectedValue(new DevicesApiError(409, 'local_binding_unavailable', {}));
    mount();
    expect(await screen.findByText(said('这台电脑的绑定记录有问题，这一页处理不了。请在这台电脑的终端运行 vibe remote rebind。'))).toBeTruthy();
    expect(screen.queryByText(said('现在读不到这台电脑的绑定状态。'))).toBeNull();
    expect(screen.queryByRole('button', { name: '重新绑定' })).toBeNull();
  });

  it('says why a bind-again that came back refused did not happen, and lets it be tried again', async () => {
    writeClaimMarker({ kind: 'rebind', id: 'rebind-1', at: Date.now() });
    const follow = vi.spyOn(devicesApi, 'rebindClaim').mockResolvedValue({ state: 'pending' });
    const cancel = vi.spyOn(devicesApi, 'cancelRebind').mockResolvedValue();
    mount('/settings/remote-access/connection?claim_error=invalid_return');

    expect(await screen.findByText(said('没有重新绑定：从 avibe.bot 回来的这一步没有通过验证，什么都没有改变。请再试一次。'))).toBeTruthy();
    await waitFor(() => expect(cancel).toHaveBeenCalledWith('rebind-1'));
    expect(follow).not.toHaveBeenCalled();
    expect(readClaimMarker()).toBeNull();
    expect((screen.getByRole('button', { name: '重新绑定' }) as HTMLButtonElement).disabled).toBe(false);
  });

  it('names the way in the terminal for an organization, whose Avibe avibe.bot does not bind again from this page', async () => {
    vi.spyOn(devicesApi, 'rebind').mockResolvedValue({ state: 'ready' });
    const way = said('这个 Avibe 属于一个组织，要在终端里重新绑定：在运行 Avibe 的那台电脑上打开终端，运行 vibe remote login，用拥有这个 Avibe 的账号登录。');
    const keeps = said('地址、能打开它的人和对话都不变；手机和浏览器可能要重新登录一次。');
    const page = mount(undefined, false, undefined, 'organization');
    expect(await screen.findByText(way)).toBeTruthy();
    expect(screen.getByText(keeps)).toBeTruthy();
    expect(screen.queryByRole('button', { name: '重新绑定' })).toBeNull();
    page.unmount();

    // Also from afar, where there is no page at the computer to send him to.
    const afar = mount(undefined, true, undefined, 'organization');
    expect(await screen.findByText(way)).toBeTruthy();
    afar.unmount();

    // In Avibe Desktop nothing goes on in a browser; and what avibe.bot refuses may not come back as it was.
    const inBrowser = said('重新绑定会在这台电脑的浏览器里继续。');
    const desktop = view({ rebind: { state: 'ready', organization: true, rejected: true }, rebindNeedsBrowser: true });
    expect(screen.getByText(way)).toBeTruthy();
    expect(screen.queryByText(inBrowser)).toBeNull();
    expect(screen.queryByText(keeps)).toBeNull();
    desktop.unmount();
    view({ rebind: { state: 'ready' }, rebindNeedsBrowser: true });
    expect(screen.getByText(inBrowser)).toBeTruthy();
  });

  it('offers nothing after an unexplained refusal, and continues an unfinished attempt instead of starting one', async () => {
    vi.spyOn(devicesApi, 'rebind').mockResolvedValue({ state: 'ready', refusal: { code: 'binding_unavailable' } });
    const { unmount } = mount();
    expect(await screen.findByText(said('avibe.bot 拒绝了这次请求，没有给出原因。什么都没有绑定。'))).toBeTruthy();
    expect(screen.queryByRole('button', { name: '作为一台新电脑重新绑定' })).toBeNull();
    unmount();

    vi.spyOn(devicesApi, 'rebind').mockResolvedValue({ state: 'recovering' });
    mount();
    expect(await screen.findByText(said('Avibe 正在继续那一次，不会开始新的绑定。'))).toBeTruthy();
    expect(screen.queryByRole('button', { name: '重新绑定' })).toBeNull();
  });
});

describe('ConnectionPageView', () => {
  const line = (change: TunnelChange) => {
    const { unmount } = view({ connection: connection({ change }) });
    const text = screen.getByRole('status').textContent;
    unmount();
    return text;
  };

  it('has one status line for a changed tunnel setting and no keep button', () => {
    expect(line({ setting: 'protocol', state: 'applied' })).toBe('已生效');
    // Stored while no tunnel was running: saved, never said to be in effect.
    expect(line({ setting: 'protocol', state: 'applied', saved: true })).toBe('已保存');
    expect(line({ setting: 'protocol', state: 'restored', reason: 'verification_failed', from: 'auto' })).toBe('没连上，已改回「自动」');
    expect(line({ setting: 'outbound', state: 'restoring', from: '' })).toBe('正在改回「跟随系统」');
    view({ connection: connection({ change: { setting: 'protocol', state: 'verifying' } }) });
    expect(screen.queryByRole('button', { name: /保留/ })).toBeNull();
    expect(screen.getByRole('radio', { name: 'QUIC' }).hasAttribute('disabled')).toBe(true);
  });

  it('says more than one binding record at avibe.bot in its own sentence, and points to binding again only where that exists', () => {
    const refused = view({ address: address(), rename: { step: 'form', name: 'maxwell', refusal: { code: 'rebind_required' } }, rebind: { state: 'ready' } });
    expect(screen.getByText(said('没有改：avibe.bot 上这台电脑有不止一条绑定记录，avibe.bot 选不出该用哪一条。先重新绑定远程访问，再改一次。'))).toBeTruthy();
    refused.unmount();

    // Found while reading the name's state: said in the domain's row, beside the way out.
    const read = view({ address: address({ eligible: false, stateError: 'rebind_required' }), rebind: { state: 'ready' } });
    expect(screen.getByText(said('avibe.bot 上这台电脑有不止一条绑定记录，所以这里的域名信息可能不是最新的。先重新绑定远程访问。'))).toBeTruthy();
    read.unmount();
    // Without binding again on this instance, nothing sends anyone there.
    const without = view({ address: address({ eligible: false, stateError: 'rebind_required' }) });
    expect(document.body.textContent).not.toContain('重新绑定');
    without.unmount();

    // The three refusals whose way out is binding again say only their reason there.
    for (const [code, reason] of [
      ['pairing_invalid', '没有改：avibe.bot 不再接受这台电脑的绑定。'],
      ['remote_access_configuration_mismatch', '没有改：avibe.bot 上的记录和这台电脑的远程访问配置对不上。'],
      ['rebind_required', '没有改：avibe.bot 上这台电脑有不止一条绑定记录，avibe.bot 选不出该用哪一条。'],
    ] as const) {
      const bare = view({ address: address(), rename: { step: 'form', name: 'maxwell', refusal: { code } } });
      expect(screen.getByText(said(reason))).toBeTruthy();
      expect(document.body.textContent).not.toContain('重新绑定');
      bare.unmount();
      // Found again when the page is reopened: the same, in the domain's row.
      const reopened = view({ address: address({ operation: { state: 'failed', hostname: 'maxwell-app.avibe.bot', error: { code } } }) });
      expect(document.body.textContent).toContain(reason.replace('没有改：', ''));
      expect(document.body.textContent).not.toContain('重新绑定');
      reopened.unmount();
    }
  });

  it('marks the path this device really uses, and never calls a relayed one direct', () => {
    const inUse = () => Array.from(document.querySelectorAll('[role="switch"]'))
      .filter((each) => each.parentElement?.textContent?.includes('使用中'))
      .map((each) => each.getAttribute('aria-label'));
    const app = { remote: true, via: 'direct' as const, preference: { mode: 'automatic' as const, reverted: null } };
    const relay = { enabled: true, connected: true };

    // The phone App on the relay: the stream came in by the direct ingress, the path is the relay.
    const relayed = view({ ...app, path: { kind: 'relay', rttMs: 85 }, connection: connection({ relay }) });
    expect(inUse()).toEqual(['中继']);
    relayed.unmount();
    // The same where this instance shows no relay row: nothing is marked.
    const noRow = view({ ...app, path: { kind: 'relay', rttMs: 85 } });
    expect(document.body.textContent).not.toContain('使用中');
    noRow.unmount();
    // A direct path, of either kind, marks 「直连」.
    const punched = view({ ...app, path: { kind: 'punched', family: 'ipv6', rttMs: 38 }, connection: connection({ relay }) });
    expect(inUse()).toEqual(['直连']);
    punched.unmount();
    // The App names no path yet (or never does): it may be the relay, so nothing is marked.
    const unnamed = view({ ...app, path: null, connection: connection({ relay }) });
    expect(document.body.textContent).not.toContain('使用中');
    unnamed.unmount();
    // A browser has only its stream, which is the tunnel.
    view({ remote: true, via: 'tunnel' });
    expect(screen.getByText('使用中')).toBeTruthy();
    expect(inUse()).toEqual([]);
  });

  it('shows the certificate without a date when it is expired, and no last-connection race', () => {
    view({ diagnostics: { status: null, diagnostics: null, now: Date.now(), direct: { certificate: null } } });
    const rows = screen.getByTestId('direct-details');
    expect(rows.textContent).toContain('没有有效的证书');
    expect(rows.textContent).not.toContain('最近一次连接');
  });

  it('shows nothing measured until 「测速」 has run, then the median and worst per path with its route', () => {
    const onMeasure = vi.fn();
    const { unmount } = view({ onMeasure, diagnostics: { status: null, diagnostics: null, now: Date.now(), measure: {} } });
    const section = screen.getByTestId('direct-measure');
    expect(section.querySelector('dl')).toBeNull();
    fireEvent.click(within(section).getByRole('button', { name: /测速/ }));
    expect(onMeasure).toHaveBeenCalled();
    unmount();

    const leg = (extra: object) => ({ scope: null, relayRegion: null, ok: 5, medianMs: 38, maxMs: 52, error: null, ...extra });
    view({ diagnostics: { status: null, diagnostics: null, now: Date.now(), measure: { result: {
      measuredAt: Date.now(), samples: 5,
      current: leg({ kind: 'relay', relayRegion: 'euw1', medianMs: 85, maxMs: 140 }) as never,
      tunnel: leg({ kind: 'tunnel', ok: 3, medianMs: 212, maxMs: 1430, error: 'timeout' }) as never,
    } } } });
    const rows = screen.getByTestId('direct-measure').textContent;
    expect(rows).toContain('中继 · euw1');
    expect(rows).toContain('中位 85 ms · 最慢 140 ms');
    expect(rows).toContain('中位 212 ms · 最慢 1.4 s（5 次中 3 次完成）');
    expect(rows).toMatch(/今天 \d{2}:\d{2} 测得/);
  });

  it('says a path not in use, one that never completed, and a measurement already running', () => {
    view({ diagnostics: { status: null, diagnostics: null, now: Date.now(), measure: { error: 'busy', result: {
      measuredAt: Date.now(), samples: 5, current: null,
      tunnel: { kind: 'tunnel', scope: null, relayRegion: null, ok: 0, medianMs: null, maxMs: null, error: 'failed' },
    } } } });
    const rows = screen.getByTestId('direct-measure').textContent;
    expect(rows).toContain('直连或中继现在没有在用');
    expect(rows).toContain('没有完成：连接失败');
    expect(rows).toContain('另一次测速还在进行，请稍后再试。');
  });

  it('shows the relay only on an instance enrolled in the trial', () => {
    const { unmount } = view();
    expect(screen.queryByRole('switch', { name: '中继' })).toBeNull();
    unmount();
    view({ connection: connection({ relay: { enabled: false, connected: false, unavailable: 'direct_permission_required' } }) });
    expect(screen.getByRole('switch', { name: '中继' }).hasAttribute('disabled')).toBe(true);
    expect(screen.getByText(said('暂时开不了：这个 Avibe 还没有拿到直连的许可。'))).toBeTruthy();
  });

  it('lists exactly the settings that went back to automatic, and says the temporary route in one line', () => {
    view({ connection: connection({
      returnedToAutomatic: { at: '2026-11-21T01:00:00.000Z', changes: [{ setting: 'protocol', from: 'http2' }] },
      temporaryRoute: { protocol: 'http2', differences: ['ipFamily'] },
    }) });
    const returned = screen.getByText(said('固定的设置已改回自动'));
    expect(returned.textContent).toContain('传输协议（原来是「HTTP/2」）');
    expect(returned.textContent).not.toContain('边缘网络 IP');
    expect(returned.textContent).not.toContain('出口网卡');
    expect(screen.getByText(said('隧道现在临时用 HTTP/2 连着，没有按固定的边缘网络 IP；保存的设置没有变。'))).toBeTruthy();
  });

  it('offers this device 「自动」 and 「仅 Cloudflare 隧道」 only where 「仅直连和中继」 is not offered, and never a number of seconds', () => {
    view({ remote: true, preference: { mode: 'tunnel', reverted: { at: '2026-11-21T01:00:00.000Z', reason: 'unreachable', from: 'tunnel' } } });
    const choice = screen.getByRole('radiogroup', { name: '这台设备' });
    expect(within(choice).getAllByRole('radio').map((each) => each.textContent?.slice(0, 2))).toEqual(['自动', '仅 ']);
    expect(document.body.textContent).not.toContain('仅直连和中继');
    expect(document.body.textContent).not.toMatch(/\d+\s*秒/);
  });

  it('offers 「仅直连和中继」 third where it is offered, and keeps it listed while it is the choice', () => {
    const { unmount } = view({ remote: true, directOnly: true, preference: { mode: 'automatic', reverted: null } });
    const choice = screen.getByRole('radiogroup', { name: '这台设备' });
    const radios = within(choice).getAllByRole('radio');
    expect(radios.map((each) => each.textContent?.slice(0, 2))).toEqual(['自动', '仅 ', '仅直']);
    expect(radios[2].textContent).toContain('每次打开先经 Cloudflare 隧道找到这台电脑，之后只走直连和中继；隧道不通时打不开。');
    unmount();

    // Chosen, then direct turned off on the instance: the choice made is still the one shown.
    view({ remote: true, directOnly: false, preference: { mode: 'direct', reverted: null } });
    expect(screen.getByRole('radio', { name: /^仅直连和中继/ }).getAttribute('aria-checked')).toBe('true');
  });

  it('says under 「仅直连和中继」 when the App takes it only after it is opened again', () => {
    const { unmount } = view({ remote: true, directOnly: true, preference: { mode: 'direct', reverted: null, pendingRelaunch: true } });
    const option = screen.getByRole('radio', { name: /^仅直连和中继/ });
    expect(option.textContent).toContain('重新打开 App 后生效。');
    unmount();
    const unset = view({ remote: true, directOnly: true, preference: { mode: 'direct', reverted: null } });
    expect(document.body.textContent).not.toContain('重新打开 App 后生效');
    unset.unmount();
    // Never under the option while another one is chosen, whatever the shell sends.
    view({ remote: true, directOnly: true, preference: { mode: 'automatic', reverted: null, pendingRelaunch: true } });
    expect(document.body.textContent).not.toContain('重新打开 App 后生效');
  });

  it('says which choice went back to automatic, and by which shell', () => {
    const at = '2026-11-21T01:00:00.000Z';
    const { unmount } = view({ remote: true, directOnly: true, preference: { mode: 'automatic', reverted: { at, reason: 'unreachable', from: 'direct' } } });
    expect(document.body.textContent).toMatch(/「仅直连和中继」.*连不上，App 已自己改回「自动」。/);
    unmount();

    view({ remote: true, directOnly: true, choiceShell: 'desktop', preference: { mode: 'automatic', reverted: { at, reason: 'unreachable', from: 'direct' } } });
    expect(document.body.textContent).toMatch(/「仅直连和中继」.*连不上，Avibe Desktop 已自己改回「自动」。/);
    expect(document.body.textContent).toContain('选「仅直连和中继」后连不上，Avibe Desktop 会自己改回「自动」。');
  });

  it('renders the short rename sheet (4 bullets with Health, 3 without, no notifications/device list, keyboard order field → 改名后 → 继续 → 取消) and retired rows without Clean-up', async () => {
    const retired = { hostname: 'studio-app.avibe.bot', releaseAt: '2028-02-01T12:00:00.000Z' };
    const withHealth = view({
      address: address({ releaseAtIfChangedNow: '2028-02-01T12:00:00.000Z', healthConnected: true, retired: [retired] }),
      rename: { step: 'form', name: 'maxwell' },
      onRenameNameChange: vi.fn(),
      now: Date.parse('2028-01-02T12:00:00.000Z'),
    });
    expect(screen.getByText(said(/^给你留到 2月1日$/))).toBeTruthy();
    expect(screen.queryByRole('button', { name: '清理情况' })).toBeNull();
    const dialog = screen.getByRole('dialog');
    const bullets = Array.from(dialog.querySelectorAll('ul li')).map((li) => li.textContent?.trim());
    expect(bullets).toEqual([
      '所有设备都会退出，要用新地址重新登录。',
      '已经发出去的展示页和文件链接会失效。',
      'iPhone 上的健康要重新连接一次。',
      `${host} 给你留到 2月1日，这期间只有你能拿回来。之后，它可能会通到别人那里。`,
    ]);
    expect(dialog.textContent).not.toContain('通知会自己恢复');
    expect(dialog.textContent).not.toContain('你的设备');
    // DOM / keyboard order: input -> list 「改名后」 -> 继续 -> 取消, with nothing focusable inside the 「改名后」 block.
    const input = within(dialog).getByRole('textbox', { name: '新名称' });
    const list = dialog.querySelector('ul')!;
    const cont = within(dialog).getByRole('button', { name: '继续' });
    const cancel = within(dialog).getByRole('button', { name: '取消' });
    expect(input.compareDocumentPosition(list) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(list.compareDocumentPosition(cont) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(cont.compareDocumentPosition(cancel) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(list.closest('div')?.querySelectorAll('button, a, input, [tabindex]').length).toBe(0);
    withHealth.unmount();

    // Without Health connected: 3 bullets (EN).
    await i18n.changeLanguage('en');
    const noHealth = view({
      address: address({ releaseAtIfChangedNow: '2028-02-01T12:00:00.000Z', healthConnected: false }),
      rename: { step: 'form', name: 'maxwell' },
      now: Date.parse('2028-01-02T12:00:00.000Z'),
    });
    const enBullets = Array.from(screen.getByRole('dialog').querySelectorAll('ul li')).map((li) => li.textContent?.trim());
    expect(enBullets).toEqual([
      'Every device is signed out and signs in again at the new address.',
      'Show Page and file links already sent stop working.',
      `${host} is kept for you until February 1, and only you can take it back. After that, it may lead to someone else.`,
    ]);
    noHealth.unmount();

    // With Health connected in EN: proposed Health line appears 3rd.
    const enHealth = view({
      address: address({ releaseAtIfChangedNow: '2028-02-01T12:00:00.000Z', healthConnected: true }),
      rename: { step: 'form', name: 'maxwell' },
      now: Date.parse('2028-01-02T12:00:00.000Z'),
    });
    expect(Array.from(screen.getByRole('dialog').querySelectorAll('ul li'))[2]?.textContent?.trim()).toBe('Reconnect Health on the iPhone once.');
    enHealth.unmount();
  });

  it('splits sign-out copy by readerPrincipal === local, drops cannot-be-undone, and omits rename browser residue notes (EN and ZH)', async () => {
    const futureIso = '2028-02-01T12:00:00.000Z';
    const addr = address({ releaseAtIfChangedNow: futureIso });
    vi.spyOn(devicesApi, 'address').mockResolvedValue(addr);
    vi.spyOn(devicesApi, 'previewRename').mockResolvedValue({
      confirmationId: 'conf-local', hostname: 'maxwell-app.avibe.bot', isReturn: false, holdDays: 30,
      releaseAt: futureIso, healthConnected: false,
    });

    const localRun = mount('/settings/remote-access/connection/address', false, undefined, 'personal', 'local');
    const input = await screen.findByRole('textbox', { name: '新名称' });
    let text = screen.getByRole('dialog').textContent ?? '';
    expect(text).toContain('其他设备都会退出，要用新地址重新登录。这台电脑不受影响。');
    expect(text).toContain(`${host} 给你留到 2月1日，这期间只有你能拿回来。之后，它可能会通到别人那里。`);
    expect(screen.queryByRole('note')).toBeNull();
    fireEvent.change(input, { target: { value: 'maxwell' } });
    fireEvent.click(screen.getByRole('button', { name: '继续' }));
    await screen.findByText('改成 maxwell-app.avibe.bot？');
    text = screen.getByRole('dialog').textContent ?? '';
    expect(text).not.toContain('这不能撤销');
    expect(text).toContain(`${host} 立即停用。其他设备都会退出，要用新地址重新登录。这台电脑不受影响。`);
    localRun.unmount();

    // LAN browser (`remote: false`, `readerPrincipal: null`) in EN must NOT say "This computer is not affected."
    await i18n.changeLanguage('en');
    const lanRun = mount('/settings/remote-access/connection/address', false, undefined, 'personal', null);
    const enInput = await screen.findByRole('textbox', { name: 'New name' });
    text = screen.getByRole('dialog').textContent ?? '';
    expect(text).toContain('Every device is signed out and signs in again at the new address.');
    expect(text).not.toContain('This computer is not affected.');
    expect(text).toContain(`${host} is kept for you until February 1, and only you can take it back. After that, it may lead to someone else.`);
    expect(screen.queryByRole('note')).toBeNull();
    fireEvent.change(enInput, { target: { value: 'maxwell' } });
    fireEvent.click(screen.getByRole('button', { name: 'Continue' }));
    await screen.findByText('Change to maxwell-app.avibe.bot?');
    text = screen.getByRole('dialog').textContent ?? '';
    expect(text).not.toContain('This cannot be undone');
    expect(text).toContain(`${host} stops working at once and every device is signed out, this one included.`);
    lanRun.unmount();
  });

  it('shows "Usually a minute or two." on pending rename ONLY when taking an old name back', async () => {
    const { unmount } = view({ rename: { step: 'pending', hostname: 'studio-app.avibe.bot', isReturn: true } });
    expect(screen.getByRole('dialog').textContent).toContain('一般一两分钟。');
    unmount();

    const ordinary = view({ rename: { step: 'pending', hostname: 'fresh-app.avibe.bot', isReturn: false } });
    expect(screen.getByRole('dialog').textContent).not.toContain('一般一两分钟');
    ordinary.unmount();

    await i18n.changeLanguage('en');
    const enReturn = view({ rename: { step: 'pending', hostname: 'studio-app.avibe.bot', isReturn: true } });
    expect(screen.getByRole('dialog').textContent).toContain('Usually a minute or two.');
    enReturn.unmount();

    view({ rename: { step: 'pending', hostname: 'fresh-app.avibe.bot' } });
    expect(screen.getByRole('dialog').textContent).not.toContain('Usually a minute or two.');
  });

  it('shows the past-due sentence on Settings rows when releaseAt <= now, hides the name line in the done dialog when past due, omits past chip dates, and uses limit on limit refusals', async () => {
    const nowMs = Date.parse('2028-02-10T12:00:00.000Z');
    const past = { hostname: 'old-app.avibe.bot', releaseAt: '2028-02-01T12:00:00.000Z' };
    const future = { hostname: 'later-app.avibe.bot', releaseAt: '2028-03-01T12:00:00.000Z' };
    const undated = { hostname: 'nodate-app.avibe.bot' };

    const settingsRun = view({ address: address({ retired: [past, future, undated] }), now: nowMs });
    expect(screen.getByText(said(/^30 天已经过了，随时可能通到别人那里。现在还能拿回来。$/))).toBeTruthy();
    expect(screen.getByText(said(/^给你留到 3月1日$/))).toBeTruthy();
    expect(screen.getByText(said(/^给你留着$/))).toBeTruthy();
    settingsRun.unmount();

    // Box (`done` dialog) hides the old-name line once releaseAt <= now.
    const pastDone = view({
      host: 'maxwell-app.avibe.bot',
      address: address({ hostname: 'maxwell-app.avibe.bot', retired: [past] }),
      rename: { step: 'done', hostname: 'maxwell-app.avibe.bot', previous: past.hostname, retired: past },
      now: nowMs,
    });
    const pastDoneText = screen.getByRole('dialog').textContent ?? '';
    expect(pastDoneText).toContain('域名已改为 maxwell-app.avibe.bot');
    expect(pastDoneText).not.toContain('old-app.avibe.bot');
    expect(pastDoneText).not.toContain('给你留');
    expect(pastDoneText).not.toContain('30 天');
    pastDone.unmount();

    // Limit refusal uses `limit` (10), not `held` (11), and omits earliest date when already past.
    await i18n.changeLanguage('en');
    const limitFuture = view({
      address: address({ retired: [past, future] }),
      rename: { step: 'form', name: 'fresh', refusal: { code: 'name_holding_limit_reached', limit: 10, held: 11, earliestReleaseAt: '2028-03-01T12:00:00.000Z' } },
      now: nowMs,
    });
    const futureText = screen.getByRole('dialog').textContent ?? '';
    expect(futureText).toContain('This account has reached its limit of 10 names, including names you gave up in the last 30 days. The next one becomes free on March 1.');
    // Past-due take-back chip omits `until` date; future chip keeps it.
    expect(futureText).not.toContain('until February 1');
    expect(futureText).toContain('until March 1');
    limitFuture.unmount();

    view({
      rename: { step: 'form', name: 'fresh', refusal: { code: 'name_holding_limit_reached', limit: 10, held: 10, earliestReleaseAt: '2028-02-01T12:00:00.000Z' } },
      now: nowMs,
    });
    const pastLimitText = screen.getByRole('dialog').textContent ?? '';
    expect(pastLimitText).toContain('This account has reached its limit of 10 names, including names you gave up in the last 30 days.');
    expect(pastLimitText).not.toContain('becomes free on');
  });
});
