/** @vitest-environment jsdom */

import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const api = vi.hoisted(() => ({
  getConfig: vi.fn(),
  getAuthSession: vi.fn(),
}));

vi.mock('@/context/ApiContext', () => ({ useApi: () => api }));
vi.mock('@/context/ToastContext', () => ({ useToast: () => ({ showToast: vi.fn() }) }));

import { AuthGuard } from '@/App';
import { OWNER_INSTANCE_CAPABILITIES } from '@/lib/sessionInfo';
import i18n from '../../i18n';
import zh from '../../i18n/zh.json';
import { devicesApi } from './api';
import { ConnectionPage } from './ConnectionPage';
import { DevicesPage } from './DevicesPage';
import { said } from './testText';

const HOST = 'max-app.avibe.bot';

describe('Organization damaged-reset refreshes /api/session for the Devices page behind it', () => {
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
    api.getConfig.mockReset();
    api.getAuthSession.mockReset();
    api.getConfig.mockResolvedValue({ mode: 'self_host', setup_state: { needs_setup: false } });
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

  it('re-reads /api/session after clearing so Devices shows the ordinary unbound card without a reload, while keeping the organization cleared dialog open', async () => {
    let instanceKind: 'organization' | null = 'organization';
    let paired = true;
    let damaged = true;

    api.getAuthSession.mockImplementation(async () => ({
      remote: false as const,
      instance_kind: instanceKind,
      instance_role: 'owner' as const,
      capabilities: OWNER_INSTANCE_CAPABILITIES,
      author_id: 'local',
    }));

    vi.spyOn(devicesApi, 'devices').mockResolvedValue({
      devices: [{
        id: 'host',
        group: 'mine',
        kind: 'host',
        name: 'MacBook Pro',
        client: { kind: 'runtime' },
        self: true,
        functions: [{ kind: 'computerUse', status: 'ready' }],
      }],
      unlinkedHealth: [],
      signedOut: [],
      bulk: null,
      deviceClearAction: null,
    });
    vi.spyOn(devicesApi, 'activity').mockResolvedValue({ items: [], nextCursor: null });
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
      ok: true,
      enabled: paired,
      paired,
      running: false,
      pid_state: 'none',
      public_url: paired ? `https://${HOST}` : '',
    }) as never);
    vi.spyOn(devicesApi, 'address').mockImplementation(async () => ({
      hostname: paired ? HOST : '',
      eligible: false,
      retired: [],
      healthConnected: false,
    }));
    vi.spyOn(devicesApi, 'rebindOffered').mockResolvedValue(true);
    vi.spyOn(devicesApi, 'remoteCredentialsDamaged').mockImplementation(async () => damaged);
    vi.spyOn(devicesApi, 'rebind').mockImplementation(async () => (damaged ? { state: 'damaged' } : { state: 'unpaired' }));
    vi.spyOn(devicesApi, 'previewDamagedReset').mockResolvedValue({
      confirmationId: 'conf_org_session',
      hasSyncedHealthData: false,
    });
    vi.spyOn(devicesApi, 'damagedReset').mockImplementation(async () => {
      instanceKind = null;
      paired = false;
      damaged = false;
      return 'unpaired';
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

    const rebindButton = await screen.findByRole('button', { name: zh.devices.rebind.asNewAction });
    const sessionCallsBeforeReset = api.getAuthSession.mock.calls.length;

    fireEvent.click(rebindButton);
    const confirmDialog = await screen.findByRole('dialog');
    fireEvent.click(within(confirmDialog).getByRole('button', { name: zh.devices.rebind.asNew.localAction }));

    // The cleared dialog stays open with ONLY title, first sentence, and Close for an organization.
    const doneDialog = await screen.findByRole('dialog');
    expect(await within(doneDialog).findByText(zh.devices.rebind.resetDoneTitle)).toBeTruthy();
    expect(within(doneDialog).getByText(said(zh.devices.rebind.resetDone))).toBeTruthy();
    expect(within(doneDialog).queryByText(zh.devices.rebind.nameBack.title)).toBeNull();
    expect(within(doneDialog).queryByRole('button', { name: zh.devices.rebind.toDevices })).toBeNull();
    expect(within(doneDialog).queryByText(/管理员|administrator/i)).toBeNull();

    // /api/session is re-read automatically after the reset.
    await waitFor(() => expect(api.getAuthSession.mock.calls.length).toBeGreaterThan(sessionCallsBeforeReset));

    // Close the cleared dialog and return to Devices: shows the ordinary unbound card right away.
    fireEvent.click(within(doneDialog).getAllByRole('button', { name: zh.common.close })[0]);
    fireEvent.click(screen.getByRole('button', { name: zh.devices.backToDevices }));

    expect(await screen.findByRole('button', { name: zh.devices.reach.turnOn })).toBeTruthy();
    expect(screen.queryByText(said(zh.devices.claim.problem.organization))).toBeNull();
  });
});
