/** @vitest-environment jsdom */

import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const apiCtx = vi.hoisted(() => ({
  getConfig: vi.fn(),
  getAuthSession: vi.fn(),
}));
const pwaNav = vi.hoisted(() => ({
  openLinkInNewContext: vi.fn(),
}));
const desktopBridge = vi.hoisted(() => ({
  hasDesktopClient: vi.fn(() => false),
}));

vi.mock('@/context/ApiContext', () => ({ useApi: () => apiCtx }));
vi.mock('@/context/ToastContext', () => ({ useToast: () => ({ showToast: vi.fn() }) }));
vi.mock('@/desktop/bridge', () => ({ hasDesktopClient: desktopBridge.hasDesktopClient }));
vi.mock('@/lib/pwaNavigation', () => ({
  openLinkInNewContext: pwaNav.openLinkInNewContext,
}));

import { AuthGuard } from '@/App';
import { AccessBlocked } from '@/components/AccessBlocked';
import { OWNER_INSTANCE_CAPABILITIES } from '@/lib/sessionInfo';
import i18n from '../../i18n';
import en from '../../i18n/en.json';
import zh from '../../i18n/zh.json';
import { DevicesApiError, devicesApi } from './api';
import { ConnectionPage } from './ConnectionPage';
import { DevicesPage } from './DevicesPage';
import { said } from './testText';
import type { Device, RebindState, SignInAttempt } from './types';
import { rebindFromWire, rebindRefusal, signInAttemptFromWire } from './wire';

const HOST = 'max-app.avibe.bot';
const USER_URL = 'https://avibe.bot/connect/ABCD-1234';

const macbook: Device = {
  id: 'host',
  group: 'mine',
  kind: 'host',
  name: 'MacBook Pro',
  client: { kind: 'runtime' },
  self: true,
  functions: [{ kind: 'computerUse', status: 'ready' }],
};

function mountDevices(instanceKind: 'personal' | 'organization' = 'personal') {
  apiCtx.getConfig.mockResolvedValue({ mode: 'self_host', setup_state: { needs_setup: false } });
  apiCtx.getAuthSession.mockResolvedValue({
    remote: false as const,
    instance_kind: instanceKind,
    instance_role: 'owner' as const,
    capabilities: OWNER_INSTANCE_CAPABILITIES,
    author_id: 'local',
  });
  return render(
    <MemoryRouter initialEntries={['/settings/remote-access']}>
      <AuthGuard>
        <Routes>
          <Route path="/settings/remote-access" element={<DevicesPage />} />
        </Routes>
      </AuthGuard>
    </MemoryRouter>,
  );
}

