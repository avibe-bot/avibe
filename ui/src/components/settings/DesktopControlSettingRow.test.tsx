/* @vitest-environment jsdom */

import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { createInstance } from 'i18next';
import { I18nextProvider } from 'react-i18next';
import { afterEach, expect, it, vi } from 'vitest';

import en from '@/i18n/en.json';
import zh from '@/i18n/zh.json';
import { DesktopControlSettingRow } from './DesktopControlSettingRow';

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock('@/lib/apiFetch', () => ({ apiFetch }));

const answer = (body: unknown, code = 200) => new Response(JSON.stringify(body), { status: code });

async function page(lng: string) {
  const i18n = createInstance();
  await i18n.init({ lng, resources: { en: { translation: en }, zh: { translation: zh } } });
  return render(<I18nextProvider i18n={i18n}><DesktopControlSettingRow /></I18nextProvider>);
}

afterEach(() => {
  cleanup();
  apiFetch.mockReset();
});

it('enables directly and explains that screenshots go to the model provider', async () => {
  apiFetch.mockImplementation(async (path: string, init?: RequestInit) => {
    if (path === '/api/settings/computer-use/full-desktop' && !init?.method) {
      return answer({ supported: true, available: true, enabled: false });
    }
    if (path === '/api/settings/computer-use/full-desktop' && init?.method === 'PUT') {
      return answer({ supported: true, available: true, enabled: true });
    }
    return answer({ enabled: false, supported: false });
  });

  await page('en');
  const toggle = await screen.findByRole('switch', { name: 'Allow full desktop control' });
  expect(screen.getByText(/can see and control the whole desktop/)).toBeTruthy();
  expect(screen.getByText(/Screenshots are sent to your model provider/)).toBeTruthy();
  fireEvent.click(toggle);
  expect(screen.queryByRole('dialog')).toBeNull();
  await waitFor(() => expect(apiFetch).toHaveBeenCalledWith(
    '/api/settings/computer-use/full-desktop',
    expect.objectContaining({ method: 'PUT', body: JSON.stringify({ enabled: true }) }),
  ));
});

it('shows a load failure when the desktop setting cannot be read', async () => {
  apiFetch.mockImplementation(async (path: string) => {
    if (path === '/api/settings/computer-use/full-desktop') return answer({}, 500);
    return answer({ enabled: false, supported: false });
  });

  await page('en');

  expect(await screen.findByText(/Could not read the desktop control setting/)).toBeTruthy();
});

it('shows a permission failure beside the switch once and disables the switch', async () => {
  apiFetch.mockImplementation(async (path: string, init?: RequestInit) => {
    if (path === '/api/settings/computer-use/full-desktop' && !init?.method) {
      return answer({ supported: true, available: true, enabled: false });
    }
    if (path === '/api/settings/computer-use/full-desktop' && init?.method === 'PUT') {
      return answer({ ok: false, code: 'desktop_control_unavailable', reason: 'screen_recording' }, 409);
    }
    return answer({ enabled: false, supported: false });
  });

  await page('en');
  fireEvent.click(await screen.findByRole('switch', { name: 'Allow full desktop control' }));
  expect((await screen.findByRole('alert')).textContent).toContain('Screen & System Audio Recording permission is missing.');
  expect(screen.getAllByText(/Screen & System Audio Recording permission is missing/)).toHaveLength(1);
  expect((screen.getByRole('switch') as HTMLButtonElement).disabled).toBe(true);
});

it('shows a rejected request beside the switch and leaves the previous value intact', async () => {
  apiFetch.mockImplementation(async (path: string, init?: RequestInit) => {
    if (path === '/api/settings/computer-use/full-desktop' && !init?.method) {
      return answer({ supported: true, available: true, enabled: false });
    }
    if (path === '/api/settings/computer-use/full-desktop' && init?.method === 'PUT') {
      return answer({ ok: false, code: 'invalid_payload' }, 400);
    }
    return answer({ enabled: false, supported: false });
  });

  await page('en');
  fireEvent.click(await screen.findByRole('switch', { name: 'Allow full desktop control' }));
  expect((await screen.findByRole('alert')).textContent).toContain('The full desktop control request was invalid.');
  const toggle = screen.getByRole('switch');
  expect(toggle.getAttribute('aria-checked')).toBe('false');
  expect((toggle as HTMLButtonElement).disabled).toBe(false);
});

it.each([
  ['code', 'not_owner'],
  ['error', 'instance_access_forbidden'],
])('explains an owner refusal using the server %s field', async (field, value) => {
  apiFetch.mockImplementation(async (path: string, init?: RequestInit) => {
    if (path === '/api/settings/computer-use/full-desktop' && !init?.method) {
      return answer({ supported: true, available: true, enabled: false });
    }
    if (path === '/api/settings/computer-use/full-desktop' && init?.method === 'PUT') {
      return answer({ ok: false, [field]: value }, 403);
    }
    return answer({ enabled: false, supported: false });
  });

  await page('en');
  fireEvent.click(await screen.findByRole('switch', { name: 'Allow full desktop control' }));
  expect((await screen.findByRole('alert')).textContent).toContain('signed in with their own account');
  expect((screen.getByRole('switch') as HTMLButtonElement).disabled).toBe(true);
});

