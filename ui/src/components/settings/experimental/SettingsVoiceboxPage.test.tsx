/* @vitest-environment jsdom */

// Settings › Experimental › Voice hardware (ui/design settings/cores3/*): Owner-only, opening the
// page only reads status, every transition is an explicit press, no polling, no device identity
// from the browser, wrong codes fail in place, Unpair is conditional on the binding shown.
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { createInstance } from 'i18next';
import { I18nextProvider } from 'react-i18next';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { InstanceAuthorizationContext, type InstanceAuthorizationValue } from '@/context/InstanceAuthorizationContext';
import { DENIED_INSTANCE_CAPABILITIES } from '@/lib/sessionInfo';
import { capabilitiesFor } from '@/lib/testing/instanceRoleCapabilities';
import en from '@/i18n/en.json';
import zh from '@/i18n/zh.json';
import { SettingsExperimentalPage } from './SettingsExperimentalPages';
import { SettingsVoiceboxPage } from './SettingsVoiceboxPage';

const { apiFetch } = vi.hoisted(() => ({ apiFetch: vi.fn() }));
vi.mock('@/lib/apiFetch', () => ({ apiFetch }));
vi.mock('@/context/ToastContext', () => ({ useToast: () => ({ showToast: vi.fn() }) }));
vi.mock('@/lib/utils', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/lib/utils')>(),
  copyTextToClipboard: vi.fn(async () => true),
}));

const BASE = '/api/settings/experimental/voicebox';
const bots = [{ id: 'main', name: 'Vibey' }, { id: 'helper', name: 'Helper' }];
const OTA = `https://192.168.50.7:8766/device/v2#${'A'.repeat(43)}`;
const installed = (overrides: Record<string, unknown> = {}) => ({
  ok: true, installed: true, state_unavailable: false, running: false, paired: false, binding: null,
  ota_address: null, can_unpair: true, bots, ...overrides,
});
const binding = { binding_id: 'b'.repeat(32), device_id: '02:00:00:00:00:01', bot: 'main', confirmed: false };
const answer = (body: unknown, code = 200) => new Response(JSON.stringify(body), { status: code });

async function renderPage(role: InstanceAuthorizationValue['instanceRole'], lng = 'en', path = '/settings/experimental/voicebox') {
  const i18n = createInstance();
  await i18n.init({ lng, resources: { en: { translation: en }, zh: { translation: zh } }, interpolation: { escapeValue: false } });
  const auth: InstanceAuthorizationValue = {
    remote: true,
    instanceKind: 'organization',
    instanceRole: role,
    capabilities: role ? capabilitiesFor(role) : DENIED_INSTANCE_CAPABILITIES,
  };
  return render(
    <I18nextProvider i18n={i18n}>
      <InstanceAuthorizationContext.Provider value={auth}>
        <MemoryRouter initialEntries={[path]}>
          <Routes>
            <Route path="/settings/general" element={<div data-testid="general-settings">General</div>} />
            <Route path="/settings/experimental" element={<SettingsExperimentalPage />} />
            <Route path="/settings/experimental/voicebox" element={<SettingsVoiceboxPage />} />
          </Routes>
        </MemoryRouter>
      </InstanceAuthorizationContext.Provider>
    </I18nextProvider>,
  );
}

function routeApi(handlers: Record<string, (init?: RequestInit) => Response>) {
  apiFetch.mockImplementation(async (path: string, init?: RequestInit) => {
    const key = `${init?.method ?? 'GET'} ${path}`;
    const handler = handlers[key];
    if (handler) return handler(init);
    if (path === '/api/settings/experimental/source-filter') return answer({ ok: true, enabled: false, dir: '', hooks: {} });
    if (path === '/api/settings/experimental/bot-replies') return answer({ enabled: false });
    return answer({ ok: false, error: 'unexpected' }, 500);
  });
}

const digitsOf = () => [1, 2, 3, 4, 5, 6]
  .map((n) => (screen.getByLabelText(`Digit ${n} of 6`) as HTMLInputElement).value).join('');
const calls = () => apiFetch.mock.calls.map(([path, init]) => `${(init as RequestInit | undefined)?.method ?? 'GET'} ${path}`);

afterEach(() => {
  cleanup();
  apiFetch.mockReset();
  vi.useRealTimers();
});

