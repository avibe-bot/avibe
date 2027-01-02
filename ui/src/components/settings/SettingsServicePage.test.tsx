/* @vitest-environment jsdom */
/* @vitest-environment-options {"url": "http://127.0.0.1:5123/settings/service"} */

import { createInstance } from 'i18next';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { Link, MemoryRouter, Route, useLocation } from 'react-router-dom';
import { useEffect, useRef } from 'react';
import { SettingsOverlayDialog } from './SettingsOverlayDialog';
import { afterEach, describe, expect, it, vi } from 'vitest';

const api = vi.hoisted(() => ({ getConfig: vi.fn(), mutateConfig: vi.fn() }));
const statusContext = vi.hoisted(() => ({
  status: { state: 'running', service_pid: 4321, ui_pid: 4320 },
  health: true,
  readiness: undefined as ServiceReadiness | undefined,
  refreshStatus: vi.fn(),
  control: vi.fn(),
}));

vi.mock('../../context/ApiContext', () => ({ useApi: () => api }));
vi.mock('../../context/StatusContext', () => ({ useStatus: () => statusContext }));
const authorization = vi.hoisted(() => ({ capabilities: { is_instance_owner: true } }));
vi.mock('@/context/InstanceAuthorizationContext', () => ({ useInstanceAuthorization: () => authorization }));
const apiFetch = vi.hoisted(() => vi.fn());
vi.mock('@/lib/apiFetch', () => ({ apiFetch }));
vi.mock('./SettingsPageShell', () => ({
  SettingsPageShell: ({ children }: { children: React.ReactNode }) => children,
}));

import en from '../../i18n/en.json';
import zh from '../../i18n/zh.json';
import {
  MIGRATING_SERVICE_READINESS,
  UNREACHABLE_SERVICE_READINESS,
  type ServiceReadiness,
} from '@/lib/useServiceReadiness';
import { SettingsServicePage } from './SettingsServicePage';

const renderPage = (lng: 'en' | 'zh' = 'en', initialEntry = '/settings/service') => {
  const i18n = createInstance();
  void i18n.use(initReactI18next).init({
    lng,
    resources: { en: { translation: en }, zh: { translation: zh } },
    interpolation: { escapeValue: false },
    initImmediate: false,
  });
  const page = () => (
    <I18nextProvider i18n={i18n}>
      <MemoryRouter initialEntries={[initialEntry]}>
        <SettingsServicePage />
      </MemoryRouter>
    </I18nextProvider>
  );
  const result = render(page());
  return { ...result, updateStatus: () => result.rerender(page()) };
};

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  statusContext.status = { state: 'running', service_pid: 4321, ui_pid: 4320 };
  statusContext.readiness = undefined;
  authorization.capabilities = { is_instance_owner: true };
  vi.clearAllMocks();
  vi.restoreAllMocks();
});

describe('service control refused by the server', () => {
  it('tells the person the restart did not happen and why', async () => {
    api.getConfig.mockResolvedValue({ ui: {} });
    // What StatusProvider.control throws for the 409 /api/control answers when
    // the Avibe running here is not this desktop Runtime's.
    statusContext.control.mockRejectedValue(
      Object.assign(new Error('Control action restart failed with status 409'), { code: 'restart_refused' }),
    );
    vi.spyOn(console, 'error').mockImplementation(() => {});
    renderPage();

    const restart = screen.getByRole('button', { name: en.common.restart });
    await userEvent.click(restart);

    expect(statusContext.control).toHaveBeenCalledWith('restart');
    expect(await screen.findByText(en.settings.restartRefused)).toBeTruthy();
    expect(screen.queryByText('PID 4321')).toBeNull();
    expect((restart as HTMLButtonElement).disabled).toBe(false);
  });

  it('tells the person the start did not happen and why', async () => {
    api.getConfig.mockResolvedValue({ ui: {} });
    statusContext.status = { state: 'stopped', service_pid: 4321, ui_pid: 4320 };
    // What StatusProvider.control throws for the 409 /api/control answers when
    // the service running here is not this desktop Runtime's.
    statusContext.control.mockRejectedValue(
      Object.assign(new Error('Control action start failed with status 409'), { code: 'start_refused' }),
    );
    vi.spyOn(console, 'error').mockImplementation(() => {});
    renderPage();

    const start = screen.getByRole('button', { name: en.common.start });
    await userEvent.click(start);

    expect(statusContext.control).toHaveBeenCalledWith('start');
    expect(await screen.findByText(en.settings.startRefused)).toBeTruthy();
    expect((start as HTMLButtonElement).disabled).toBe(false);
  });
});

