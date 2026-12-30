/** @vitest-environment jsdom */

import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { InstanceAuthorizationContext } from '@/context/InstanceAuthorizationContext';
import { defaultPartnerMailboxClient } from '@/components/workbench/letters/partnerMailboxApi';
import { DENIED_INSTANCE_CAPABILITIES } from '@/lib/sessionInfo';
import i18n from '../../i18n';
import en from '../../i18n/en.json';
import zh from '../../i18n/zh.json';
import { devicesApi } from './api';
import { ConnectionPage } from './ConnectionPage';
import { DevicesPage } from './DevicesPage';
import { said } from './testText';
import type { Device } from './types';
import type { DevicesSnapshot } from './wire';

const toasts = vi.hoisted(() => ({ show: vi.fn() }));
vi.mock('@/context/ToastContext', () => ({ useToast: () => ({ showToast: toasts.show }) }));

const HOST = 'max-app.avibe.bot';
const macbook: Device = {
  id: 'host',
  group: 'mine',
  kind: 'host',
  name: 'MacBook Pro',
  client: { kind: 'runtime' },
  self: true,
  functions: [{ kind: 'computerUse', status: 'ready' }],
};

const baseSnapshot = (): DevicesSnapshot => ({
  devices: [macbook],
  unlinkedHealth: [],
  signedOut: [],
  bulk: null,
  deviceClearAction: 'health',
});

function LocationSpy() {
  const location = useLocation();
  return <div data-testid="loc">{`${location.pathname}${location.hash}`}</div>;
}

function mountDevices(path = '/settings/remote-access', instanceKind: 'personal' | 'organization' = 'personal') {
  const capabilities = {
    ...DENIED_INSTANCE_CAPABILITIES,
    can_manage_instance: true,
    is_instance_owner: true,
  };
  return render(
    <InstanceAuthorizationContext.Provider
      value={{ remote: false, instanceKind, instanceRole: 'owner', capabilities }}
    >
      <MemoryRouter initialEntries={[path]}>
        <Routes>
          <Route path="/settings/remote-access" element={<><DevicesPage /><LocationSpy /></>} />
          <Route path="/settings/remote-access/connection" element={<LocationSpy />} />
        </Routes>
      </MemoryRouter>
    </InstanceAuthorizationContext.Provider>,
  );
}

function mountConnection(letters?: boolean, instanceKind: 'personal' | 'organization' = 'personal') {
  const capabilities = {
    ...DENIED_INSTANCE_CAPABILITIES,
    can_manage_instance: true,
    is_instance_owner: true,
  };
  return render(
    <InstanceAuthorizationContext.Provider
      value={{ remote: false, instanceKind, instanceRole: 'owner', capabilities, letters }}
    >
      <MemoryRouter initialEntries={['/settings/remote-access/connection']}>
        <Routes>
          <Route path="/settings/remote-access/connection" element={<><ConnectionPage /><LocationSpy /></>} />
          <Route path="/settings/remote-access" element={<LocationSpy />} />
        </Routes>
      </MemoryRouter>
    </InstanceAuthorizationContext.Provider>,
  );
}