it('keeps an enabled switch visible and explains missing screen recording permission', async () => {
  apiFetch.mockImplementation(async (path: string) => {
    if (path === '/api/settings/computer-use/full-desktop') {
      return answer({
        supported: true,
        available: false,
        enabled: true,
        reason: 'screen_recording',
      });
    }
    return answer({ enabled: false, supported: false });
  });

  await page('en');

  const toggle = await screen.findByRole('switch', { name: 'Allow full desktop control' });
  expect(toggle.getAttribute('aria-checked')).toBe('true');
  expect((toggle as HTMLButtonElement).disabled).toBe(false);
  expect(screen.getByText(/Screen & System Audio Recording permission is missing/)).toBeTruthy();
});

it('shows Avibe Desktop runtime unavailability and prevents enabling it', async () => {
  apiFetch.mockImplementation(async (path: string) => {
    if (path === '/api/settings/computer-use/full-desktop') {
      return answer({
        supported: true,
        available: false,
        enabled: false,
        reason: 'desktop_runtime_unavailable',
      });
    }
    return answer({ enabled: false, supported: false });
  });

  await page('en');

  const toggle = await screen.findByRole('switch', { name: 'Allow full desktop control' });
  expect((toggle as HTMLButtonElement).disabled).toBe(true);
  expect(screen.getByText(/Avibe Desktop is not running/)).toBeTruthy();
});

it.each([
  ['en', 'Avibe could not verify the Computer Use state on this computer.'],
  ['zh', 'Avibe 无法确认这台电脑上的电脑操作状态。'],
] as const)('explains in %s when the saved desktop setting cannot be verified', async (lng, expected) => {
  apiFetch.mockImplementation(async (path: string) => {
    if (path === '/api/settings/computer-use/full-desktop') {
      return answer({
        supported: true,
        available: true,
        enabled: null,
      });
    }
    return answer({ enabled: false, supported: false });
  });

  await page(lng);

  const toggle = await screen.findByRole('switch');
  expect((toggle as HTMLButtonElement).disabled).toBe(true);
  const status = screen.getByRole('status');
  expect(status.textContent).toBe(expected);
  expect(status.textContent).not.toContain('Mac');
});

it('re-reads on refreshKey change without unmounting and ignores a stale re-read after save starts', async () => {
  const i18n = createInstance();
  await i18n.init({ lng: 'en', resources: { en: { translation: en }, zh: { translation: zh } } });

  let resolveStaleRead!: (value: Response) => void;
  let resolveSave!: (value: Response) => void;
  let getCount = 0;

  apiFetch.mockImplementation((path: string, init?: RequestInit) => {
    if (path !== '/api/settings/computer-use/full-desktop') {
      return Promise.resolve(answer({ enabled: false, supported: false }));
    }
    if (init?.method === 'PUT') {
      return new Promise<Response>((resolve) => { resolveSave = resolve; });
    }
    getCount += 1;
    if (getCount === 1) {
      return Promise.resolve(answer({ supported: true, available: true, enabled: false, reason: null }));
    }
    return new Promise<Response>((resolve) => { resolveStaleRead = resolve; });
  });

  const { rerender } = render(
    <I18nextProvider i18n={i18n}><DesktopControlSettingRow refreshKey="ready::true:0" /></I18nextProvider>,
  );

  const rowNode = await screen.findByTestId('computer-use-full-desktop');
  const toggle = screen.getByRole('switch', { name: 'Allow full desktop control' });
  expect(toggle.getAttribute('aria-checked')).toBe('false');

  // Trigger a background re-read that stays in flight while the user clicks save.
  rerender(
    <I18nextProvider i18n={i18n}><DesktopControlSettingRow refreshKey="ready::true:1" /></I18nextProvider>,
  );
  await waitFor(() => expect(getCount).toBe(2));
  expect(screen.getByTestId('computer-use-full-desktop')).toBe(rowNode);

  // User enables full desktop control while the earlier GET is still unresolved.
  fireEvent.click(toggle);
  await waitFor(() => expect(resolveSave).toBeDefined());

  // Resolve the save first, then resolve the stale GET with old enabled: false (simulating a transport ignoring AbortSignal).
  resolveSave(answer({ supported: true, available: true, enabled: true, reason: null }));
  await waitFor(() => expect(toggle.getAttribute('aria-checked')).toBe('true'));

  resolveStaleRead(answer({ supported: true, available: true, enabled: false, reason: null }));
  await Promise.resolve();
  await Promise.resolve();

  expect(toggle.getAttribute('aria-checked')).toBe('true');
  expect(screen.getByTestId('computer-use-full-desktop')).toBe(rowNode);
});