describe('the console server host on an Avibe bound to an account', () => {
  it.each([
    ['bound', { instance_id: 'fixture-instance' }, true],
    ['not bound', { instance_id: '' }, false],
  ])('%s: says whether a network address still lets other devices in', async (_label, vibe_cloud, said) => {
    api.getConfig.mockResolvedValue({ ui: { setup_host: '192.168.1.20' }, remote_access: { vibe_cloud } });
    renderPage();

    expect(await screen.findByText(en.settings.consoleServerHint)).toBeTruthy();
    expect(Boolean(screen.queryByText(en.settings.consoleServerBound))).toBe(said);
  });
});

describe('saving the console server host', () => {
  const saveHost = async (host: string) => {
    api.getConfig.mockResolvedValue({
      ui: { setup_host: '127.0.0.1', setup_port: 5123 },
      remote_access: { vibe_cloud: { instance_id: 'fixture-instance' } },
    });
    api.mutateConfig.mockResolvedValue({});
    renderPage();
    const field = await screen.findByLabelText(en.dashboard.host);
    // One edit: the field puts its default back when emptied, so it cannot be cleared and retyped.
    fireEvent.change(field, { target: { value: host } });
    await userEvent.click(screen.getByRole('button', { name: en.common.saveAndRestart }));
  };
  const hostsWritten = () => api.mutateConfig.mock.calls.map(([changes]) => changes[0].value);

  it('writes nothing for an address the server cannot listen on, and says so', async () => {
    await saveHost('192.168.1');

    expect(await screen.findByText(en.settings.consoleServerInvalidHost)).toBeTruthy();
    expect(api.mutateConfig).not.toHaveBeenCalled();
    expect(apiFetch).not.toHaveBeenCalled();
  });

  it('takes the host back out of the configuration when the server refuses to listen there', async () => {
    apiFetch.mockResolvedValue({ ok: false, status: 400 });
    await saveHost('192.168.1.20');

    expect(await screen.findByText(en.common.saveFailed)).toBeTruthy();
    expect(hostsWritten()).toEqual(['192.168.1.20', '127.0.0.1']);
  });

  it('keeps a page on this computer where it is when the host becomes a network address', async () => {
    apiFetch.mockResolvedValue({ ok: true, status: 200 });
    await saveHost('192.168.1.20');

    expect(await screen.findByText(en.dashboard.uiRestartMessage)).toBeTruthy();
    expect(hostsWritten()).toEqual(['192.168.1.20']);
    // The bound line stays beside the result: this is when it matters.
    expect(screen.getByText(en.settings.consoleServerBound)).toBeTruthy();
    expect(JSON.parse(apiFetch.mock.calls[0][1].body)).toEqual({ host: '192.168.1.20', port: 5123 });
  });
});

describe('the console server address for someone who is not the owner', () => {
  it('is shown, with nothing to edit and no save for it, and the rest of the page stays', async () => {
    authorization.capabilities = { is_instance_owner: false };
    api.getConfig.mockResolvedValue({ ui: { setup_host: 'fd00::4', setup_port: 6000 } });
    renderPage();

    expect(await screen.findByText('[fd00::4]:6000')).toBeTruthy();
    expect(screen.getByText(en.settings.consoleServerOwnerOnly)).toBeTruthy();
    expect(screen.queryByLabelText(en.dashboard.host)).toBeNull();
    expect(screen.queryByLabelText(en.dashboard.port)).toBeNull();
    expect(screen.queryByRole('button', { name: en.common.saveAndRestart })).toBeNull();
    // Run control and the instance name are as before.
    expect(screen.getByRole('button', { name: en.common.restart })).toBeTruthy();
    expect(screen.getByRole('button', { name: en.common.save })).toBeTruthy();
  });
});

