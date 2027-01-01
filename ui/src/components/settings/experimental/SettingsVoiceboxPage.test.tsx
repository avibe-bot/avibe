/* @vitest-environment jsdom */

// Settings › Experimental › Voice hardware (ui/design settings/cores3/*): Owner-only, opening the
// page only reads status, every transition is an explicit press, no polling, no device identity
// from the browser, wrong codes fail in place, Unpair is conditional on the binding shown.
import { StrictMode } from 'react';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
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

async function renderPage(role: InstanceAuthorizationValue['instanceRole'], lng = 'en', path = '/settings/experimental/voicebox', strict = false) {
  const i18n = createInstance();
  await i18n.init({ lng, resources: { en: { translation: en }, zh: { translation: zh } }, interpolation: { escapeValue: false } });
  const auth: InstanceAuthorizationValue = {
    remote: true,
    instanceKind: 'organization',
    instanceRole: role,
    capabilities: role ? capabilitiesFor(role) : DENIED_INSTANCE_CAPABILITIES,
  };
  const page = (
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
    </I18nextProvider>
  );
  return render(strict ? <StrictMode>{page}</StrictMode> : page);
}

function routeApi(handlers: Record<string, (init?: RequestInit) => Response>) {
  apiFetch.mockImplementation(async (path: string, init?: RequestInit) => {
    const key = `${init?.method ?? 'GET'} ${path}`;
    const handler = handlers[key] ?? handlers[key.split('?')[0]];  // The model query reads the same status.
    if (handler) return handler(init);
    if (path === '/api/settings/experimental/source-filter') return answer({ ok: true, enabled: false, dir: '', hooks: {} });
    if (path === '/api/settings/experimental/restore-points') return answer({ enabled: false });
    if (path === '/api/settings/experimental/context-rewrite') return answer({ enabled: false });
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
    expect(screen.getByText('Restore points')).toBeTruthy();
    cleanup();
    await renderPage('member');
    await screen.findByTestId('general-settings');  // Redirected out of Owner-only Voice hardware.
    expect(calls()).not.toContain(`GET ${BASE}`);
    cleanup();
    await renderPage('owner', 'en', '/settings/experimental');
    expect(await screen.findByText('Voice hardware')).toBeTruthy();
  });

  it('opens the detail page from the whole row without changing feature or listener state', async () => {
    routeApi({ [`GET ${BASE}`]: () => answer(installed({ enabled: true })) });
    await renderPage('owner', 'en', '/settings/experimental');
    const row = await screen.findByRole('link', { name: /Voice hardware/ });
    expect(row.getAttribute('href')).toBe('/settings/experimental/voicebox');
    expect(row.className).toContain('min-h-16');
    expect(within(row).queryByRole('switch')).toBeNull();
    expect(within(row).queryByRole('button')).toBeNull();
    expect(within(row).queryByText('On')).toBeNull();

    fireEvent.click(row);
    await screen.findByRole('heading', { name: 'Voice hardware' });
    await waitFor(() => expect(calls().filter((call) => call.includes('voicebox'))).toEqual([
      `GET ${BASE}`,
      `GET ${BASE}`,
    ]));
    expect(calls().some((call) => call.startsWith('PUT ') || call.includes('/listener'))).toBe(false);
  });

  it('treats a paired device as On even when the stored feature flag is off', async () => {
    routeApi({ [`GET ${BASE}`]: () => answer(installed({ enabled: false, paired: true, binding })) });
    await renderPage('owner', 'en', '/settings/experimental');
    const row = await screen.findByRole('link', { name: /Voice hardware/ });
    const badge = within(row).getByText('On');
    expect(within(row).getAllByText('On')).toEqual([badge]);
    const copy = en.settings.experimental.voicebox;
    expect(screen.getByRole('link', { name: `${copy.title}On${copy.summary}`, exact: true })).toBe(row);
    expect(within(row).queryByRole('switch')).toBeNull();
    expect(calls().filter((call) => call.includes('voicebox'))).toEqual([`GET ${BASE}`]);
  });

  it('keeps loading, failure, and unsupported status guidance while the row stays navigable', async () => {
    let settleVoicebox: ((response: Response) => void) | undefined;
    apiFetch.mockImplementation(async (path: string) => {
      if (path === BASE) return new Promise<Response>((resolve) => { settleVoicebox = resolve; });
      if (path === '/api/settings/experimental/source-filter') return answer({ ok: true, enabled: false, dir: '', hooks: {} });
      if (path === '/api/settings/experimental/restore-points') return answer({ enabled: false });
      if (path === '/api/settings/experimental/context-rewrite') return answer({ enabled: false });
      return answer({ ok: false, error: 'unexpected' }, 500);
    });
    await renderPage('owner', 'en', '/settings/experimental');
    let row = await screen.findByRole('link', { name: /Voice hardware/ });
    expect(row.getAttribute('aria-busy')).toBe('true');
    expect(within(row).getByRole('status').textContent).toBe('Loading status…');
    settleVoicebox?.(answer(installed()));
    await waitFor(() => expect(row.getAttribute('aria-busy')).toBe('false'));

    cleanup();
    routeApi({ [`GET ${BASE}`]: () => answer({ ok: false, error: 'unavailable' }, 503) });
    await renderPage('owner', 'en', '/settings/experimental');
    row = await screen.findByRole('link', { name: /Voice hardware/ });
    expect(within(row).getByRole('alert').textContent).toBe('Couldn’t load status. Open voice hardware settings to try again.');

    cleanup();
    routeApi({
      [`GET ${BASE}`]: () => answer({
        ...installed(),
        installed: false,
        reason: null,
        plugin: { state: 'unsupported', source: null, version: null, download_size: null },
      }),
    });
    await renderPage('owner', 'en', '/settings/experimental');
    row = await screen.findByRole('link', { name: /Voice hardware/ });
    expect(within(row).getByText('Needs Avibe running on macOS or Linux. This computer runs Windows.')).toBeTruthy();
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
    // Whose word the device carries is said before Bind is pressed, and stays said once it is paired.
    const speaks = 'What is said to the device goes straight into this partner’s chat, and the partner acts on it. Whoever speaks near the device is taken for you.';
    expect(screen.getByText(speaks).compareDocumentPosition(screen.getByRole('button', { name: 'Bind' })) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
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
    expect(screen.getByText(speaks)).toBeTruthy();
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

  it('an unconfirmed start says so and re-reads the status, which shows the listener running', async () => {
    let state = installed();
    routeApi({
      [`GET ${BASE}`]: () => answer(state),
      // The Controller may have started it before the answer was lost; only status can tell.
      [`POST ${BASE}/listener`]: () => {
        state = installed({ running: true, ota_address: OTA });
        return answer({ ok: false, error: 'listener_unconfirmed' }, 504);
      },
    });
    await renderPage('owner');
    fireEvent.click(await screen.findByRole('button', { name: 'Turn on' }));
    expect(await screen.findByText(en.settings.experimental.voicebox.errors.listenerUnconfirmed)).toBeTruthy();
    expect(await screen.findByLabelText('Digit 1 of 6')).toBeTruthy();  // The re-read status is shown.
    expect(calls().filter((call) => call.includes('voicebox'))).toEqual([`GET ${BASE}`, `POST ${BASE}/listener`, `GET ${BASE}`]);
    expect(screen.getByText(en.settings.experimental.voicebox.errors.listenerUnconfirmed)).toBeTruthy();
  });

  it('takes no second press until the status is read again, so a late answer cannot cover a newer one', async () => {
    let reads = 0;
    let release!: () => void;
    const held = new Promise<Response>((resolve) => { release = () => resolve(answer(installed())); });
    routeApi({
      [`GET ${BASE}`]: () => (reads++ === 0 ? answer(installed()) : held as never),
      [`POST ${BASE}/listener`]: () => answer({ ok: false, error: 'listener_unconfirmed' }, 504),
    });
    await renderPage('owner');
    const turnOn = () => screen.getByRole('button', { name: 'Turn on' }) as HTMLButtonElement;
    await waitFor(() => expect(turnOn().disabled).toBe(false));
    fireEvent.click(turnOn());
    await screen.findByText(en.settings.experimental.voicebox.errors.listenerUnconfirmed);
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 20)); });
    expect([reads, turnOn().disabled]).toEqual([2, true]);
    release();
    await waitFor(() => expect(turnOn().disabled).toBe(false));
  });

  it.each([
    ['caller_unverified', 'callerUnverified'],
    ['listener_not_desired', 'listenerNotDesired'],
    ['listener_unverified', 'listenerUnverified'],
    ['listener_already_running', 'listenerAlreadyRunning'],
  ] as const)('names a %s start refusal and re-reads the status', async (code, key) => {
    routeApi({
      [`GET ${BASE}`]: () => answer(installed()),
      [`POST ${BASE}/listener`]: () => answer({ ok: false, error: code }, 409),
    });
    await renderPage('owner');
    fireEvent.click(await screen.findByRole('button', { name: 'Turn on' }));
    expect(await screen.findByText(en.settings.experimental.voicebox.errors[key])).toBeTruthy();
    await waitFor(() => expect(calls().filter((call) => call === `GET ${BASE}`)).toHaveLength(2));
  });

  it('disables who-answers while running and shows the reason', async () => {
    routeApi({ [`GET ${BASE}`]: () => answer(installed({ running: true, paired: true, binding, ota_address: OTA })) });
    await renderPage('owner');
    expect(((await screen.findByLabelText('Who answers')) as HTMLSelectElement).disabled).toBe(true);
    expect(screen.getByText('Stop it first to change this.')).toBeTruthy();
  });

  const MODELS = [{ id: 'm5stack-cores3', name: 'M5Stack CoreS3' }];
  const common = (overrides: Record<string, unknown> = {}) => ({
    ok: true, enabled: true, model: 'm5stack-cores3', models: MODELS, host_name: 'Studio Mac',
    plugin: { state: 'missing', source: 'shipped', version: null, download_size: null }, bots, ...overrides,
  });
  const notInstalled = (overrides: Record<string, unknown> = {}) => ({ installed: false, reason: null, ...common(overrides) });

  it.each([
    ['switched off', notInstalled({ enabled: false }), 'switch', 'Turn on voice hardware'],
    ['not installed', notInstalled(), 'button', 'Install'],
    ['not connected', { ...common(), ...installed() }, 'button', 'Turn on'],
    ['waiting for a code', { ...common(), ...installed({ running: true, ota_address: OTA }) }, 'button', 'Bind'],
    ['paired and stopped', { ...common(), ...installed({ paired: true, binding }) }, 'button', 'Turn on'],
    ['paired and on', { ...common(), ...installed({ running: true, paired: true, binding, ota_address: OTA }) }, 'button', 'Stop'],
  ])('says once, before the press, where recordings go: %s', async (_state, status, role, name) => {
    routeApi({ [`GET ${BASE}`]: () => answer(status) });
    await renderPage('owner');
    const press = await screen.findByRole(role, { name });
    const note = screen.getByText(/what you say to it is recorded and goes through avibe\.bot to a speech provider .* may include your Health data/);
    expect(note.compareDocumentPosition(press) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it('turns voice hardware on from the page, then offers the install', async () => {
    let state = notInstalled({ enabled: false });
    routeApi({
      [`GET ${BASE}`]: () => answer(state),
      [`PUT ${BASE}/enabled`]: (init) => {
        expect(JSON.parse(String(init?.body))).toEqual({ enabled: true });
        state = notInstalled();
        return answer(state);
      },
    });
    await renderPage('owner');
    expect((await screen.findByLabelText('Hardware model') as HTMLSelectElement).value).toBe('m5stack-cores3');
    expect(screen.queryByRole('button', { name: 'Install' })).toBeNull();
    fireEvent.click(screen.getByRole('switch', { name: 'Turn on voice hardware' }));
    expect(await screen.findByRole('button', { name: 'Install' })).toBeTruthy();
    expect(screen.getByText(/Studio Mac/)).toBeTruthy();
  });

  it('installs on this page with steps, then shows pairing', async () => {
    let state = notInstalled();
    let polls = 0;
    routeApi({
      [`GET ${BASE}`]: () => answer(state),
      [`POST ${BASE}/plugin`]: (init) => {
        expect(JSON.parse(String(init?.body))).toEqual({ action: 'install', model: 'm5stack-cores3' });
        return answer({ ok: true, job: { job_id: 'j1', status: 'running', step: 'verify', error: null } });
      },
      [`GET ${BASE}/plugin/j1`]: () => {
        polls += 1;
        if (polls < 2) return answer({ ok: true, job: { job_id: 'j1', status: 'running', step: 'enable', error: null } });
        state = { ...installed(), ...common({ plugin: { state: 'installed', source: 'shipped', version: '1.5.2', download_size: null } }), installed: true };
        return answer({ ok: true, job: { job_id: 'j1', status: 'succeeded', step: 'enable', error: null } });
      },
    });
    await renderPage('owner');
    fireEvent.click(await screen.findByRole('button', { name: 'Install' }));
    expect(await screen.findByRole('progressbar')).toBeTruthy();
    expect(screen.queryByText('Download the voice codec')).toBeNull();  // Shipped with Desktop: no download step.
    expect(await screen.findByText('Pair a device', {}, { timeout: 3000 })).toBeTruthy();
  });

  it('installs under StrictMode, which replays effect cleanup and setup', async () => {
    let state = notInstalled();
    routeApi({
      [`GET ${BASE}`]: () => answer(state),
      [`POST ${BASE}/plugin`]: () => answer({ ok: true, job: { job_id: 'j1', status: 'running', step: 'verify', error: null } }),
      [`GET ${BASE}/plugin/j1`]: () => {
        state = { ...installed(), ...common({ plugin: { state: 'installed', source: 'shipped', version: '1.5.2', download_size: null } }), installed: true };
        return answer({ ok: true, job: { job_id: 'j1', status: 'succeeded', step: 'enable', error: null } });
      },
    });
    await renderPage('owner', 'en', '/settings/experimental/voicebox', true);
    fireEvent.click(await screen.findByRole('button', { name: 'Install' }));
    expect(await screen.findByText('Pair a device', {}, { timeout: 3000 })).toBeTruthy();
  });

  it('says why an install failed and retries in place', async () => {
    let attempts = 0;
    routeApi({
      [`GET ${BASE}`]: () => answer(notInstalled({ plugin: { state: 'missing', source: 'download', version: null, download_size: 1_200_000 } })),
      [`POST ${BASE}/plugin`]: () => {
        attempts += 1;
        return answer({ ok: true, job: { job_id: `j${attempts}`, status: 'failed', step: 'download', error: 'offline' } });
      },
    });
    await renderPage('owner');
    expect(await screen.findByText(/About 1 MB from Avibe/)).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Install' }));
    expect(await screen.findByText(/can't reach Avibe's release server/)).toBeTruthy();
    expect(screen.getByText("The voice hardware plugin didn't install")).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    await waitFor(() => expect(attempts).toBe(2));
  });

  it('a failed progress check stops the spinner and offers the retry', async () => {
    let attempts = 0;
    routeApi({
      [`GET ${BASE}`]: () => answer(notInstalled()),
      [`POST ${BASE}/plugin`]: () => {
        attempts += 1;
        return answer({ ok: true, job: { job_id: `j${attempts}`, status: 'running', step: 'verify', error: null } });
      },
      [`GET ${BASE}/plugin/j1`]: () => answer({ ok: false, error: 'unexpected' }, 500),
    });
    await renderPage('owner');
    fireEvent.click(await screen.findByRole('button', { name: 'Install' }));
    expect(await screen.findByText("The voice hardware plugin didn't install", {}, { timeout: 3000 })).toBeTruthy();
    expect(screen.queryByRole('progressbar')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    await waitFor(() => expect(attempts).toBe(2));
  });

  it('offers no install where voice hardware cannot run', async () => {
    routeApi({ [`GET ${BASE}`]: () => answer(notInstalled({ plugin: { state: 'unsupported', source: null, version: null, download_size: null } })) });
    await renderPage('owner');
    expect(await screen.findByText("Voice hardware isn't available on this computer")).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Install' })).toBeNull();
  });

  it('names each paired device by its model', async () => {
    routeApi({ [`GET ${BASE}`]: () => answer({
      ...installed({ paired: true, binding: { ...binding, model: 'm5stack-cores3' } }), ...common(), installed: true,
    }) });
    await renderPage('owner');
    expect(await screen.findByText('M5Stack CoreS3', { selector: 'div' })).toBeTruthy();
  });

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

  it('wraps the paired OTA address and keeps its copy button on the same row at narrow widths', async () => {
    routeApi({ [`GET ${BASE}`]: () => answer(installed({ running: true, paired: true, binding, ota_address: OTA })) });
    await renderPage('owner', 'en');
    const address = await screen.findByText(OTA);
    const copyButton = screen.getByRole('button', { name: 'Copy OTA address' });
    expect(address.className).toMatch(/overflow-wrap:anywhere|break-all/);
    const row = address.closest('div.border-b');
    expect(row).toBeTruthy();
    expect(row?.contains(copyButton)).toBe(true);
    expect(row?.className).toContain('flex-row');
    expect(row?.className).not.toContain('flex-col');
  });
});
