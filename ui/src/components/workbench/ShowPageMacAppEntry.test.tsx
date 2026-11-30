/** @vitest-environment jsdom */
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { createInstance } from 'i18next';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { afterEach, expect, it, vi } from 'vitest';
import en from '../../i18n/en.json';
import { hasMacShowAppEntry, MacShowAppActionsContext } from '../../lib/macShowApp';
import { ShowPageMacAppEntry } from './ShowPageMacAppEntry';

const i18n = createInstance();
void i18n.use(initReactI18next).init({
  lng: 'en', resources: { en: { translation: en } }, interpolation: { escapeValue: false },
});
afterEach(() => {
  cleanup();
  delete (window as unknown as Record<string, unknown>).__AVIBE_DESKTOP_SHOW_ENTRY__;
  delete (window as unknown as Record<string, unknown>).__TAURI_INTERNALS__;
});

it('offers installation only when the native receiver advertises it', () => {
  expect(hasMacShowAppEntry()).toBe(false);
  Object.assign(window, { __TAURI_INTERNALS__: { invoke: vi.fn() } });
  expect(hasMacShowAppEntry()).toBe(false);
  Object.assign(window, { __AVIBE_DESKTOP_SHOW_ENTRY__: 1 });
  expect(hasMacShowAppEntry()).toBe(true);
});

it('sends only a Show identifier and reveals the installed entry on the next explicit action', async () => {
  const invoke = vi.fn(async (command: string) => ({ installed: command === 'desktop_show_install' }));
  Object.assign(window, { __AVIBE_DESKTOP_SHOW_ENTRY__: 1, __TAURI_INTERNALS__: { invoke } });
  render(<I18nextProvider i18n={i18n}><ShowPageMacAppEntry sessionId="private-show" /></I18nextProvider>);
  fireEvent.click(await screen.findByRole('button', { name: 'Install as App' }));
  await screen.findByRole('button', { name: 'Show in Finder' });
  expect(invoke).toHaveBeenCalledWith('desktop_show_status', { request: { sessionId: 'private-show' } });
  expect(invoke).toHaveBeenLastCalledWith('desktop_show_install', {
    request: { sessionId: 'private-show', reveal: false },
  });
  fireEvent.click(screen.getByRole('button', { name: 'Show in Finder' }));
  await waitFor(() => expect(invoke).toHaveBeenLastCalledWith('desktop_show_install', {
    request: { sessionId: 'private-show', reveal: true },
  }));
});

it('keeps a failed native install retryable without claiming success', async () => {
  const invoke = vi.fn(async (command: string) => {
    if (command === 'desktop_show_status') return { installed: false };
    throw new Error('entry_instance_mismatch');
  });
  Object.assign(window, { __AVIBE_DESKTOP_SHOW_ENTRY__: 1, __TAURI_INTERNALS__: { invoke } });
  render(<I18nextProvider i18n={i18n}><ShowPageMacAppEntry sessionId="s" /></I18nextProvider>);
  fireEvent.click(await screen.findByRole('button', { name: 'Install as App' }));
  await screen.findByRole('alert');
  expect(screen.getByRole('button', { name: 'Install as App' }).hasAttribute('disabled')).toBe(false);
  expect(screen.queryByText('Installed')).toBeNull();
});

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>(done => { resolve = done; });
  return { promise, resolve };
}

it('keeps a read failure distinct from missing, and retries only the read', async () => {
  const status = vi.fn().mockRejectedValueOnce(new Error('entry_invalid')).mockResolvedValueOnce(false);
  const install = vi.fn().mockResolvedValue(undefined);
  render(<I18nextProvider i18n={i18n}>
    <MacShowAppActionsContext.Provider value={{ supported: true, status, install }}>
      <ShowPageMacAppEntry sessionId="show-a" />
    </MacShowAppActionsContext.Provider>
  </I18nextProvider>);
  await screen.findByRole('alert');
  expect(screen.queryByRole('button', { name: 'Install as App' })).toBeNull();
  expect(screen.queryByText('Installed')).toBeNull();
  fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
  await screen.findByRole('button', { name: 'Install as App' });
  expect(status).toHaveBeenCalledTimes(2);
  expect(install).not.toHaveBeenCalled();
});

it.each(['show', 'instance'])('ignores an old %s query even after the new target installs', async (change) => {
  const oldRead = deferred<boolean>();
  const status = vi.fn().mockImplementationOnce(() => oldRead.promise).mockResolvedValue(false);
  const install = vi.fn().mockResolvedValue(undefined);
  const actions = { supported: true, status, install };
  const content = (session: string, instance: string) => <I18nextProvider i18n={i18n}>
    <MacShowAppActionsContext.Provider value={actions}>
      <ShowPageMacAppEntry key={JSON.stringify([session, instance])} sessionId={session} />
    </MacShowAppActionsContext.Provider>
  </I18nextProvider>;
  const view = render(content('show-a', 'instance-a'));
  expect((screen.getByRole('button') as HTMLButtonElement).disabled).toBe(true);
  view.rerender(content(change === 'show' ? 'show-b' : 'show-a', 'instance-b'));
  fireEvent.click(await screen.findByRole('button', { name: 'Install as App' }));
  await screen.findByText('Installed');
  await act(async () => { oldRead.resolve(false); });
  expect(screen.getByText('Installed')).toBeTruthy();
  expect(screen.getByRole('button', { name: 'Show in Finder' })).toBeTruthy();
  expect(install).toHaveBeenCalledTimes(1);
});

it('does not project a late installation completion onto another target', async () => {
  const oldInstall = deferred<void>();
  const actions = { supported: true, status: vi.fn().mockResolvedValue(false),
    install: vi.fn(() => oldInstall.promise) };
  const content = (session: string) => <I18nextProvider i18n={i18n}>
    <MacShowAppActionsContext.Provider value={actions}>
      <ShowPageMacAppEntry sessionId={session} />
    </MacShowAppActionsContext.Provider>
  </I18nextProvider>;
  const view = render(content('show-a'));
  fireEvent.click(await screen.findByRole('button', { name: 'Install as App' }));
  view.rerender(content('show-b'));
  await screen.findByRole('button', { name: 'Install as App' });
  await act(async () => { oldInstall.resolve(); });
  expect(screen.queryByText('Installed')).toBeNull();
  expect(screen.getByRole('button', { name: 'Install as App' })).toBeTruthy();
});