describe('browser extension access', () => {
  it('tells the owner to pair again when publication is paused, while allowing them to turn access off', async () => {
    api.getConfig.mockResolvedValue({ ui: {}, capabilities: { browser_channel_settings: true } });
    const decisionId = 'a'.repeat(32);
    apiFetch.mockResolvedValueOnce(Response.json({
      enabled: true, activation: 'unknown', blocked: 'publication_pairing_required', decision_id: decisionId,
    })).mockResolvedValueOnce(Response.json({ enabled: false, activation: 'off', closure: 'closed' }));
    renderPage();

    expect(await screen.findByText(en.settings.browserExtensionPublicationPairingRequired)).toBeTruthy();
    expect(screen.queryByText(en.settings.browserExtensionRestart)).toBeNull();
    const toggle = screen.getByRole('switch', { name: en.settings.browserExtensionTitle });
    await userEvent.click(toggle);
    expect(await screen.findByText(en.settings.browserExtensionClosed)).toBeTruthy();
    expect(JSON.parse(apiFetch.mock.calls[1][1].body)).toEqual({ enabled: false, decision_id: decisionId });
  });

  it('shows the applied setting and Wi-Fi controls when pairing finishes without a service restart', async () => {
    vi.useFakeTimers();
    api.getConfig.mockResolvedValue({ ui: {}, capabilities: { browser_channel_settings: true, browser_lan: true } });
    apiFetch.mockResolvedValueOnce(Response.json({
      enabled: true, activation: 'unknown', blocked: 'publication_pairing_verifying',
    })).mockResolvedValueOnce(Response.json({ enabled: true, activation: 'applied' }));
    renderPage();

    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    expect(screen.getByText(en.settings.browserExtensionPublicationPairingVerifying)).toBeTruthy();
    expect(screen.queryByRole('switch', { name: en.settings.browserLanTitle })).toBeNull();

    await act(async () => { await vi.advanceTimersByTimeAsync(1_000); });
    expect(screen.queryByText(en.settings.browserExtensionPublicationPairingVerifying)).toBeNull();
    expect(screen.getByText(en.settings.browserExtensionApplied)).toBeTruthy();
    expect(screen.getByRole('switch', { name: en.settings.browserLanTitle })).toBeTruthy();
    expect(apiFetch).toHaveBeenCalledTimes(2);
    expect(statusContext.control).not.toHaveBeenCalled();
  });

  it('refreshes the saved setting on the same page as both processes restart', async () => {
    api.getConfig.mockResolvedValue({ ui: {}, capabilities: { browser_channel_settings: true } });
    statusContext.control.mockResolvedValue({});
    let activation = 'restart_required';
    apiFetch.mockImplementation(async () => Response.json({ enabled: true, activation }));
    const page = renderPage();

    expect(await screen.findByText(en.settings.browserExtensionRestart)).toBeTruthy();
    await userEvent.click(screen.getByRole('button', { name: en.common.restart }));
    expect(statusContext.control).toHaveBeenCalledWith('restart');

    activation = 'unknown';
    statusContext.status = { state: 'restarting', service_pid: 4321, ui_pid: 4320 };
    page.updateStatus();
    expect(await screen.findByText(en.settings.browserExtensionStatusUnknown)).toBeTruthy();

    activation = 'restart_required';
    statusContext.status = { state: 'running', service_pid: 4322, ui_pid: 4320 };
    page.updateStatus();
    expect(await screen.findByText(en.settings.browserExtensionRestart)).toBeTruthy();
    expect(screen.queryByText(en.settings.browserExtensionApplied)).toBeNull();

    activation = 'applied';
    statusContext.status = { state: 'running', service_pid: 4322, ui_pid: 4323 };
    page.updateStatus();
    expect(await screen.findByText(en.settings.browserExtensionApplied)).toBeTruthy();
    expect(screen.getByRole('switch', { name: en.settings.browserExtensionTitle }).getAttribute('aria-checked')).toBe('true');
  });

  it.each([503, 'unknown'])('finishes restart readback when the first read after startup returns %s', async (firstRead) => {
    vi.useFakeTimers();
    api.getConfig.mockResolvedValue({ ui: {}, capabilities: { browser_channel_settings: true } });
    statusContext.control.mockResolvedValue({});
    apiFetch
      .mockResolvedValueOnce(Response.json({ enabled: true, activation: 'restart_required' }))
      .mockResolvedValueOnce(firstRead === 503
        ? Response.json({}, { status: 503 })
        : Response.json({ enabled: true, activation: firstRead }))
      .mockResolvedValueOnce(Response.json({ enabled: true, activation: 'applied' }));
    const page = renderPage();
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    expect(screen.getByText(en.settings.browserExtensionRestart)).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: en.common.restart }));
    statusContext.status = { state: 'running', service_pid: 4322, ui_pid: 4323 };
    page.updateStatus();
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    expect(screen.queryByText(en.settings.browserExtensionApplied)).toBeNull();
    await act(async () => { await vi.advanceTimersByTimeAsync(1_000); });
    expect(screen.getByText(en.settings.browserExtensionApplied)).toBeTruthy();
  });

  it('shows the saved default and restart instruction, then reflects the owner PUT response', async () => {
    api.getConfig.mockResolvedValue({ ui: {}, capabilities: { browser_channel_settings: true } });
    apiFetch.mockResolvedValueOnce(new Response(JSON.stringify({ enabled: false, activation: 'applied', can_enable: true })))
      .mockResolvedValueOnce(new Response(JSON.stringify({ enabled: true, activation: 'restart_required' })));
    renderPage();

    const toggle = await screen.findByRole('switch', { name: en.settings.browserExtensionTitle });
    expect(toggle.getAttribute('aria-checked')).toBe('false');
    expect(screen.queryByText(en.settings.browserExtensionApplied)).toBeNull();
    await waitFor(() => expect((toggle as HTMLButtonElement).disabled).toBe(false));
    await userEvent.click(toggle);
    expect(await screen.findByText(en.settings.browserExtensionRestart)).toBeTruthy();
    expect(toggle.getAttribute('aria-checked')).toBe('true');
    expect(screen.queryByText(en.settings.browserExtensionApplied)).toBeNull();
    expect(apiFetch.mock.calls[1][0]).toBe('/api/settings/browser-extension');
    expect(apiFetch.mock.calls[1][1].method).toBe('PUT');
    expect(JSON.parse(apiFetch.mock.calls[1][1].body)).toEqual({ enabled: true });
    expect(statusContext.control).not.toHaveBeenCalled();
  });

  it('keeps the saved choice visible while activation is unknown and reflects a fresh read', async () => {
    api.getConfig.mockResolvedValue({ ui: {}, capabilities: { browser_channel_settings: true } });
    apiFetch.mockResolvedValueOnce(new Response(JSON.stringify({ enabled: true })))
      .mockResolvedValueOnce(new Response(JSON.stringify({ enabled: true, activation: 'applied' })));
    const view = renderPage();
    const toggle = await screen.findByRole('switch', { name: en.settings.browserExtensionTitle });
    expect(await screen.findByText(en.settings.browserExtensionStatusUnknown)).toBeTruthy();
    expect(toggle.getAttribute('aria-checked')).toBe('true');
    expect(apiFetch).toHaveBeenCalledTimes(1);
    view.unmount();

    renderPage();
    expect(await screen.findByText(en.settings.browserExtensionApplied)).toBeTruthy();
    expect(screen.queryByText(en.settings.browserExtensionStatusUnknown)).toBeNull();
  });

  it.each([
    ['browser_channel_config_recovery_required', en.settings.browserExtensionRepairConfig],
    ['browser_channel_save_failed', en.common.saveFailed],
  ])('handles the saved choice when %s is returned', async (code, message) => {
    api.getConfig.mockResolvedValue({ ui: {}, capabilities: { browser_channel_settings: true } });
    apiFetch.mockResolvedValueOnce(new Response(JSON.stringify({ enabled: false, activation: 'applied', can_enable: true })))
      .mockResolvedValueOnce(new Response(JSON.stringify({ code }), { status: 409 }));
    renderPage();

    const toggle = await screen.findByRole('switch', { name: en.settings.browserExtensionTitle });
    await waitFor(() => expect((toggle as HTMLButtonElement).disabled).toBe(false));
    await userEvent.click(toggle);
    expect((await screen.findByRole('alert')).textContent).toBe(message);
    expect(toggle.getAttribute('aria-checked')).toBe('false');
    expect(statusContext.control).not.toHaveBeenCalled();
  });

  it('can close the known decision despite a config warning and retains its ID on database errors', async () => {
    api.getConfig.mockResolvedValue({ ui: {}, capabilities: { browser_channel_settings: true } });
    const decision_id = 'a'.repeat(32);
    apiFetch.mockResolvedValueOnce(new Response(JSON.stringify({ enabled: true, blocked: 'config', decision_id })))
      .mockResolvedValueOnce(new Response(JSON.stringify({ code: 'browser_channel_settings_unavailable' }), { status: 503 }))
      .mockResolvedValueOnce(new Response(JSON.stringify({ enabled: false, activation: 'off', closure: 'closed' })));
    renderPage();

    const toggle = await screen.findByRole('switch', { name: en.settings.browserExtensionTitle });
    expect(screen.getByText(en.settings.browserExtensionReadConfigFailed)).toBeTruthy();
    expect(screen.queryByText(en.settings.browserExtensionApplied)).toBeNull();
    expect(screen.queryByText(en.settings.browserExtensionRestart)).toBeNull();
    await userEvent.click(toggle);
    expect(await screen.findByText(en.settings.browserExtensionSettingUnavailable)).toBeTruthy();
    await userEvent.click(toggle);
    expect(await screen.findByText(en.settings.browserExtensionClosed)).toBeTruthy();
    expect(screen.queryByRole('switch', { name: en.settings.browserExtensionTitle })).toBeNull();
    for (const [, details] of apiFetch.mock.calls.slice(1)) {
      expect(details.method).toBe('PUT');
      expect(JSON.parse(details.body)).toEqual({ enabled: false, decision_id });
    }
    expect(statusContext.control).not.toHaveBeenCalled();
  });

  it('does not show a first-use row while the database is unavailable', async () => {
    api.getConfig.mockResolvedValue({ ui: {}, capabilities: { browser_channel_settings: true } });
    apiFetch.mockResolvedValueOnce(new Response(null, { status: 503 }));
    renderPage();

    await waitFor(() => expect(apiFetch).toHaveBeenCalledOnce());
    expect(screen.queryByRole('alert')).toBeNull();
    expect(screen.queryByText(en.settings.browserExtensionTitle)).toBeNull();
  });

  it('requires a refresh rather than closing a replacement decision automatically', async () => {
    api.getConfig.mockResolvedValue({ ui: {}, capabilities: { browser_channel_settings: true } });
    apiFetch.mockResolvedValueOnce(new Response(JSON.stringify({ enabled: true, decision_id: 'a'.repeat(32) })))
      .mockResolvedValueOnce(new Response(JSON.stringify({ code: 'browser_channel_decision_changed' }), { status: 409 }));
    renderPage();

    const toggle = await screen.findByRole('switch', { name: en.settings.browserExtensionTitle });
    await userEvent.click(toggle);
    expect(await screen.findByText(en.settings.browserExtensionDecisionChanged)).toBeTruthy();
    expect((toggle as HTMLButtonElement).disabled).toBe(true);
    expect(apiFetch).toHaveBeenCalledTimes(2);
    expect(screen.queryByText(en.settings.browserExtensionClosed)).toBeNull();
  });

  it('hides first enable until release is ready but lets an existing installation close immediately', async () => {
    api.getConfig.mockResolvedValue({ ui: {}, capabilities: { browser_channel_settings: true, browser_lan: true } });
    apiFetch.mockResolvedValueOnce(new Response(JSON.stringify({ enabled: false, can_enable: false, activation: 'applied' })));
    const first = renderPage();
    await waitFor(() => expect(apiFetch).toHaveBeenCalledTimes(1));
    expect(screen.queryByText(en.settings.browserExtensionTitle)).toBeNull();
    first.unmount();

    apiFetch.mockResolvedValueOnce(new Response(JSON.stringify({ enabled: true, can_enable: false, activation: 'applied' })))
      .mockResolvedValueOnce(new Response(JSON.stringify({ enabled: false, can_enable: false, closure: 'closed' })));
    renderPage();
    const toggle = await screen.findByRole('switch', { name: en.settings.browserExtensionTitle });
    expect(toggle.getAttribute('aria-checked')).toBe('true');
    expect(await screen.findByRole('switch', { name: en.settings.browserLanTitle })).toBeTruthy();
    await userEvent.click(toggle);
    expect(await screen.findByText(en.settings.browserExtensionClosed)).toBeTruthy();
    expect(apiFetch).toHaveBeenCalledTimes(3);
    expect(screen.queryByRole('switch', { name: en.settings.browserLanTitle })).toBeNull();
    expect(screen.queryByRole('switch', { name: en.settings.browserExtensionTitle })).toBeNull();
    expect(statusContext.control).not.toHaveBeenCalled();
  });

  it('stays hidden without re-reading across runtime changes after a hidden answer', async () => {
    api.getConfig.mockResolvedValue({ ui: {}, capabilities: { browser_channel_settings: true } });
    apiFetch
      .mockResolvedValueOnce(Response.json({ enabled: false, can_enable: false, activation: 'applied' }))
      .mockRejectedValue(new Error('offline'));
    const page = renderPage();

    await waitFor(() => expect(apiFetch).toHaveBeenCalledTimes(1));
    expect(screen.queryByText(en.settings.browserExtensionTitle)).toBeNull();

    statusContext.status = { state: 'restarting', service_pid: 4321, ui_pid: 4320 };
    page.updateStatus();
    statusContext.status = { state: 'running', service_pid: 4322, ui_pid: 4323 };
    page.updateStatus();
    await act(async () => { await Promise.resolve(); });

    expect(apiFetch).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole('alert')).toBeNull();
    expect(screen.queryByText(en.settings.browserExtensionTitle)).toBeNull();
    expect(screen.queryByText(en.settings.browserExtensionSettingUnavailable)).toBeNull();
  });
});