describe('Damaged binding sign-in recovery (can_sign_in: true)', () => {
  const originalExecCommand = document.execCommand;
  const originalClipboard = navigator.clipboard;

  beforeEach(async () => {
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: { writeText: vi.fn().mockResolvedValue(undefined) },
    });
    document.execCommand = vi.fn(() => true);
    window.localStorage.clear();
    window.sessionStorage.clear();

    await i18n.changeLanguage('zh');
    apiCtx.getConfig.mockReset();
    apiCtx.getAuthSession.mockReset();
    pwaNav.openLinkInNewContext.mockReset();
    desktopBridge.hasDesktopClient.mockReset();
    desktopBridge.hasDesktopClient.mockReturnValue(false);

    vi.spyOn(devicesApi, 'devices').mockResolvedValue({
      devices: [macbook],
      unlinkedHealth: [],
      signedOut: [],
      bulk: null,
      deviceClearAction: null,
    });
    vi.spyOn(devicesApi, 'activity').mockResolvedValue({ items: [], nextCursor: null });
    vi.spyOn(devicesApi, 'address').mockResolvedValue({
      hostname: HOST,
      eligible: false,
      retired: [],
      healthConnected: false,
    });
    vi.spyOn(devicesApi, 'rebindOffered').mockResolvedValue(true);
  });

  afterEach(() => {
    vi.useRealTimers();
    cleanup();
    vi.restoreAllMocks();
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: originalClipboard,
    });
    document.execCommand = originalExecCommand;
  });

  it('parses can_sign_in and active attempt (with user_url) from GET /api/remote-access/rebind', () => {
    expect(rebindFromWire({
      binding_state: 'needs_reentry',
      next_action: 'confirm_as_new',
      can_sign_in: true,
      attempt: { claim_id: 'c1', state: 'pending', user_url: USER_URL, expires_at: '2026-12-30T20:00:00Z' },
    })).toEqual({
      state: 'damaged',
      canSignIn: true,
      attempt: { claimId: 'c1', state: 'pending', userUrl: USER_URL, expiresAt: '2026-12-30T20:00:00Z' },
    });

    // Ended attempts are ignored even if an older server left one on overview.
    expect(rebindFromWire({
      binding_state: 'needs_reentry',
      next_action: 'confirm_as_new',
      can_sign_in: true,
      attempt: { claim_id: 'c0', state: 'declined', code: 'declined' },
    })).toEqual({
      state: 'damaged',
      canSignIn: true,
    });

    // can_sign_in: false stays on fallback.
    expect(rebindFromWire({
      binding_state: 'needs_reentry',
      next_action: 'confirm_as_new',
      can_sign_in: false,
      attempt: null,
    })).toEqual({
      state: 'damaged',
    });

    // signInAttemptFromWire preserves confirming_account_email for other_account, and rebindRefusal validates it.
    expect(signInAttemptFromWire({
      claim_id: 'c_other',
      state: 'error',
      code: 'other_account',
      confirming_account_email: 'wrong@example.test',
    })).toEqual({
      claimId: 'c_other',
      state: 'error',
      code: 'other_account',
      confirmingEmail: 'wrong@example.test',
    });
    expect(rebindRefusal('other_account', undefined, { confirmingEmail: 'wrong@example.test' })).toEqual({
      code: 'other_account',
      email: 'wrong@example.test',
    });
    expect(rebindRefusal('other_account', undefined, { confirmingEmail: 'not an email' })).toEqual({
      code: 'other_account',
    });
    expect(rebindRefusal('other_account')).toEqual({
      code: 'other_account',
    });
  });

  it.each([
    ['personal', zh.devices.reach.held.signInBody],
    ['organization', zh.devices.reach.held.signInBodyOrganization],
  ] as const)('renders Product sign-in copy and small clear link for %s computer when can_sign_in is true', async (kind, expectedBody) => {
    vi.spyOn(devicesApi, 'status').mockResolvedValue({
      ok: true, enabled: true, paired: true, running: false, pid_state: 'none', public_url: `https://${HOST}`,
    } as never);
    vi.spyOn(devicesApi, 'remoteCredentialsDamaged').mockResolvedValue(true);
    vi.spyOn(devicesApi, 'rebind').mockResolvedValue({ state: 'damaged', canSignIn: true });

    mountDevices(kind);
    expect(await screen.findByText('需要重新登录一次')).toBeTruthy();
    expect(screen.getByText(expectedBody)).toBeTruthy();
    expect(screen.getByRole('button', { name: '重新登录' })).toBeTruthy();
    expect(screen.getByRole('button', { name: '登不上原来的账号？清除绑定，当作一台新电脑' })).toBeTruthy();
    // Old fallback button is not shown when can_sign_in is true.
    expect(screen.queryByRole('button', { name: zh.devices.reach.held.damagedAction })).toBeNull();
  });

  it.each([true, false])('starts sign-in, opens user_url, polls to bound, refreshes session/devices, and shows health_reconnect=%s notice only when true', async (healthReconnect) => {
    let damaged = true;
    let running = false;
    vi.spyOn(devicesApi, 'status').mockImplementation(async () => ({
      ok: true,
      enabled: true,
      paired: true,
      running,
      pid_state: running ? 'cloudflared' : 'none',
      public_url: `https://${HOST}`,
      tunnel_quality: running ? {
        state: 'good',
        sampled_at: new Date().toISOString(),
        ha_connections: 4,
        rtt_ms: { median: 45 },
        recovery: { state: 'idle' },
      } : undefined,
    }) as never);
    vi.spyOn(devicesApi, 'remoteCredentialsDamaged').mockImplementation(async () => damaged);
    vi.spyOn(devicesApi, 'rebind').mockImplementation(async (): Promise<RebindState> => (
      damaged ? { state: 'damaged', canSignIn: true } : { state: 'ready' }
    ));

    const startSpy = vi.spyOn(devicesApi, 'startDamagedSignIn').mockResolvedValue({
      claimId: 'claim_1',
      userUrl: USER_URL,
      expiresAt: '2026-12-30T20:00:00Z',
    });
    const states: SignInAttempt[] = [
      { claimId: 'claim_1', state: 'waiting', userUrl: USER_URL },
      { claimId: 'claim_1', state: 'pairing' },
      { claimId: 'claim_1', state: 'bound', ...(healthReconnect ? { healthReconnect: true } : {}) },
    ];
    const pollSpy = vi.spyOn(devicesApi, 'damagedSignInState').mockImplementation(async () => {
      const next = states.shift() ?? { claimId: 'claim_1', state: 'bound' };
      if (next.state === 'bound') {
        damaged = false;
        running = true;
      }
      return next;
    });

    mountDevices('personal');
    const signInBtn = await screen.findByRole('button', { name: '重新登录' });
    const sessionCallsBefore = apiCtx.getAuthSession.mock.calls.length;

    vi.useFakeTimers({ shouldAdvanceTime: true });
    fireEvent.click(signInBtn);

    await waitFor(() => expect(startSpy).toHaveBeenCalledWith('zh'));
    expect(pwaNav.openLinkInNewContext).toHaveBeenCalledWith(USER_URL, 'noopener,noreferrer');
    expect(await screen.findByText(zh.devices.reach.waiting)).toBeTruthy();

    // Clicking "Open sign-in page again" opens the same URL again.
    fireEvent.click(screen.getByRole('button', { name: '重新打开登录页' }));
    expect(pwaNav.openLinkInNewContext).toHaveBeenLastCalledWith(USER_URL, 'noopener,noreferrer');

    // Poll 1: waiting (retrying)
    await act(async () => { await vi.advanceTimersByTimeAsync(1600); });
    expect(await screen.findByText(zh.devices.reach.retrying)).toBeTruthy();

    // Poll 2: pairing (finishing, no cancel/reopen)
    await act(async () => { await vi.advanceTimersByTimeAsync(1600); });
    expect(await screen.findByText('正在完成重新登录…')).toBeTruthy();
    expect(screen.queryByRole('button', { name: '取消' })).toBeNull();
    expect(screen.queryByRole('button', { name: '重新打开登录页' })).toBeNull();

    // Poll 3: bound -> session & devices re-read, ordinary page back
    await act(async () => { await vi.advanceTimersByTimeAsync(1600); });
    await waitFor(() => expect(pollSpy).toHaveBeenCalledTimes(3));
    await waitFor(() => expect(screen.queryByText('需要重新登录一次')).toBeNull());
    await waitFor(() => expect(apiCtx.getAuthSession.mock.calls.length).toBeGreaterThan(sessionCallsBefore));
    expect(screen.getByText(HOST)).toBeTruthy();

    if (healthReconnect) {
      expect(screen.getByText(said('在 iPhone 上重新连接一次健康，之前的数据都在。'))).toBeTruthy();
      fireEvent.click(screen.getByRole('button', { name: zh.devices.notice.dismiss }));
      expect(screen.queryByText(said('在 iPhone 上重新连接一次健康，之前的数据都在。'))).toBeNull();
    } else {
      expect(screen.queryByText(said('在 iPhone 上重新连接一次健康，之前的数据都在。'))).toBeNull();
    }
  });

  it('rediscovers a running attempt when returning to the page and supports cancel', async () => {
    vi.spyOn(devicesApi, 'status').mockResolvedValue({
      ok: true, enabled: true, paired: true, running: false, pid_state: 'none', public_url: `https://${HOST}`,
    } as never);
    vi.spyOn(devicesApi, 'remoteCredentialsDamaged').mockResolvedValue(true);
    vi.spyOn(devicesApi, 'rebind').mockResolvedValue({
      state: 'damaged',
      canSignIn: true,
      attempt: { claimId: 'claim_resumed', state: 'pending', userUrl: USER_URL },
    });
    const cancelSpy = vi.spyOn(devicesApi, 'cancelDamagedSignIn').mockResolvedValue(undefined);
    let cancelled = false;
    vi.spyOn(devicesApi, 'damagedSignInState').mockImplementation(async () => (
      cancelled
        ? { claimId: 'claim_resumed', state: 'declined', code: 'declined' }
        : { claimId: 'claim_resumed', state: 'pending', userUrl: USER_URL }
    ));

    vi.useFakeTimers({ shouldAdvanceTime: true });
    mountDevices('personal');
    expect(await screen.findByText(zh.devices.reach.waiting)).toBeTruthy();
    expect(screen.getByRole('button', { name: '重新打开登录页' })).toBeTruthy();

    cancelled = true;
    fireEvent.click(screen.getByRole('button', { name: '取消' }));
    await waitFor(() => expect(cancelSpy).toHaveBeenCalledWith('claim_resumed'));

    await act(async () => { await vi.advanceTimersByTimeAsync(1600); });
    expect(await screen.findByText(said(zh.devices.claim.problem.declined))).toBeTruthy();
    expect(screen.getByRole('button', { name: '重新登录' })).toBeTruthy();
  });

  it('attaches to existing claim_id on 409 claim_in_progress and reads its user_url', async () => {
    vi.spyOn(devicesApi, 'status').mockResolvedValue({
      ok: true, enabled: true, paired: true, running: false, pid_state: 'none', public_url: `https://${HOST}`,
    } as never);
    vi.spyOn(devicesApi, 'remoteCredentialsDamaged').mockResolvedValue(true);
    vi.spyOn(devicesApi, 'rebind').mockResolvedValue({ state: 'damaged', canSignIn: true });
    vi.spyOn(devicesApi, 'startDamagedSignIn').mockRejectedValue(
      new DevicesApiError(409, 'claim_in_progress', { code: 'claim_in_progress', claim_id: 'claim_existing' }),
    );
    const readSpy = vi.spyOn(devicesApi, 'damagedSignInState').mockResolvedValue({
      claimId: 'claim_existing',
      state: 'pending',
      userUrl: USER_URL,
    });

    mountDevices('personal');
    fireEvent.click(await screen.findByRole('button', { name: '重新登录' }));

    await waitFor(() => expect(readSpy).toHaveBeenCalledWith('claim_existing'));
    expect(pwaNav.openLinkInNewContext).toHaveBeenCalledWith(USER_URL, 'noopener,noreferrer');
    expect(await screen.findByText(zh.devices.reach.waiting)).toBeTruthy();
    expect(screen.getByRole('button', { name: '重新打开登录页' })).toBeTruthy();
  });

  it.each([
    ['expired', zh.devices.claim.problem.expired],
    ['declined', zh.devices.claim.problem.declined],
    ['other_avibe', zh.devices.rebind.signInOtherAvibe],
    ['control_plane_unreachable', zh.devices.reach.unreachable],
    ['rate_limited', zh.devices.claim.problem.rateLimitedSoon],
    ['local_binding_changed', zh.devices.claim.problem.bindingChanged],
  ] as const)('shows the right refusal sentence for %s and leaves both sign-in and clearing open', async (code, expectedText) => {
    vi.spyOn(devicesApi, 'status').mockResolvedValue({
      ok: true, enabled: true, paired: true, running: false, pid_state: 'none', public_url: `https://${HOST}`,
    } as never);
    vi.spyOn(devicesApi, 'remoteCredentialsDamaged').mockResolvedValue(true);
    vi.spyOn(devicesApi, 'rebind').mockResolvedValue({ state: 'damaged', canSignIn: true });
    vi.spyOn(devicesApi, 'startDamagedSignIn').mockResolvedValue({ claimId: `c_${code}`, userUrl: USER_URL });
    vi.spyOn(devicesApi, 'damagedSignInState').mockResolvedValue({
      claimId: `c_${code}`,
      state: code === 'declined' || code === 'other_avibe' ? 'declined' : 'error',
      code,
    });

    mountDevices('personal');
    const signInBtn = await screen.findByRole('button', { name: '重新登录' });
    vi.useFakeTimers({ shouldAdvanceTime: true });
    fireEvent.click(signInBtn);
    expect(await screen.findByText(zh.devices.reach.waiting)).toBeTruthy();
    await act(async () => { await vi.advanceTimersByTimeAsync(1600); });

    expect(await screen.findByText(said(expectedText))).toBeTruthy();
    expect(screen.getByRole('button', { name: '重新登录' })).toBeTruthy();
    expect(screen.getByRole('button', { name: '登不上原来的账号？清除绑定，当作一台新电脑' })).toBeTruthy();
  });

  it('opens clearing confirmation directly from the small link on an organization computer and refreshes /api/session after clearing', async () => {
    let instanceKind: 'organization' | null = 'organization';
    let paired = true;
    let damaged = true;
    apiCtx.getConfig.mockResolvedValue({ mode: 'self_host', setup_state: { needs_setup: false } });
    apiCtx.getAuthSession.mockImplementation(async () => ({
      remote: false as const,
      instance_kind: instanceKind,
      instance_role: 'owner' as const,
      capabilities: OWNER_INSTANCE_CAPABILITIES,
      author_id: 'local',
    }));
    vi.spyOn(devicesApi, 'status').mockImplementation(async () => ({
      ok: true, enabled: paired, paired, running: false, pid_state: 'none', public_url: paired ? `https://${HOST}` : '',
    }) as never);
    vi.spyOn(devicesApi, 'remoteCredentialsDamaged').mockImplementation(async () => damaged);
    vi.spyOn(devicesApi, 'rebind').mockImplementation(async (): Promise<RebindState> => (
      damaged ? { state: 'damaged', canSignIn: true } : { state: 'unpaired' }
    ));
    vi.spyOn(devicesApi, 'previewDamagedReset').mockResolvedValue({
      confirmationId: 'conf_from_devices',
      hasSyncedHealthData: false,
    });
    vi.spyOn(devicesApi, 'damagedReset').mockImplementation(async () => {
      instanceKind = null;
      paired = false;
      damaged = false;
      return 'unpaired';
    });

    render(
      <MemoryRouter initialEntries={['/settings/remote-access']}>
        <AuthGuard>
          <Routes>
            <Route path="/settings/remote-access" element={<DevicesPage />} />
          </Routes>
        </AuthGuard>
      </MemoryRouter>,
    );

    const clearLink = await screen.findByRole('button', { name: '登不上原来的账号？清除绑定，当作一台新电脑' });
    fireEvent.click(clearLink);

    const confirmDialog = await screen.findByRole('dialog');
    // When sign-in is offered, clearing dialog uses Product's new sentence (never "lost for good").
    expect(within(confirmDialog).getByText(said(zh.devices.rebind.asNew.damagedSignInLead))).toBeTruthy();
    expect(within(confirmDialog).queryByText(said(zh.devices.rebind.asNew.damagedLead))).toBeNull();
    // Organization clearing confirmation uses the personal sentences, grey box included, no administrator text.
    expect(within(confirmDialog).getByText(said(zh.devices.rebind.asNewLocal.next))).toBeTruthy();
    expect(within(confirmDialog).queryByText(/管理员|administrator/i)).toBeNull();

    fireEvent.click(within(confirmDialog).getByRole('button', { name: zh.devices.rebind.asNew.localAction }));

    // Organization cleared dialog has ONLY title, first sentence, and Close.
    const doneDialog = await screen.findByRole('dialog');
    expect(await within(doneDialog).findByText(zh.devices.rebind.resetDoneTitle)).toBeTruthy();
    expect(within(doneDialog).getByText(said(zh.devices.rebind.resetDone))).toBeTruthy();
    expect(within(doneDialog).queryByText(/管理员|administrator/i)).toBeNull();
    expect(within(doneDialog).queryByText(zh.devices.rebind.nameBack.title)).toBeNull();
    expect(within(doneDialog).queryByRole('button', { name: zh.devices.rebind.toDevices })).toBeNull();

    fireEvent.click(within(doneDialog).getAllByRole('button', { name: zh.common.close })[0]);
    expect(await screen.findByRole('button', { name: zh.devices.reach.turnOn })).toBeTruthy();
  });

  it('says 重新登录 / sign in again on AccessBlocked for remote_access_credentials_corrupt', async () => {
    const { rerender } = render(<AccessBlocked code="remote_access_credentials_corrupt" />);
    expect(screen.getByText(zh.accessBlocked.remoteCredentialsCorrupt.hint)).toBeTruthy();
    expect(zh.accessBlocked.remoteCredentialsCorrupt.hint).toContain('重新登录');
    expect(zh.accessBlocked.remoteCredentialsCorrupt.hint).not.toContain('重新绑定');

    await i18n.changeLanguage('en');
    rerender(<AccessBlocked code="remote_access_credentials_corrupt" />);
    expect(screen.getByText(en.accessBlocked.remoteCredentialsCorrupt.hint)).toBeTruthy();
    expect(en.accessBlocked.remoteCredentialsCorrupt.hint).toContain('sign in again');
  });

  it('holds the damaged row body while GET /api/remote-access/rebind is pending so the old fallback never flashes', async () => {
    let resolveRebind!: (state: RebindState) => void;
    vi.spyOn(devicesApi, 'status').mockResolvedValue({
      ok: true, enabled: true, paired: true, running: false, pid_state: 'none', public_url: `https://${HOST}`,
    } as never);
    vi.spyOn(devicesApi, 'remoteCredentialsDamaged').mockResolvedValue(true);
    vi.spyOn(devicesApi, 'rebind').mockImplementation(
      () => new Promise<RebindState>((resolve) => { resolveRebind = resolve; }),
    );

    mountDevices('personal');
    expect(await screen.findByText(zh.devices.reach.held.statusDamaged)).toBeTruthy();
    // Neither the old clearing fallback nor the sign-in row flashes before overview answers.
    expect(screen.queryByText(zh.devices.reach.held.damagedLead)).toBeNull();
    expect(screen.queryByText(zh.devices.reach.held.damagedBody)).toBeNull();
    expect(screen.queryByRole('button', { name: zh.devices.reach.held.damagedAction })).toBeNull();

    await act(async () => {
      resolveRebind({ state: 'damaged', canSignIn: true });
    });
    expect(await screen.findByText('需要重新登录一次')).toBeTruthy();
    expect(screen.getByRole('button', { name: '重新登录' })).toBeTruthy();
  });

  it('keeps polling an active sign-in claim to bound even when a concurrent page refresh sees healthy credentials first', async () => {
    vi.spyOn(document, 'hasFocus').mockReturnValue(true); // Only a page that has it can come back.
    let damaged = true;
    let running = false;
    vi.spyOn(devicesApi, 'status').mockImplementation(async () => ({
      ok: true, enabled: true, paired: true, running, pid_state: running ? 'cloudflared' : 'none', public_url: `https://${HOST}`,
    }) as never);
    vi.spyOn(devicesApi, 'remoteCredentialsDamaged').mockImplementation(async () => damaged);
    vi.spyOn(devicesApi, 'rebind').mockImplementation(async (): Promise<RebindState> => (
      damaged ? { state: 'damaged', canSignIn: true } : { state: 'ready' }
    ));
    vi.spyOn(devicesApi, 'startDamagedSignIn').mockResolvedValue({ claimId: 'claim_race', userUrl: USER_URL });

    let resolvePoll!: (attempt: SignInAttempt) => void;
    vi.spyOn(devicesApi, 'damagedSignInState').mockImplementation(
      () => new Promise<SignInAttempt>((resolve) => { resolvePoll = resolve; }),
    );

    mountDevices('personal');
    const signInBtn = await screen.findByRole('button', { name: '重新登录' });
    const sessionCallsBefore = apiCtx.getAuthSession.mock.calls.length;

    vi.useFakeTimers({ shouldAdvanceTime: true });
    fireEvent.click(signInBtn);
    expect(await screen.findByText(zh.devices.reach.waiting)).toBeTruthy();

    // Returning from avibe.bot: tab goes hidden then visible, firing both page refresh and poll.
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'hidden' });
    document.dispatchEvent(new Event('visibilitychange'));
    damaged = false;
    running = true;
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
    document.dispatchEvent(new Event('visibilitychange'));
    await waitFor(() => expect(screen.queryByText('需要重新登录一次')).toBeNull());

    // Now the in-flight claim poll resolves with bound + health_reconnect: true -> must NOT be dropped.
    // On a slow computer the page may be shown again before it listens; then it asks at its next poll.
    await act(async () => { await vi.advanceTimersByTimeAsync(1500); });
    expect(devicesApi.damagedSignInState).toHaveBeenCalled();
    await act(async () => {
      resolvePoll({ claimId: 'claim_race', state: 'bound', healthReconnect: true });
    });

    expect(await screen.findByText(said('在 iPhone 上重新连接一次健康，之前的数据都在。'))).toBeTruthy();
    await waitFor(() => expect(apiCtx.getAuthSession.mock.calls.length).toBeGreaterThan(sessionCallsBefore));
  });

  it('clears an older sign-in refusal on Connection when a subsequent clearing preview fails, and consumes health_reconnect once across navigation', async () => {
    let damaged = true;
    let running = false;
    apiCtx.getConfig.mockResolvedValue({ mode: 'self_host', setup_state: { needs_setup: false } });
    apiCtx.getAuthSession.mockResolvedValue({
      remote: false as const,
      instance_kind: 'personal' as const,
      instance_role: 'owner' as const,
      capabilities: OWNER_INSTANCE_CAPABILITIES,
      author_id: 'local',
    });
    vi.spyOn(devicesApi, 'interfaces').mockResolvedValue([]);
    vi.spyOn(devicesApi, 'connection').mockResolvedValue({
      settings: {
        transport_protocol: 'auto',
        auto_recovery: true,
        optimization_profile: 'balanced',
        edge_ip_version: 'auto',
        edge_bind_address: '',
      },
      interfaces: [],
      direct: 'off',
    });
    vi.spyOn(devicesApi, 'status').mockImplementation(async () => ({
      ok: true, enabled: true, paired: true, running, pid_state: running ? 'cloudflared' : 'none', public_url: `https://${HOST}`,
    }) as never);
    vi.spyOn(devicesApi, 'remoteCredentialsDamaged').mockImplementation(async () => damaged);
    vi.spyOn(devicesApi, 'rebind').mockImplementation(async (): Promise<RebindState> => (
      damaged ? { state: 'damaged', canSignIn: true } : { state: 'ready' }
    ));

    const startSpy = vi.spyOn(devicesApi, 'startDamagedSignIn')
      .mockRejectedValueOnce(new DevicesApiError(503, 'control_plane_unreachable', {}))
      .mockResolvedValueOnce({ claimId: 'claim_conn_ok', userUrl: USER_URL });
    vi.spyOn(devicesApi, 'previewDamagedReset').mockRejectedValue(
      new DevicesApiError(409, 'operation_in_progress', {}),
    );
    vi.spyOn(devicesApi, 'damagedSignInState').mockImplementation(async () => {
      damaged = false;
      running = true;
      return { claimId: 'claim_conn_ok', state: 'bound', healthReconnect: true };
    });

    render(
      <MemoryRouter initialEntries={['/settings/remote-access/connection']}>
        <AuthGuard>
          <Routes>
            <Route path="/settings/remote-access/connection" element={<ConnectionPage />} />
            <Route path="/settings/remote-access" element={<DevicesPage />} />
          </Routes>
        </AuthGuard>
      </MemoryRouter>,
    );

    // 1. Sign-in fails with unreachable.
    fireEvent.click(await screen.findByRole('button', { name: '重新登录' }));
    expect(await screen.findByText(said(zh.devices.reach.unreachable))).toBeTruthy();

    // 2. Clearing preview fails with operation_in_progress: MUST replace the older sign-in refusal.
    fireEvent.click(screen.getByRole('button', { name: '登不上原来的账号？清除绑定，当作一台新电脑' }));
    expect(await screen.findByText(said(zh.devices.rebind.busy))).toBeTruthy();
    expect(screen.queryByText(said(zh.devices.reach.unreachable))).toBeNull();

    // 3. Sign-in succeeds from Connection with health_reconnect: true -> lands on Devices with notice.
    vi.useFakeTimers({ shouldAdvanceTime: true });
    fireEvent.click(screen.getByRole('button', { name: '重新登录' }));
    await waitFor(() => expect(startSpy).toHaveBeenCalledTimes(2));
    await act(async () => { await vi.advanceTimersByTimeAsync(1600); });
    expect(await screen.findByText(said('在 iPhone 上重新连接一次健康，之前的数据都在。'))).toBeTruthy();

    // 4. Dismiss notice, go to Connection, come back to Devices -> notice MUST NOT reappear.
    vi.useRealTimers();
    fireEvent.click(screen.getByRole('button', { name: zh.devices.notice.dismiss }));
    expect(screen.queryByText(said('在 iPhone 上重新连接一次健康，之前的数据都在。'))).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: zh.devices.reach.connection }));
    await screen.findByRole('button', { name: zh.devices.backToDevices });
    fireEvent.click(screen.getByRole('button', { name: zh.devices.backToDevices }));

    await screen.findByText(HOST);
    expect(screen.queryByText(said('在 iPhone 上重新连接一次健康，之前的数据都在。'))).toBeNull();
  });

  it.each([
    ['403 direct_loopback_required', () => vi.spyOn(devicesApi, 'rebind').mockRejectedValue(new DevicesApiError(403, 'direct_loopback_required', {}))],
    ['needs_reentry with next_action: null (unknown)', () => vi.spyOn(devicesApi, 'rebind').mockResolvedValue({ state: 'unknown' })],
  ] as const)('falls back to the Connection recovery row instead of staying empty on %s', async (_label, mockRebind) => {
    vi.spyOn(devicesApi, 'status').mockResolvedValue({
      ok: true, enabled: true, paired: true, running: false, pid_state: 'none', public_url: `https://${HOST}`,
    } as never);
    vi.spyOn(devicesApi, 'remoteCredentialsDamaged').mockResolvedValue(true);
    mockRebind();

    mountDevices('personal');
    expect(await screen.findByText(zh.devices.reach.held.statusDamaged)).toBeTruthy();
    expect(await screen.findByRole('button', { name: zh.devices.reach.held.damagedAction })).toBeTruthy();
  });

  it('keeps the sign-in finishing row and surfaces its refusal if overview returns next_action: null mid-pairing', async () => {
    let overview: RebindState = { state: 'damaged', canSignIn: true };
    vi.spyOn(devicesApi, 'status').mockResolvedValue({
      ok: true, enabled: true, paired: true, running: false, pid_state: 'none', public_url: `https://${HOST}`,
    } as never);
    vi.spyOn(devicesApi, 'remoteCredentialsDamaged').mockResolvedValue(true);
    vi.spyOn(devicesApi, 'rebind').mockImplementation(async () => overview);
    vi.spyOn(devicesApi, 'startDamagedSignIn').mockResolvedValue({ claimId: 'claim_pair_null', userUrl: USER_URL });

    let pollCount = 0;
    let resolveRefusal!: (attempt: SignInAttempt) => void;
    vi.spyOn(devicesApi, 'damagedSignInState').mockImplementation(() => {
      pollCount += 1;
      if (pollCount === 1) return Promise.resolve({ claimId: 'claim_pair_null', state: 'pairing' });
      return new Promise<SignInAttempt>((resolve) => { resolveRefusal = resolve; });
    });

    mountDevices('personal');
    const signInBtn = await screen.findByRole('button', { name: '重新登录' });
    vi.useFakeTimers({ shouldAdvanceTime: true });
    fireEvent.click(signInBtn);
    expect(await screen.findByText(zh.devices.reach.waiting)).toBeTruthy();

    // Poll 1 -> pairing ("正在完成重新登录…")
    await act(async () => { await vi.advanceTimersByTimeAsync(1600); });
    expect(await screen.findByText('正在完成重新登录…')).toBeTruthy();

    // Concurrent refresh during pairing gets next_action: null -> wire state 'unknown'.
    overview = { state: 'unknown' };
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'hidden' });
    document.dispatchEvent(new Event('visibilitychange'));
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
    document.dispatchEvent(new Event('visibilitychange'));

    // Row stays visible in finishing state instead of vanishing.
    expect(screen.getByText('正在完成重新登录…')).toBeTruthy();

    // Refusal arriving on the in-flight poll falls back to the Connection row (no dead 重新登录 button)
    // while keeping the refusal sentence visible.
    await act(async () => {
      resolveRefusal({ claimId: 'claim_pair_null', state: 'error', code: 'local_binding_changed' });
    });
    expect(await screen.findByText(said(zh.devices.claim.problem.bindingChanged))).toBeTruthy();
    expect(screen.queryByRole('button', { name: '重新登录' })).toBeNull();
    expect(screen.getByRole('button', { name: zh.devices.reach.held.damagedAction })).toBeTruthy();
  });

  it('reserves a browser tab synchronously on click before claim creation, navigates it on success, and closes it on error', async () => {
    vi.spyOn(devicesApi, 'status').mockResolvedValue({
      ok: true, enabled: true, paired: true, running: false, pid_state: 'none', public_url: `https://${HOST}`,
    } as never);
    vi.spyOn(devicesApi, 'remoteCredentialsDamaged').mockResolvedValue(true);
    vi.spyOn(devicesApi, 'rebind').mockResolvedValue({ state: 'damaged', canSignIn: true });

    const fakeTab1 = { closed: false, opener: window as unknown, location: { replace: vi.fn() }, close: vi.fn() };
    const fakeTab2 = { closed: false, opener: window as unknown, location: { replace: vi.fn() }, close: vi.fn() };
    pwaNav.openLinkInNewContext
      .mockReturnValueOnce(fakeTab1 as unknown as Window)
      .mockReturnValueOnce(fakeTab2 as unknown as Window);

    let resolveStart!: (val: { claimId: string; userUrl: string }) => void;
    let rejectStart!: (err: Error) => void;
    vi.spyOn(devicesApi, 'startDamagedSignIn')
      .mockImplementationOnce(() => new Promise((_res, rej) => { rejectStart = rej; }))
      .mockImplementationOnce(() => new Promise((res) => { resolveStart = res; }));

    mountDevices('personal');
    const btn = await screen.findByRole('button', { name: '重新登录' });

    // Click 1: reserves tab synchronously BEFORE startDamagedSignIn settles; closes it on failure.
    fireEvent.click(btn);
    expect(pwaNav.openLinkInNewContext).toHaveBeenCalledWith('about:blank');
    expect(fakeTab1.opener).toBeNull();
    await act(async () => {
      rejectStart(new DevicesApiError(503, 'control_plane_unreachable', {}));
    });
    expect(fakeTab1.close).toHaveBeenCalledTimes(1);

    // Click 2: reserves tab synchronously, then navigates it via location.replace once user_url arrives.
    fireEvent.click(await screen.findByRole('button', { name: '重新登录' }));
    expect(fakeTab2.opener).toBeNull();
    await act(async () => {
      resolveStart({ claimId: 'claim_tab', userUrl: USER_URL });
    });
    expect(fakeTab2.location.replace).toHaveBeenCalledWith(USER_URL);
    expect(fakeTab2.close).not.toHaveBeenCalled();
  });

  it('opens user_url directly without reserving about:blank inside Avibe Desktop', async () => {
    desktopBridge.hasDesktopClient.mockReturnValue(true);
    vi.spyOn(devicesApi, 'status').mockResolvedValue({
      ok: true, enabled: true, paired: true, running: false, pid_state: 'none', public_url: `https://${HOST}`,
    } as never);
    vi.spyOn(devicesApi, 'remoteCredentialsDamaged').mockResolvedValue(true);
    vi.spyOn(devicesApi, 'rebind').mockResolvedValue({ state: 'damaged', canSignIn: true });
    vi.spyOn(devicesApi, 'startDamagedSignIn').mockResolvedValue({ claimId: 'claim_desk', userUrl: USER_URL });

    mountDevices('personal');
    fireEvent.click(await screen.findByRole('button', { name: '重新登录' }));

    await waitFor(() => expect(pwaNav.openLinkInNewContext).toHaveBeenCalledWith(USER_URL, 'noopener,noreferrer'));
    expect(pwaNav.openLinkInNewContext).not.toHaveBeenCalledWith('about:blank');
  });

  it('shows devices.claim.problem.otherAccount with the confirming email when sign-in ends with other_account, keeping 重新登录 offered', async () => {
    vi.spyOn(devicesApi, 'status').mockResolvedValue({
      ok: true, enabled: true, paired: true, running: false, pid_state: 'none', public_url: `https://${HOST}`,
    } as never);
    vi.spyOn(devicesApi, 'remoteCredentialsDamaged').mockResolvedValue(true);
    vi.spyOn(devicesApi, 'rebind').mockResolvedValue({ state: 'damaged', canSignIn: true });
    vi.spyOn(devicesApi, 'startDamagedSignIn').mockResolvedValue({ claimId: 'c_other_email', userUrl: USER_URL });
    vi.spyOn(devicesApi, 'damagedSignInState').mockResolvedValue({
      claimId: 'c_other_email',
      state: 'error',
      code: 'other_account',
      confirmingEmail: 'wrong@example.test',
    } as SignInAttempt);

    mountDevices('personal');
    const signInBtn = await screen.findByRole('button', { name: '重新登录' });
    vi.useFakeTimers({ shouldAdvanceTime: true });
    fireEvent.click(signInBtn);
    expect(await screen.findByText(zh.devices.reach.waiting)).toBeTruthy();
    await act(async () => { await vi.advanceTimersByTimeAsync(1600); });

    expect(await screen.findByText(said('这台电脑原来的 Avibe 不在 wrong@example.test 这个账号下。请用拥有它的账号登录 avibe.bot，再试一次。'))).toBeTruthy();
    expect(screen.queryByText(/代码：other_account/)).toBeNull();
    expect(screen.getByRole('button', { name: '重新登录' })).toBeTruthy();
    expect(screen.getByRole('button', { name: '登不上原来的账号？清除绑定，当作一台新电脑' })).toBeTruthy();
  });

  it('shows the plain wrong-account sentence when sign-in ends with other_account without an email, keeping 重新登录 offered', async () => {
    vi.spyOn(devicesApi, 'status').mockResolvedValue({
      ok: true, enabled: true, paired: true, running: false, pid_state: 'none', public_url: `https://${HOST}`,
    } as never);
    vi.spyOn(devicesApi, 'remoteCredentialsDamaged').mockResolvedValue(true);
    vi.spyOn(devicesApi, 'rebind').mockResolvedValue({ state: 'damaged', canSignIn: true });
    vi.spyOn(devicesApi, 'startDamagedSignIn').mockResolvedValue({ claimId: 'c_other_plain', userUrl: USER_URL });
    vi.spyOn(devicesApi, 'damagedSignInState').mockResolvedValue({
      claimId: 'c_other_plain',
      state: 'error',
      code: 'other_account',
    });

    mountDevices('personal');
    const signInBtn = await screen.findByRole('button', { name: '重新登录' });
    vi.useFakeTimers({ shouldAdvanceTime: true });
    fireEvent.click(signInBtn);
    expect(await screen.findByText(zh.devices.reach.waiting)).toBeTruthy();
    await act(async () => { await vi.advanceTimersByTimeAsync(1600); });

    expect(await screen.findByText(said('这台电脑原来的 Avibe 不在你登录的这个账号下。请用拥有它的账号登录 avibe.bot，再试一次。'))).toBeTruthy();
    expect(screen.queryByText(/代码：other_account/)).toBeNull();
    expect(screen.getByRole('button', { name: '重新登录' })).toBeTruthy();
    expect(screen.getByRole('button', { name: '登不上原来的账号？清除绑定，当作一台新电脑' })).toBeTruthy();
  });

  it('hides the My devices card and its Retry error while the binding is damaged, then restores it after sign-in', async () => {
    let damaged = true;
    let running = false;
    vi.spyOn(devicesApi, 'devices').mockImplementation(async () => {
      if (damaged) throw new DevicesApiError(500, 'remote_access_credentials_corrupt', {});
      return {
        devices: [macbook],
        signedOut: [],
        bulk: 'none',
        unlinkedHealth: [],
      } as never;
    });
    vi.spyOn(devicesApi, 'status').mockImplementation(async () => ({
      ok: true,
      enabled: true,
      paired: true,
      running,
      pid_state: running ? 'cloudflared' : 'none',
      public_url: `https://${HOST}`,
    }) as never);
    vi.spyOn(devicesApi, 'remoteCredentialsDamaged').mockImplementation(async () => damaged);
    vi.spyOn(devicesApi, 'rebind').mockImplementation(async (): Promise<RebindState> => (
      damaged ? { state: 'damaged', canSignIn: true } : { state: 'ready' }
    ));
    vi.spyOn(devicesApi, 'startDamagedSignIn').mockResolvedValue({ claimId: 'c_hide_mine', userUrl: USER_URL });
    vi.spyOn(devicesApi, 'damagedSignInState').mockImplementation(async () => {
      damaged = false;
      running = true;
      return { claimId: 'c_hide_mine', state: 'bound' };
    });

    mountDevices('personal');
    const signInBtn = await screen.findByRole('button', { name: '重新登录' });
    // While damaged, the My devices card and its unusable Retry alert are not shown.
    expect(screen.queryByText(zh.devices.list.mine)).toBeNull();
    expect(screen.queryByText(zh.devices.list.unknown)).toBeNull();
    expect(screen.queryByRole('button', { name: zh.common.retry })).toBeNull();

    vi.useFakeTimers({ shouldAdvanceTime: true });
    fireEvent.click(signInBtn);
    expect(await screen.findByText(zh.devices.reach.waiting)).toBeTruthy();
    await act(async () => { await vi.advanceTimersByTimeAsync(1600); });

    // After recovery, My devices returns with the computer listed.
    await waitFor(() => expect(screen.queryByText('需要重新登录一次')).toBeNull());
    expect(await screen.findByText(zh.devices.list.mine)).toBeTruthy();
    expect(screen.getByText('MacBook Pro')).toBeTruthy();
    expect(screen.queryByText(zh.devices.list.unknown)).toBeNull();
  });

  it('keeps the My devices card and its Retry button when the list fails for any non-damaged reason', async () => {
    vi.spyOn(devicesApi, 'devices').mockRejectedValue(new DevicesApiError(500, 'internal_error', {}));
    vi.spyOn(devicesApi, 'status').mockResolvedValue({
      ok: true, enabled: true, paired: true, running: true, pid_state: 'cloudflared', public_url: `https://${HOST}`,
    } as never);
    vi.spyOn(devicesApi, 'remoteCredentialsDamaged').mockResolvedValue(false);
    vi.spyOn(devicesApi, 'rebind').mockResolvedValue({ state: 'ready' });

    mountDevices('personal');
    expect(await screen.findByText(zh.devices.list.mine)).toBeTruthy();
    expect(await screen.findByText(zh.devices.list.unknown)).toBeTruthy();
    expect(screen.getByRole('button', { name: zh.common.retry })).toBeTruthy();
  });

  it('keeps the finishing spinner after bound until the post-bound status read completes, never flashing paused/off', async () => {
    let damaged = true;
    let holdStatus = false;
    let resolvePostBoundStatus!: (value: unknown) => void;
    vi.spyOn(devicesApi, 'devices').mockImplementation(async () => {
      if (damaged) throw new DevicesApiError(500, 'remote_access_credentials_corrupt', {});
      return {
        devices: [macbook],
        signedOut: [],
        bulk: 'none',
        unlinkedHealth: [],
      } as never;
    });
    vi.spyOn(devicesApi, 'status').mockImplementation(() => {
      if (holdStatus) {
        return new Promise((resolve) => { resolvePostBoundStatus = resolve; }) as never;
      }
      return Promise.resolve({
        ok: true, enabled: true, paired: true, running: false, pid_state: 'none', public_url: `https://${HOST}`,
      }) as never;
    });
    vi.spyOn(devicesApi, 'remoteCredentialsDamaged').mockImplementation(async () => damaged);
    vi.spyOn(devicesApi, 'rebind').mockImplementation(async (): Promise<RebindState> => (
      damaged ? { state: 'damaged', canSignIn: true } : { state: 'ready' }
    ));
    vi.spyOn(devicesApi, 'startDamagedSignIn').mockResolvedValue({ claimId: 'c_settle_ok', userUrl: USER_URL });
    vi.spyOn(devicesApi, 'damagedSignInState').mockImplementation(async () => {
      damaged = false;
      holdStatus = true;
      return { claimId: 'c_settle_ok', state: 'bound' };
    });

    mountDevices('personal');
    const signInBtn = await screen.findByRole('button', { name: '重新登录' });

    vi.useFakeTimers({ shouldAdvanceTime: true });
    fireEvent.click(signInBtn);
    expect(await screen.findByText(zh.devices.reach.waiting)).toBeTruthy();

    // Claim poll resolves with bound; /api/health already says not damaged, while post-bound /status is still in flight.
    await act(async () => { await vi.advanceTimersByTimeAsync(1600); });
    await waitFor(() => expect(resolvePostBoundStatus).toBeTypeOf('function'));

    // Must keep the finishing spinner and never flash the false "Off" copy or the My devices error.
    expect(screen.getByText(zh.devices.reach.held.signInFinishing)).toBeTruthy();
    expect(screen.queryByText(zh.devices.reach.paused)).toBeNull();
    expect(screen.queryByText(zh.devices.list.unknown)).toBeNull();

    // Once the post-bound status read returns running: true, transition cleanly to ON and My devices.
    await act(async () => {
      resolvePostBoundStatus({
        ok: true,
        enabled: true,
        paired: true,
        running: true,
        pid_state: 'cloudflared',
        public_url: `https://${HOST}`,
        tunnel_quality: {
          state: 'good',
          sampled_at: new Date().toISOString(),
          ha_connections: 4,
          rtt_ms: { median: 40 },
          recovery: { state: 'idle' },
        },
      });
    });

    await waitFor(() => expect(screen.queryByText(zh.devices.reach.held.signInFinishing)).toBeNull());
    expect(screen.queryByText(zh.devices.reach.paused)).toBeNull();
    const toggle = screen.getByRole('switch') as HTMLButtonElement;
    expect(toggle.getAttribute('aria-checked')).toBe('true');
    expect(screen.getByText(zh.devices.list.mine)).toBeTruthy();
    expect(screen.getByText('MacBook Pro')).toBeTruthy();
  });

  it('shows the unreadable status state (never false off) when the first post-bound status read fails', async () => {
    let damaged = true;
    let failStatus = false;
    vi.spyOn(devicesApi, 'status').mockImplementation(async () => {
      if (failStatus) throw new DevicesApiError(500, 'status_failed', {});
      return {
        ok: true, enabled: true, paired: true, running: false, pid_state: 'none', public_url: `https://${HOST}`,
      } as never;
    });
    vi.spyOn(devicesApi, 'remoteCredentialsDamaged').mockImplementation(async () => damaged);
    vi.spyOn(devicesApi, 'rebind').mockImplementation(async (): Promise<RebindState> => (
      damaged ? { state: 'damaged', canSignIn: true } : { state: 'ready' }
    ));
    vi.spyOn(devicesApi, 'startDamagedSignIn').mockResolvedValue({ claimId: 'c_settle_fail', userUrl: USER_URL });
    vi.spyOn(devicesApi, 'damagedSignInState').mockImplementation(async () => {
      damaged = false;
      failStatus = true;
      return { claimId: 'c_settle_fail', state: 'bound' };
    });

    mountDevices('personal');
    const signInBtn = await screen.findByRole('button', { name: '重新登录' });

    vi.useFakeTimers({ shouldAdvanceTime: true });
    fireEvent.click(signInBtn);
    expect(await screen.findByText(zh.devices.reach.waiting)).toBeTruthy();
    await act(async () => { await vi.advanceTimersByTimeAsync(1600); });

    // Status read failed -> leaves the spinner and shows the existing "cannot be read" state, never "paused/off".
    expect(await screen.findByText(zh.devices.reach.unknown)).toBeTruthy();
    expect(screen.queryByText(zh.devices.reach.paused)).toBeNull();
    expect(screen.queryByText(zh.devices.reach.held.signInFinishing)).toBeNull();
  });

  it('bounds the post-bound finishing spinner so a hanging status read falls back to unreadable status rather than spinning forever', async () => {
    let damaged = true;
    let hangStatus = false;
    vi.spyOn(devicesApi, 'status').mockImplementation(() => {
      if (hangStatus) return new Promise(() => {}) as never;
      return Promise.resolve({
        ok: true, enabled: true, paired: true, running: false, pid_state: 'none', public_url: `https://${HOST}`,
      }) as never;
    });
    vi.spyOn(devicesApi, 'remoteCredentialsDamaged').mockImplementation(async () => damaged);
    vi.spyOn(devicesApi, 'rebind').mockImplementation(async (): Promise<RebindState> => (
      damaged ? { state: 'damaged', canSignIn: true } : { state: 'ready' }
    ));
    vi.spyOn(devicesApi, 'startDamagedSignIn').mockResolvedValue({ claimId: 'c_settle_hang', userUrl: USER_URL });
    vi.spyOn(devicesApi, 'damagedSignInState').mockImplementation(async () => {
      damaged = false;
      hangStatus = true;
      return { claimId: 'c_settle_hang', state: 'bound' };
    });

    mountDevices('personal');
    const signInBtn = await screen.findByRole('button', { name: '重新登录' });

    vi.useFakeTimers({ shouldAdvanceTime: true });
    fireEvent.click(signInBtn);
    expect(await screen.findByText(zh.devices.reach.waiting)).toBeTruthy();
    await act(async () => { await vi.advanceTimersByTimeAsync(1600); });

    // While hanging within the bound, spinner stays up and no false "off" appears.
    expect(screen.getByText(zh.devices.reach.held.signInFinishing)).toBeTruthy();
    expect(screen.queryByText(zh.devices.reach.paused)).toBeNull();

    // After the bound expires, exits the spinner to "cannot be read", never "paused/off".
    await act(async () => { await vi.advanceTimersByTimeAsync(10_500); });
    expect(await screen.findByText(zh.devices.reach.unknown)).toBeTruthy();
    expect(screen.queryByText(zh.devices.reach.paused)).toBeNull();
    expect(screen.queryByText(zh.devices.reach.held.signInFinishing)).toBeNull();
  });

  it('keeps the damaged sign-in card during a pre-bound tab refresh when health is ok but connector is not running yet', async () => {
    let damaged = true;
    let running = false;
    vi.spyOn(devicesApi, 'devices').mockImplementation(async () => {
      if (damaged) throw new DevicesApiError(500, 'remote_access_credentials_corrupt', {});
      return {
        devices: [macbook],
        signedOut: [],
        bulk: 'none',
        unlinkedHealth: [],
      } as never;
    });
    vi.spyOn(devicesApi, 'status').mockImplementation(async () => ({
      ok: true,
      enabled: true,
      paired: true,
      running,
      pid_state: running ? 'cloudflared' : 'none',
      public_url: `https://${HOST}`,
    }) as never);
    vi.spyOn(devicesApi, 'remoteCredentialsDamaged').mockImplementation(async () => damaged);
    vi.spyOn(devicesApi, 'rebind').mockImplementation(async (): Promise<RebindState> => (
      damaged ? { state: 'damaged', canSignIn: true } : { state: 'ready' }
    ));
    vi.spyOn(devicesApi, 'startDamagedSignIn').mockResolvedValue({ claimId: 'c_gap_before_bound', userUrl: USER_URL });

    let resolvePoll!: (attempt: SignInAttempt) => void;
    vi.spyOn(devicesApi, 'damagedSignInState').mockImplementation(
      () => new Promise<SignInAttempt>((resolve) => { resolvePoll = resolve; }),
    );

    mountDevices('personal');
    const signInBtn = await screen.findByRole('button', { name: '重新登录' });

    vi.useFakeTimers({ shouldAdvanceTime: true });
    fireEvent.click(signInBtn);
    expect(await screen.findByText(zh.devices.reach.waiting)).toBeTruthy();

    // User returns from avibe.bot after credentials were saved (health=ok) but before cloudflared started (running=false).
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'hidden' });
    document.dispatchEvent(new Event('visibilitychange'));
    damaged = false;
    running = false;
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
    document.dispatchEvent(new Event('visibilitychange'));
    await act(async () => { await vi.advanceTimersByTimeAsync(1600); });

    // Must keep the active sign-in card and never flash false "Off" before `bound`.
    expect(screen.getByText('需要重新登录一次')).toBeTruthy();
    expect(screen.queryByText(zh.devices.reach.paused)).toBeNull();
    expect(screen.queryByText(zh.devices.list.unknown)).toBeNull();

    // Now cloudflared starts and the claim poll resolves with `bound` -> transitions cleanly to ON + My devices.
    running = true;
    await act(async () => {
      resolvePoll({ claimId: 'c_gap_before_bound', state: 'bound' });
    });
    await waitFor(() => expect(screen.queryByText('需要重新登录一次')).toBeNull());
    expect(screen.queryByText(zh.devices.reach.paused)).toBeNull();
    expect((screen.getByRole('switch') as HTMLButtonElement).getAttribute('aria-checked')).toBe('true');
    expect(screen.getByText(zh.devices.list.mine)).toBeTruthy();
  });

  it('keeps the damaged card (never false off or My devices Retry) if the post-bound health read still reports damaged', async () => {
    vi.spyOn(devicesApi, 'devices').mockRejectedValue(new DevicesApiError(500, 'remote_access_credentials_corrupt', {}));
    vi.spyOn(devicesApi, 'status').mockResolvedValue({
      ok: true, enabled: true, paired: true, running: false, pid_state: 'none', public_url: `https://${HOST}`,
    } as never);
    // Health continues reporting damaged even after the claim resolves with `bound`.
    vi.spyOn(devicesApi, 'remoteCredentialsDamaged').mockResolvedValue(true);
    vi.spyOn(devicesApi, 'rebind').mockResolvedValue({ state: 'damaged', canSignIn: true });
    vi.spyOn(devicesApi, 'startDamagedSignIn').mockResolvedValue({ claimId: 'c_still_damaged', userUrl: USER_URL });
    vi.spyOn(devicesApi, 'damagedSignInState').mockResolvedValue({ claimId: 'c_still_damaged', state: 'bound' });

    mountDevices('personal');
    const signInBtn = await screen.findByRole('button', { name: '重新登录' });

    vi.useFakeTimers({ shouldAdvanceTime: true });
    fireEvent.click(signInBtn);
    expect(await screen.findByText(zh.devices.reach.waiting)).toBeTruthy();
    await act(async () => { await vi.advanceTimersByTimeAsync(1600); });

    // Settle respects the post-bound health read (`damaged=true`): exits finishing spinner back to the damaged card,
    // never flashing "Off" or the My devices error card.
    await waitFor(() => expect(screen.queryByText(zh.devices.reach.held.signInFinishing)).toBeNull());
    expect(screen.getByText('需要重新登录一次')).toBeTruthy();
    expect(screen.getByRole('button', { name: '重新登录' })).toBeTruthy();
    expect(screen.queryByText(zh.devices.reach.paused)).toBeNull();
    expect(screen.queryByText(zh.devices.list.mine)).toBeNull();
    expect(screen.queryByText(zh.devices.list.unknown)).toBeNull();
  });
});
