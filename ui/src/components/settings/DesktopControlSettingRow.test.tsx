/* @vitest-environment jsdom */

import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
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

it('confirms before enabling full desktop control and explains all-display screenshots', async () => {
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
  expect(screen.getByText(/content across all your displays/)).toBeTruthy();
  expect(screen.queryByText(/Experimental:.*all your displays/)).toBeNull();

  fireEvent.click(toggle);
  const dialog = await screen.findByRole('dialog');
  expect(within(dialog).getByRole('heading', { name: 'Allow Agent to control the entire desktop?' })).toBeTruthy();
  const disclosure = within(dialog).getByText(/screenshots are sent to your model provider/);
  expect(disclosure.textContent).toContain('including when you are away from the computer');
  expect(disclosure.textContent).toContain('Screen & System Audio Recording');
  expect(disclosure.textContent).not.toContain('dragging');
  expect(apiFetch.mock.calls.some(([path, init]) =>
    path === '/api/settings/computer-use/full-desktop' && (init as RequestInit | undefined)?.method === 'PUT',
  )).toBe(false);

  fireEvent.click(within(dialog).getByRole('button', { name: 'Enable' }));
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

it('shows an enable failure inside the confirmation dialog', async () => {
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
  const dialog = await screen.findByRole('dialog');
  fireEvent.click(within(dialog).getByRole('button', { name: 'Enable' }));

  await waitFor(() => expect(within(dialog).getByRole('alert').textContent).toContain(
    'Screen Recording permission is missing.',
  ));
  expect(screen.getAllByText(/Screen Recording permission is missing/)).toHaveLength(1);
  expect((within(dialog).getByRole('button', { name: 'Enable' }) as HTMLButtonElement).disabled).toBe(true);
  expect(screen.getByRole('dialog')).toBeTruthy();
  fireEvent.click(within(dialog).getByRole('button', { name: 'Cancel' }));
  const toggle = await screen.findByRole('switch', { name: 'Allow full desktop control' }) as HTMLButtonElement;
  expect(toggle.disabled).toBe(true);
  const row = toggle.closest('[data-testid="computer-use-full-desktop"]') as HTMLElement;
  expect(within(row).getByRole('status').textContent).toContain(
    'Screen Recording permission is missing.',
  );
});

it('shows a rejected desktop control request once and clears it on reopen', async () => {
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
  const dialog = await screen.findByRole('dialog');
  fireEvent.click(within(dialog).getByRole('button', { name: 'Enable' }));

  await waitFor(() => expect(within(dialog).getByRole('alert').textContent).toContain(
    'The full desktop control request was invalid.',
  ));
  expect(screen.getAllByText(/The full desktop control request was invalid/)).toHaveLength(1);
  fireEvent.click(within(dialog).getByRole('button', { name: 'Cancel' }));
  const toggle = await screen.findByRole('switch', { name: 'Allow full desktop control' });
  expect(screen.queryByText(/The full desktop control request was invalid/)).toBeNull();
  fireEvent.click(toggle);
  expect(within(await screen.findByRole('dialog')).queryByRole('alert')).toBeNull();
  expect(apiFetch.mock.calls.filter(([path, init]) =>
    path === '/api/settings/computer-use/full-desktop' && (init as RequestInit | undefined)?.method === 'PUT',
  )).toHaveLength(1);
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
  const dialog = await screen.findByRole('dialog');
  fireEvent.click(within(dialog).getByRole('button', { name: 'Enable' }));

  await waitFor(() => expect(within(dialog).getByRole('alert').textContent).toContain(
    'Only the instance owner can change full desktop control.',
  ));
  fireEvent.click(within(dialog).getByRole('button', { name: 'Cancel' }));
  expect((await screen.findByRole('switch', { name: 'Allow full desktop control' }) as HTMLButtonElement).disabled).toBe(true);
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
  expect(screen.getByText(/Screen Recording permission is missing/)).toBeTruthy();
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

it('explains when the saved desktop setting cannot be verified', async () => {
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

  await page('en');

  const toggle = await screen.findByRole('switch', { name: 'Allow full desktop control' });
  expect((toggle as HTMLButtonElement).disabled).toBe(true);
  expect(screen.getByText(/could not verify the Computer Use state/)).toBeTruthy();
});