describe('browser LAN consent', () => {
  it('shows the disclosure before saving only the owner’s LAN preference', async () => {
    api.getConfig.mockResolvedValue({ ui: {}, capabilities: { browser_lan: true } });
    api.mutateConfig.mockResolvedValue({});
    renderPage();

    const toggle = await screen.findByRole('switch', { name: en.settings.browserLanTitle });
    expect(toggle.getAttribute('aria-checked')).toBe('false');
    expect(screen.getByText(en.settings.browserLanDisclosure).id).toBe(toggle.getAttribute('aria-describedby'));
    await userEvent.click(toggle);
    await waitFor(() => expect(toggle.getAttribute('aria-checked')).toBe('true'));
    expect(api.mutateConfig).toHaveBeenCalledExactlyOnceWith([
      { kind: 'set', path: ['ui', 'browser_lan_enabled'], value: true },
    ]);
    expect(apiFetch).not.toHaveBeenCalled();
  });

  it('does not offer this control to a member', async () => {
    authorization.capabilities = { is_instance_owner: false };
    api.getConfig.mockResolvedValue({ ui: {}, capabilities: { browser_lan: true } });
    renderPage();

    await screen.findByText(en.settings.consoleServerOwnerOnly);
    expect(screen.queryByRole('switch', { name: en.settings.browserLanTitle })).toBeNull();
  });
});