describe('Remote access damaged binding · Devices & Connection', () => {
  const originalExecCommand = document.execCommand;
  const originalClipboard = navigator.clipboard;

  beforeEach(async () => {
    // Explicit clipboard isolation on the host Mac: stub both native and fallback paths.
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: { writeText: vi.fn().mockResolvedValue(undefined) },
    });
    document.execCommand = vi.fn(() => true);

    await i18n.changeLanguage('zh');
    toasts.show.mockReset();
    vi.spyOn(devicesApi, 'devices').mockResolvedValue(baseSnapshot());
    vi.spyOn(devicesApi, 'activity').mockResolvedValue({ items: [], nextCursor: null });
    vi.spyOn(devicesApi, 'address').mockResolvedValue({
      hostname: HOST,
      eligible: true,
      retired: [],
      healthConnected: false,
    });
    vi.spyOn(devicesApi, 'rebindOffered').mockResolvedValue(true);
    // Fallback tests exercise can_sign_in: false (overview answers damaged without canSignIn).
    vi.spyOn(devicesApi, 'rebind').mockResolvedValue({ state: 'damaged' });
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: originalClipboard,
    });
    document.execCommand = originalExecCommand;
  });

  // A lost tunnel token reference reads as not paired; the damaged card still comes first.
  it.each([true, false])('renders damaged copy on Devices card and navigates to Connection #rebind (paired=%s)', async (paired) => {
    vi.spyOn(devicesApi, 'status').mockResolvedValue({
      ok: true,
      enabled: true,
      paired,
      running: false,
      pid_state: 'none',
      public_url: `https://${HOST}`,
    } as never);
    vi.spyOn(devicesApi, 'remoteCredentialsDamaged').mockResolvedValue(true);

    mountDevices();
    expect(await screen.findByText(zh.devices.reach.held.statusDamaged)).toBeTruthy();
    expect(screen.getByText(zh.devices.reach.held.damagedLead)).toBeTruthy();
    expect(screen.getByText(zh.devices.reach.held.damagedBody)).toBeTruthy();
    const toggle = screen.getByRole('switch') as HTMLButtonElement;
    expect(toggle.getAttribute('aria-checked')).toBe('false');
    expect(toggle.disabled).toBe(true);
    expect(screen.queryByRole('button', { name: zh.devices.reach.copyAddress })).toBeNull();
    expect(screen.queryByRole('button', { name: zh.devices.reach.openAddress })).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: zh.devices.reach.held.damagedAction }));
    await waitFor(() => expect(screen.getByTestId('loc').textContent).toBe('/settings/remote-access/connection#rebind'));
  });

  it('flips the switch off after a successful stop, disables turning back on, and hides address actions while damaged', async () => {
    let running = true;
    vi.spyOn(devicesApi, 'status').mockImplementation(async () => ({
      ok: true,
      enabled: true,
      paired: true,
      running,
      pid_state: running ? 'cloudflared' : 'none',
      public_url: `https://${HOST}`,
    }) as never);
    vi.spyOn(devicesApi, 'remoteCredentialsDamaged').mockResolvedValue(true);
    const stopSpy = vi.spyOn(devicesApi, 'stop').mockImplementation(async () => {
      running = false;
      return { ok: true, enabled: true, paired: true, running: false, pid_state: 'none' } as never;
    });
    const startSpy = vi.spyOn(devicesApi, 'start').mockResolvedValue({
      ok: false,
      enabled: true,
      paired: true,
      running: false,
      pid_state: 'none',
    } as never);

    mountDevices();
    expect(await screen.findByText(zh.devices.reach.held.statusDamaged)).toBeTruthy();
    // While damaged, the address text stays, but copy and open buttons are hidden.
    expect(screen.getByText(HOST)).toBeTruthy();
    expect(screen.queryByRole('button', { name: zh.devices.reach.copyAddress })).toBeNull();
    expect(screen.queryByRole('button', { name: zh.devices.reach.openAddress })).toBeNull();

    const toggle = screen.getByRole('switch') as HTMLButtonElement;
    expect(toggle.getAttribute('aria-checked')).toBe('true');
    expect(toggle.disabled).toBe(false);

    fireEvent.click(toggle);
    await waitFor(() => expect(stopSpy).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(toggle.getAttribute('aria-checked')).toBe('false'));
    expect(toggle.disabled).toBe(true);
    expect(screen.getByText(zh.devices.reach.held.statusDamaged)).toBeTruthy();
    expect(screen.getByText(zh.devices.reach.held.damagedLead)).toBeTruthy();

    // Once off and damaged, turning it back on is disabled (the server always refuses).
    fireEvent.click(toggle);
    expect(startSpy).not.toHaveBeenCalled();
    expect(stopSpy).toHaveBeenCalledTimes(1);
  });

  it.each([true, false])('shows the damaged row with organization copy on an organization computer and never offers personal bind (paired=%s)', async (paired) => {
    vi.spyOn(devicesApi, 'status').mockResolvedValue({
      ok: true,
      enabled: true,
      paired,
      running: false,
      pid_state: 'none',
      public_url: `https://${HOST}`,
    } as never);
    vi.spyOn(devicesApi, 'remoteCredentialsDamaged').mockResolvedValue(true);

    mountDevices('/settings/remote-access', 'organization');
    expect(await screen.findByText(zh.devices.reach.held.statusDamaged)).toBeTruthy();
    expect(screen.getByText(zh.devices.reach.held.damagedLead)).toBeTruthy();
    expect(screen.getByText(zh.devices.reach.held.damagedBodyOrganization)).toBeTruthy();
    expect(screen.queryByText(zh.devices.reach.held.damagedBody)).toBeNull();
    expect(screen.queryByRole('button', { name: zh.devices.reach.turnOn })).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: zh.devices.reach.held.damagedAction }));
    await waitFor(() => expect(screen.getByTestId('loc').textContent).toBe('/settings/remote-access/connection#rebind'));
  });

  it('keeps an ordinary unbound organization computer on the organization notice', async () => {
    vi.spyOn(devicesApi, 'status').mockResolvedValue({
      ok: true,
      enabled: false,
      paired: false,
      running: false,
      pid_state: 'none',
      public_url: '',
    } as never);
    vi.spyOn(devicesApi, 'remoteCredentialsDamaged').mockResolvedValue(false);

    mountDevices('/settings/remote-access', 'organization');
    expect(await screen.findByText(said(zh.devices.claim.problem.organization))).toBeTruthy();
    expect(screen.queryByText(zh.devices.reach.held.damagedLead)).toBeNull();
    expect(screen.queryByRole('button', { name: zh.devices.reach.held.damagedAction })).toBeNull();
  });

  it('shows organization copy on Connection damaged row and confirmation dialog, then runs damagedReset', async () => {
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
    vi.spyOn(devicesApi, 'status').mockResolvedValue({
      ok: true,
      enabled: true,
      paired: true,
      running: false,
      pid_state: 'none',
      public_url: `https://${HOST}`,
    } as never);
    vi.spyOn(devicesApi, 'rebind').mockResolvedValue({ state: 'damaged' });
    const previewSpy = vi.spyOn(devicesApi, 'previewDamagedReset').mockResolvedValue({
      confirmationId: 'conf_org_1',
      hasSyncedHealthData: false,
    });
    const commitSpy = vi.spyOn(devicesApi, 'damagedReset').mockResolvedValue('unpaired');

    mountConnection(false, 'organization');

    expect(await screen.findByText(said(zh.devices.rebind.damagedReason))).toBeTruthy();
    expect(screen.getByText(said(zh.devices.rebind.damagedBeforeActionOrganization))).toBeTruthy();
    expect(screen.queryByText(said(zh.devices.reach.held.damagedBodyOrganization))).toBeNull();
    expect(screen.queryByText(said(zh.devices.rebind.damagedBeforeAction))).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: zh.devices.rebind.asNewAction }));
    await waitFor(() => expect(previewSpy).toHaveBeenCalledTimes(1));

    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByText(said(zh.devices.rebind.asNewLocal.next))).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: zh.devices.rebind.asNew.localAction }));
    await waitFor(() => expect(commitSpy).toHaveBeenCalledWith('conf_org_1'));

    const doneDialog = await screen.findByRole('dialog');
    expect(within(doneDialog).getByText(zh.devices.rebind.resetDoneTitle)).toBeTruthy();
    expect(within(doneDialog).getByText(said(zh.devices.rebind.resetDone))).toBeTruthy();
    expect(within(doneDialog).queryByText(/管理员|administrator/i)).toBeNull();
    expect(within(doneDialog).queryByText(zh.devices.rebind.nameBack.title)).toBeNull();
    expect(within(doneDialog).queryByRole('button', { name: zh.devices.rebind.toDevices })).toBeNull();
    expect(within(doneDialog).getAllByRole('button', { name: zh.common.close }).length).toBeGreaterThanOrEqual(1);
  });

  it('renders the Devices page without waiting when /api/health never answers', async () => {
    vi.spyOn(devicesApi, 'status').mockResolvedValue({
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
        rtt_ms: { median: 42 },
        recovery: { state: 'idle' },
      },
    } as never);
    vi.spyOn(devicesApi, 'remoteCredentialsDamaged').mockReturnValue(new Promise(() => {}));

    mountDevices();
    expect(await screen.findByText(HOST)).toBeTruthy();
    expect(screen.getByText(macbook.name)).toBeTruthy();
    expect(screen.queryByText(zh.devices.reach.held.statusDamaged)).toBeNull();
  });

  it.each([false, true] as const)(
    'runs Connection damaged-reset flow in-UI (has_synced_health_data=%s)',
    async (hasSyncedHealthData) => {
      await i18n.changeLanguage('en');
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
      vi.spyOn(devicesApi, 'status').mockResolvedValue({
        ok: true,
        enabled: true,
        paired: true,
        running: false,
        pid_state: 'none',
        public_url: `https://${HOST}`,
      } as never);
      vi.spyOn(devicesApi, 'rebind').mockResolvedValue({ state: 'damaged' });
      const previewSpy = vi.spyOn(devicesApi, 'previewDamagedReset').mockResolvedValue({
        confirmationId: 'conf_dmg_1',
        hasSyncedHealthData,
      });
      const commitSpy = vi.spyOn(devicesApi, 'damagedReset').mockResolvedValue('unpaired');

      mountConnection();

      expect(await screen.findByText(said(en.devices.rebind.damagedReason))).toBeTruthy();
      expect(screen.getByText(said(en.devices.rebind.damagedBeforeAction))).toBeTruthy();
      // Plain Bind again and Change domain must be hidden.
      expect(screen.queryByRole('button', { name: en.devices.rebind.action })).toBeNull();
      expect(screen.queryByRole('button', { name: en.devices.connection.changeDomain })).toBeNull();

      fireEvent.click(screen.getByRole('button', { name: en.devices.rebind.asNewAction }));
      await waitFor(() => expect(previewSpy).toHaveBeenCalledTimes(1));

      expect(await screen.findByText(said(en.devices.rebind.asNew.damagedLead))).toBeTruthy();
      if (hasSyncedHealthData) {
        expect(screen.getByText(said(en.devices.unbind.lostHealthDamaged))).toBeTruthy();
      } else {
        expect(screen.queryByText(said(en.devices.unbind.lostHealthDamaged))).toBeNull();
      }

      fireEvent.click(screen.getByRole('button', { name: en.devices.rebind.asNew.localAction }));
      await waitFor(() => expect(commitSpy).toHaveBeenCalledWith('conf_dmg_1'));

      expect(await screen.findByText(en.devices.rebind.resetDoneTitle)).toBeTruthy();
      expect(screen.getByRole('button', { name: en.devices.rebind.toDevices })).toBeTruthy();
    },
  );

  it('includes open-mailbox consequences in damaged-reset confirmation when letters is on and a mailbox is open', async () => {
    await i18n.changeLanguage('en');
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
    vi.spyOn(devicesApi, 'status').mockResolvedValue({
      ok: true,
      enabled: true,
      paired: true,
      running: false,
      pid_state: 'none',
      public_url: `https://${HOST}`,
    } as never);
    vi.spyOn(devicesApi, 'rebind').mockResolvedValue({ state: 'damaged' });
    vi.spyOn(devicesApi, 'previewDamagedReset').mockResolvedValue({
      confirmationId: 'conf_dmg_mail',
      hasSyncedHealthData: false,
    });
    const listMailboxes = vi.spyOn(defaultPartnerMailboxClient, 'listMailboxes').mockResolvedValue({
      available: true,
      avibe: 'studio',
      bots: [{
        bot: 'main',
        open: true,
        names: [{ name: 'helper', note: '', writes_from: true, since: '2026-12-24T00:00:00Z', closed_at: null, back_until: null, returns: false }],
      }],
    });

    mountConnection(true);
    fireEvent.click(await screen.findByRole('button', { name: en.devices.rebind.asNewAction }));

    expect(await screen.findByText(said(en.devices.rebind.asNew.damagedLead))).toBeTruthy();
    expect(listMailboxes).toHaveBeenCalledTimes(1);
    expect(screen.getByText(said(en.devices.unbind.lostLetters))).toBeTruthy();
  });
});