describe('voice hardware settings', () => {
  it('shows the row and the page to the Owner only; a direct URL obeys the same rule', async () => {
    routeApi({ [`GET ${BASE}`]: () => answer(installed()) });
    await renderPage('member', 'en', '/settings/experimental');
    await screen.findByText('Information cocoon');
    expect(screen.queryByText('Voice hardware')).toBeNull();
    cleanup();
    await renderPage('member');
    await screen.findByTestId('general-settings');  // Redirected out of Owner-only Experimental.
    expect(calls()).not.toContain(`GET ${BASE}`);
    cleanup();
    await renderPage('owner', 'en', '/settings/experimental');
    expect(await screen.findByText('Voice hardware')).toBeTruthy();
  });

  it('opening the page only reads status and never polls', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    routeApi({ [`GET ${BASE}`]: () => answer(installed()) });
    await renderPage('owner');
    await screen.findByText('No voice hardware is accepted by default. Turn on this computer’s connection point so yours can reach it.');
    await act(async () => { vi.advanceTimersByTime(60_000); });
    expect(calls().filter((call) => call.includes('voicebox'))).toEqual([`GET ${BASE}`]);
  });

  it('turns on, binds by code in place, and never sends a device identity', async () => {
    let state = installed();
    routeApi({
      [`GET ${BASE}`]: () => answer(state),
      [`POST ${BASE}/listener`]: () => { state = installed({ running: true, ota_address: OTA }); return answer(state); },
      [`POST ${BASE}/bind`]: (init) => {
        const body = JSON.parse(String(init?.body));
        expect(Object.keys(body).sort()).toEqual(['bot_id', 'code']);
        if (body.code !== '042137') return answer({ ok: false, error: 'wrong_or_expired' }, 422);
        state = installed({ running: true, paired: true, binding: { ...binding, bot: body.bot_id }, ota_address: OTA });
        return answer(state);
      },
    });
    await renderPage('owner');
    fireEvent.click(await screen.findByRole('button', { name: 'Turn on' }));
    const first = await screen.findByLabelText('Digit 1 of 6');
    fireEvent.click(screen.getByText('No digits on the screen?'));
    expect(screen.getByText(OTA)).toBeTruthy();  // The full address, copyable, never truncated.
    fireEvent.paste(first, { clipboardData: { getData: () => '000000' } });
    fireEvent.click(screen.getByRole('button', { name: 'Bind' }));
    expect(await screen.findByText('That code is wrong or has expired. Whatever the voice hardware shows now is the one that counts.')).toBeTruthy();
    expect((screen.getByLabelText('Digit 6 of 6') as HTMLInputElement).value).toBe('0');  // Digits stay.
    // Correcting one filled box replaces that digit only.
    fireEvent.change(screen.getByLabelText('Digit 3 of 6'), { target: { value: '05' } });
    expect(digitsOf()).toBe('005000');
    fireEvent.change(screen.getByLabelText('Digit 6 of 6'), { target: { value: '09' } });
    expect(digitsOf()).toBe('005009');
    fireEvent.paste(first, { clipboardData: { getData: () => '042137' } });
    expect(digitsOf()).toBe('042137');
    fireEvent.change(screen.getByLabelText('Who answers'), { target: { value: 'helper' } });
    fireEvent.click(screen.getByRole('button', { name: 'Bind' }));
    expect(await screen.findByText('Paired device')).toBeTruthy();
    expect(screen.getByText('02:00:00:00:00:01')).toBeTruthy();
    expect(screen.queryByText('042137')).toBeNull();
  });

  it('unpairs only the binding the dialog was opened for, and changes nothing on cancel', async () => {
    let state = installed({ running: false, paired: true, binding });
    routeApi({
      [`GET ${BASE}`]: () => answer(state),
      [`DELETE ${BASE}/pairing`]: (init) => {
        expect(JSON.parse(String(init?.body))).toEqual({ binding_id: binding.binding_id });
        state = installed();
        return answer(state);
      },
    });
    await renderPage('owner');
    fireEvent.click(await screen.findByRole('button', { name: 'Unpair' }));
    expect(await screen.findByText('Unpairing disconnects this voice hardware immediately.')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Keep it' }));
    await waitFor(() => expect(calls()).not.toContain(`DELETE ${BASE}/pairing`));
    fireEvent.click(screen.getByRole('button', { name: 'Unpair' }));
    const dialogButtons = await screen.findAllByRole('button', { name: 'Unpair' });
    fireEvent.click(dialogButtons[dialogButtons.length - 1]);
    expect(await screen.findByText('Pair a device')).toBeTruthy();
  });

  it('disables who-answers while running and shows the reason', async () => {
    routeApi({ [`GET ${BASE}`]: () => answer(installed({ running: true, paired: true, binding, ota_address: OTA })) });
    await renderPage('owner');
    expect(((await screen.findByLabelText('Who answers')) as HTMLSelectElement).disabled).toBe(true);
    expect(screen.getByText('Stop it first to change this.')).toBeTruthy();
  });

  it.each([['missing', 'Install voice hardware support on this computer'], ['outdated', 'Update voice hardware support on this computer']])(
    'treats a %s plugin as a normal state with a guide', async (reason, title) => {
      routeApi({ [`GET ${BASE}`]: () => answer({ ok: true, installed: false, reason, bots }) });
      await renderPage('owner');
      expect(await screen.findByText(title)).toBeTruthy();
      fireEvent.click(screen.getByRole('button', { name: 'Installed — check again' }));
      await waitFor(() => expect(calls().filter((call) => call === `GET ${BASE}`)).toHaveLength(2));
    },
  );

  it('offers Reset pairing only for an unavailable state, behind a confirmation', async () => {
    let state = installed({ state_unavailable: true });
    routeApi({
      [`GET ${BASE}`]: () => answer(state),
      [`POST ${BASE}/reset`]: (init) => {
        expect(JSON.parse(String(init?.body))).toEqual({ confirm: 'reset' });
        state = installed();
        return answer(state);
      },
    });
    await renderPage('owner');
    fireEvent.click(await screen.findByRole('button', { name: 'Reset pairing' }));
    expect(calls()).not.toContain(`POST ${BASE}/reset`);
    const buttons = await screen.findAllByRole('button', { name: 'Reset pairing' });
    fireEvent.click(buttons[buttons.length - 1]);
    expect(await screen.findByText('Pair a device')).toBeTruthy();
    cleanup();
    routeApi({ [`GET ${BASE}`]: () => answer(installed()) });
    await renderPage('owner');
    await screen.findByText('Pair a device');
    expect(screen.queryByRole('button', { name: 'Reset pairing' })).toBeNull();
  });

  it('uses the voice hardware wording in Chinese', async () => {
    routeApi({ [`GET ${BASE}`]: () => answer(installed({ running: true, ota_address: OTA })) });
    await renderPage('owner', 'zh');
    expect(await screen.findByText('语音硬件设备')).toBeTruthy();
    expect(screen.getByText('语音硬件联网之后，屏幕上会显示六位数字，输进来就绑上了。')).toBeTruthy();
    expect(document.body.textContent).not.toContain('板子');
  });
});