describe('startup disk-space refusal in Settings > Service', () => {
  const baseRefusal = {
    kind: 'insufficient_disk_space' as const,
    need_bytes: 2_100_000_001,
    path: '/Volumes/Data/Avibe/state',
    nothing_changed: true,
  };

  it('keeps bare PID - when stopped with no startup_refusal', async () => {
    api.getConfig.mockResolvedValue({ ui: {} });
    statusContext.status = { state: 'stopped' } as typeof statusContext.status;
    const { container } = renderPage('en');

    expect(await screen.findByText('PID -')).toBeTruthy();
    expect(container.querySelector('[data-startup-refusal]')).toBeNull();
    expect(container.querySelector('.bg-gold\\/\\[0\\.06\\]')).toBeNull();
  });

  it('replaces bare PID - with the exact English refusal sentence and keeps Start as retry', async () => {
    api.getConfig.mockResolvedValue({ ui: {} });
    statusContext.status = {
      state: 'stopped',
      startup_refusal: baseRefusal,
    } as typeof statusContext.status;
    statusContext.control.mockResolvedValue({});
    renderPage('en');

    const alert = await screen.findByRole('alert');
    expect(alert.textContent).toBe(
      "Not enough free disk space, so Avibe didn't start; nothing was changed. Free at least 2.2 GB on the disk that holds /Volumes/Data/Avibe/state, then choose Start.",
    );
    expect(screen.queryByText('PID -')).toBeNull();

    const start = screen.getByRole('button', { name: en.common.start });
    await userEvent.click(start);
    expect(statusContext.control).toHaveBeenCalledWith('start');
  });

  it('drops the nothing-was-changed clause when nothing_changed is false in English and Chinese', async () => {
    api.getConfig.mockResolvedValue({ ui: {} });
    statusContext.status = {
      state: 'stopped',
      startup_refusal: { ...baseRefusal, nothing_changed: false },
    } as typeof statusContext.status;
    renderPage('en');

    expect((await screen.findByRole('alert')).textContent).toBe(
      "Not enough free disk space, so Avibe didn't start. Free at least 2.2 GB on the disk that holds /Volumes/Data/Avibe/state, then choose Start.",
    );
    cleanup();

    renderPage('zh');
    expect((await screen.findByRole('alert')).textContent).toBe(
      '磁盘空间不够，Avibe 没有启动。请在 /Volumes/Data/Avibe/state 所在的磁盘上腾出至少 2.2 GB，然后点「启动」。',
    );
  });

  it('renders the exact Chinese refusal sentence when nothing_changed is true', async () => {
    api.getConfig.mockResolvedValue({ ui: {} });
    statusContext.status = {
      state: 'stopped',
      startup_refusal: baseRefusal,
    } as typeof statusContext.status;
    renderPage('zh');

    expect((await screen.findByRole('alert')).textContent).toBe(
      '磁盘空间不够，Avibe 没有启动，数据没有改动。请在 /Volumes/Data/Avibe/state 所在的磁盘上腾出至少 2.2 GB，然后点「启动」。',
    );
  });
});

