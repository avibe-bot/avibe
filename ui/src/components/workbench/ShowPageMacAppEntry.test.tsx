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
  render(<I18nextProvider i18n={i18n}><ShowPageMacAppEntry open sessionId="private-show" /></I18nextProvider>);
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
  render(<I18nextProvider i18n={i18n}><ShowPageMacAppEntry open sessionId="s" /></I18nextProvider>);
  fireEvent.click(await screen.findByRole('button', { name: 'Install as App' }));
  await screen.findByRole('alert');
  expect(screen.getByRole('button', { name: 'Install as App' }).hasAttribute('disabled')).toBe(false);
  expect(screen.queryByText('Installed')).toBeNull();
});

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason: Error) => void;
  const promise = new Promise<T>((done, fail) => { resolve = done; reject = fail; });
  return { promise, resolve, reject };
}

it('keeps a read failure distinct from missing, and retries only the read', async () => {
  const status = vi.fn().mockRejectedValueOnce(new Error('entry_invalid')).mockResolvedValueOnce(false);
  const install = vi.fn().mockResolvedValue(undefined);
  render(<I18nextProvider i18n={i18n}>
    <MacShowAppActionsContext.Provider value={{ supported: true, status, install }}>
      <ShowPageMacAppEntry open sessionId="show-a" />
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
      <ShowPageMacAppEntry open key={JSON.stringify([session, instance])} sessionId={session} />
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

it.each([
  ['show', 'success'], ['show', 'failure'], ['instance', 'success'], ['instance', 'failure'],
] as const)('does not project a late installation %s/%s onto another target key', async (change, result) => {
  const oldInstall = deferred<void>();
  const actions = { supported: true, status: vi.fn().mockResolvedValue(false),
    install: vi.fn(() => oldInstall.promise) };
  const content = (session: string, instance: string) => <I18nextProvider i18n={i18n}>
    <MacShowAppActionsContext.Provider value={actions}>
      <ShowPageMacAppEntry open key={JSON.stringify([session, instance])} sessionId={session} />
    </MacShowAppActionsContext.Provider>
  </I18nextProvider>;
  const view = render(content('show-a', 'instance-a'));
  fireEvent.click(await screen.findByRole('button', { name: 'Install as App' }));
  view.rerender(content(change === 'show' ? 'show-b' : 'show-a', 'instance-b'));
  await screen.findByRole('button', { name: 'Install as App' });
  await act(async () => {
    if (result === 'success') oldInstall.resolve();
    else oldInstall.reject(new Error('entry_install_failed'));
  });
  expect(screen.queryByText('Installed')).toBeNull();
  expect(screen.queryByRole('alert')).toBeNull();
  expect(screen.getByRole('button', { name: 'Install as App' })).toBeTruthy();
});

it.each(['success', 'failure'])('replaces an old operation error only with the reopened read %s', async (result) => {
  const read = deferred<boolean>();
  const actions = { supported: true,
    status: vi.fn().mockResolvedValueOnce(false).mockImplementationOnce(() => read.promise),
    install: vi.fn().mockRejectedValue(new Error('entry_install_failed')) };
  const content = (open: boolean) => <I18nextProvider i18n={i18n}>
    <MacShowAppActionsContext.Provider value={actions}>
      <ShowPageMacAppEntry sessionId="show-a" open={open} />
    </MacShowAppActionsContext.Provider>
  </I18nextProvider>;
  const view = render(content(true));
  fireEvent.click(await screen.findByRole('button', { name: 'Install as App' }));
  await screen.findByText(en.chat.showPage.macAppInstallFailed);
  view.rerender(content(false));
  view.rerender(content(true));
  expect(screen.queryByRole('alert')).toBeNull();
  await act(async () => {
    if (result === 'success') read.resolve(false);
    else read.reject(new Error('entry_status_unavailable'));
  });
  expect(screen.queryByText(en.chat.showPage.macAppInstallFailed)).toBeNull();
  if (result === 'success') {
    expect(screen.queryByRole('alert')).toBeNull();
    expect((screen.getByRole('button', { name: 'Install as App' }) as HTMLButtonElement).disabled).toBe(false);
  } else {
    expect(screen.getByRole('alert').textContent).toBe(en.chat.showPage.loadError);
    expect(screen.getByRole('button', { name: 'Retry' })).toBeTruthy();
  }
  expect(actions.install).toHaveBeenCalledTimes(1);
});

it('reads on visibility and each reopen while retaining the same component', async () => {
  let nativeInstalled = false;
  const status = vi.fn(async () => nativeInstalled);
  const install = vi.fn(async () => { nativeInstalled = true; });
  const actions = { supported: true, status, install };
  const content = (open: boolean) => <I18nextProvider i18n={i18n}>
    <MacShowAppActionsContext.Provider value={actions}>
      <ShowPageMacAppEntry sessionId="show-a" open={open} />
    </MacShowAppActionsContext.Provider>
  </I18nextProvider>;
  const view = render(content(false));
  expect(status).not.toHaveBeenCalled();
  view.rerender(content(true));
  fireEvent.click(await screen.findByRole('button', { name: 'Install as App' }));
  await screen.findByText('Installed');
  view.rerender(content(false));
  expect(status).toHaveBeenCalledTimes(1);
  view.rerender(content(true));
  await screen.findByRole('button', { name: 'Show in Finder' });
  expect(status).toHaveBeenCalledTimes(2);
  view.rerender(content(false));
  nativeInstalled = false;
  view.rerender(content(true));
  await screen.findByRole('button', { name: 'Install as App' });
  expect(screen.queryByText('Installed')).toBeNull();
  expect(status).toHaveBeenCalledTimes(3);
  expect(install).toHaveBeenCalledTimes(1);
});

it.each(['success', 'failure'])('ignores a closed panel read ending in %s after reopening', async (result) => {
  const oldRead = deferred<boolean>();
  const actions = { supported: true,
    status: vi.fn().mockImplementationOnce(() => oldRead.promise).mockResolvedValue(true),
    install: vi.fn() };
  const content = (open: boolean) => <I18nextProvider i18n={i18n}>
    <MacShowAppActionsContext.Provider value={actions}>
      <ShowPageMacAppEntry sessionId="show-a" open={open} />
    </MacShowAppActionsContext.Provider>
  </I18nextProvider>;
  const view = render(content(true));
  view.rerender(content(false));
  view.rerender(content(true));
  await screen.findByRole('button', { name: 'Show in Finder' });
  await act(async () => {
    if (result === 'success') oldRead.resolve(false);
    else oldRead.reject(new Error('entry_status_unavailable'));
  });
  expect(screen.getByText('Installed')).toBeTruthy();
  expect(screen.queryByRole('alert')).toBeNull();
  expect(actions.status).toHaveBeenCalledTimes(2);
  expect(actions.install).not.toHaveBeenCalled();
});

it.each([
  [false, 'success'], [false, 'failure'], [true, 'success'], [true, 'failure'],
] as const)('settles reveal=%s %s across reopen without replacing the new read or duplicating the operation',
  async (reveal, result) => {
    const pending = deferred<void>();
    const actions = { supported: true,
      status: vi.fn().mockResolvedValueOnce(reveal).mockResolvedValue(false),
      install: vi.fn(() => pending.promise) };
    const content = (open: boolean) => <I18nextProvider i18n={i18n}>
      <MacShowAppActionsContext.Provider value={actions}>
        <ShowPageMacAppEntry sessionId="show-a" open={open} />
      </MacShowAppActionsContext.Provider>
    </I18nextProvider>;
    const view = render(content(true));
    fireEvent.click(await screen.findByRole('button', { name: reveal ? 'Show in Finder' : 'Install as App' }));
    view.rerender(content(false));
    view.rerender(content(true));
    await waitFor(() => expect(screen.getByRole('button').textContent).toBe('Installing…'));
    expect((screen.getByRole('button') as HTMLButtonElement).disabled).toBe(true);
    fireEvent.click(screen.getByRole('button'));
    expect(actions.install).toHaveBeenCalledTimes(1);
    expect(actions.install).toHaveBeenCalledWith('show-a', reveal);
    await act(async () => {
      if (result === 'success') pending.resolve();
      else pending.reject(new Error('entry_install_failed'));
    });
    const button = await screen.findByRole('button', { name: 'Install as App' });
    expect((button as HTMLButtonElement).disabled).toBe(false);
    expect(screen.queryByText('Installed')).toBeNull();
    expect(screen.queryByRole('alert')).toBeNull();
    expect(actions.status).toHaveBeenCalledTimes(2);
  });

it('settles an operation while closed and reads its result on the next opening', async () => {
  const pending = deferred<void>();
  const actions = { supported: true,
    status: vi.fn().mockResolvedValueOnce(false).mockResolvedValue(true),
    install: vi.fn(() => pending.promise) };
  const content = (open: boolean) => <I18nextProvider i18n={i18n}>
    <MacShowAppActionsContext.Provider value={actions}>
      <ShowPageMacAppEntry sessionId="show-a" open={open} />
    </MacShowAppActionsContext.Provider>
  </I18nextProvider>;
  const view = render(content(true));
  fireEvent.click(await screen.findByRole('button', { name: 'Install as App' }));
  view.rerender(content(false));
  await act(async () => { pending.resolve(); });
  view.rerender(content(true));
  const button = await screen.findByRole('button', { name: 'Show in Finder' });
  expect((button as HTMLButtonElement).disabled).toBe(false);
  expect(actions.install).toHaveBeenCalledTimes(1);
});