describe('database migrating state in Settings > Service', () => {
  it('shows Starting, the exact shared sentence in en and zh, no Start button, and disabled Restart', async () => {
    api.getConfig.mockResolvedValue({ ui: {} });
    statusContext.status = { state: 'starting' } as typeof statusContext.status;
    statusContext.readiness = MIGRATING_SERVICE_READINESS;

    renderPage('en');
    expect(await screen.findByText(en.common.starting)).toBeTruthy();
    expect(screen.queryByText(en.common.stopped)).toBeNull();
    expect(screen.getByRole('status').textContent).toBe(en.common.databaseMigrating);
    expect(screen.queryByRole('button', { name: en.common.start })).toBeNull();
    expect((screen.getByRole('button', { name: en.common.restart }) as HTMLButtonElement).disabled).toBe(true);
    cleanup();

    renderPage('zh');
    expect(await screen.findByText(zh.common.starting)).toBeTruthy();
    expect(screen.queryByText(zh.common.stopped)).toBeNull();
    expect(screen.getByRole('status').textContent).toBe(zh.common.databaseMigrating);
    expect(screen.queryByRole('button', { name: zh.common.start })).toBeNull();
    expect((screen.getByRole('button', { name: zh.common.restart }) as HTMLButtonElement).disabled).toBe(true);
  });

  it('shows Starting without the database-migrating sentence for an ordinary non-migrating start', async () => {
    api.getConfig.mockResolvedValue({ ui: {} });
    statusContext.status = { state: 'starting' } as typeof statusContext.status;
    statusContext.readiness = undefined;

    renderPage('en');
    expect(await screen.findByText(en.common.starting)).toBeTruthy();
    expect(screen.queryByText(en.common.databaseMigrating)).toBeNull();
    expect((screen.getByRole('button', { name: en.common.restart }) as HTMLButtonElement).disabled).toBe(false);
  });

  it('shows Stopped and keeps Start visible when cached status is restarting but readiness is unreachable', async () => {
    api.getConfig.mockResolvedValue({ ui: {} });
    statusContext.status = { state: 'restarting' } as typeof statusContext.status;
    statusContext.readiness = UNREACHABLE_SERVICE_READINESS;

    renderPage('en');
    expect(await screen.findByText(en.common.stopped)).toBeTruthy();
    expect(screen.queryByText(en.common.starting)).toBeNull();
    expect(screen.queryByText(en.common.databaseMigrating)).toBeNull();
    expect(screen.getByRole('button', { name: en.common.start })).toBeTruthy();
  });

  it('overrides a stale cached running status when readiness reports database_migrating', async () => {
    api.getConfig.mockResolvedValue({ ui: {} });
    statusContext.status = { state: 'running', service_pid: 4321, ui_pid: 4320 };
    statusContext.readiness = MIGRATING_SERVICE_READINESS;

    renderPage('en');
    expect(await screen.findByText(en.common.starting)).toBeTruthy();
    expect(screen.queryByText(en.common.running)).toBeNull();
    expect(screen.getByRole('status').textContent).toBe(en.common.databaseMigrating);
    expect(screen.queryByRole('button', { name: en.common.stop })).toBeNull();
    expect(screen.queryByRole('button', { name: en.common.start })).toBeNull();
    expect((screen.getByRole('button', { name: en.common.restart }) as HTMLButtonElement).disabled).toBe(true);
  });

  it('lands focus on the Service Runtime section heading (never the immediate Restart button) for #service-runtime', async () => {
    api.getConfig.mockResolvedValue({ ui: {} });
    const scrollIntoView = vi.fn();
    const originalScrollIntoView = Element.prototype.scrollIntoView;
    Element.prototype.scrollIntoView = scrollIntoView;
    try {
      renderPage('en', '/settings/service#service-runtime');
      const heading = await screen.findByRole('heading', { level: 2, name: en.settings.serviceRuntimeTitle });
      expect(heading.id).toBe('service-runtime');
      expect(heading.getAttribute('tabindex')).toBe('-1');
      await waitFor(() => expect(document.activeElement).toBe(heading));
      expect(scrollIntoView).toHaveBeenCalledWith({ block: 'start' });
      const restartButton = screen.getByRole('button', { name: en.common.restart });
      expect(document.activeElement).not.toBe(restartButton);
      fireEvent.keyDown(heading, { key: 'Enter' });
      expect(statusContext.control).not.toHaveBeenCalled();
    } finally {
      Element.prototype.scrollIntoView = originalScrollIntoView;
    }
  });

  it('returns focus to the initiating restart link when closing SettingsOverlayDialog with Escape', async () => {
    api.getConfig.mockResolvedValue({ ui: {} });
    const scrollIntoView = vi.fn();
    const originalScrollIntoView = Element.prototype.scrollIntoView;
    Element.prototype.scrollIntoView = scrollIntoView;
    const i18n = createInstance();
    void i18n.use(initReactI18next).init({
      lng: 'en',
      resources: { en: { translation: en }, zh: { translation: zh } },
      interpolation: { escapeValue: false },
      initImmediate: false,
    });

    function Harness() {
      const location = useLocation();
      const lastFocusRef = useRef<HTMLElement | null>(null);
      const settingsSurfaceOpenRef = useRef(false);
      const locationRef = useRef(location);
      const settingsVisitRef = useRef(0);
      const focusFrameRef = useRef<number | null>(null);
      const open = location.pathname.startsWith('/settings');
      useEffect(() => {
        settingsSurfaceOpenRef.current = open;
        locationRef.current = location;
      }, [open, location]);
      return (
        <div>
          <button type="button" data-settings-toggle="true">Settings</button>
          <Link
            to="/settings/service#service-runtime"
            onFocus={(event) => { lastFocusRef.current = event.currentTarget; }}
          >
            Restart Avibe once
          </Link>
          {open && (
            <SettingsOverlayDialog
              origin={{ location: { pathname: '/', search: '', hash: '' } }}
              lastFocusRef={lastFocusRef}
              settingsSurfaceOpenRef={settingsSurfaceOpenRef}
              locationRef={locationRef}
              settingsVisitRef={settingsVisitRef}
              focusFrameRef={focusFrameRef}
              fallbackElement={<div />}
            >
              <Route path="/settings/service" element={<SettingsServicePage />} />
            </SettingsOverlayDialog>
          )}
        </div>
      );
    }

    try {
      const user = userEvent.setup();
      render(
        <I18nextProvider i18n={i18n}>
          <MemoryRouter initialEntries={['/']}>
            <Harness />
          </MemoryRouter>
        </I18nextProvider>,
      );
      const link = screen.getByRole('link', { name: 'Restart Avibe once' });
      link.focus();
      await user.keyboard('{Enter}');

      const heading = await screen.findByRole('heading', { level: 2, name: en.settings.serviceRuntimeTitle });
      await waitFor(() => expect(document.activeElement).toBe(heading));

      await user.keyboard('{Escape}');
      await waitFor(() => expect(document.activeElement).toBe(link));
    } finally {
      Element.prototype.scrollIntoView = originalScrollIntoView;
    }
  });
});
