/** @vitest-environment jsdom */
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { createInstance } from 'i18next';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import en from '../../i18n/en.json';
import { hasMacShowAppEntry } from '../../lib/macShowApp';
import { ShowPageMacAppEntry } from './ShowPageMacAppEntry';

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
  const invoke = vi.fn().mockResolvedValue({ installed: true });
  Object.assign(window, { __AVIBE_DESKTOP_SHOW_ENTRY__: 1, __TAURI_INTERNALS__: { invoke } });
  const i18n = createInstance();
  await i18n.use(initReactI18next).init({ lng: 'en', resources: { en: { translation: en } } });
  render(<I18nextProvider i18n={i18n}><ShowPageMacAppEntry sessionId="private-show" /></I18nextProvider>);
  fireEvent.click(screen.getByRole('button', { name: 'Install as App' }));
  await screen.findByRole('button', { name: 'Show in Finder' });
  expect(invoke).toHaveBeenLastCalledWith('desktop_show_install', {
    request: { sessionId: 'private-show', reveal: false },
  });
  fireEvent.click(screen.getByRole('button', { name: 'Show in Finder' }));
  await waitFor(() => expect(invoke).toHaveBeenLastCalledWith('desktop_show_install', {
    request: { sessionId: 'private-show', reveal: true },
  }));
});

it('keeps a failed native install retryable without claiming success', async () => {
  const invoke = vi.fn().mockRejectedValue(new Error('entry_instance_mismatch'));
  Object.assign(window, { __AVIBE_DESKTOP_SHOW_ENTRY__: 1, __TAURI_INTERNALS__: { invoke } });
  const i18n = createInstance();
  await i18n.use(initReactI18next).init({ lng: 'en', resources: { en: { translation: en } } });
  render(<I18nextProvider i18n={i18n}><ShowPageMacAppEntry sessionId="s" /></I18nextProvider>);
  fireEvent.click(screen.getByRole('button', { name: 'Install as App' }));
  await screen.findByRole('alert');
  expect(screen.getByRole('button', { name: 'Install as App' }).hasAttribute('disabled')).toBe(false);
  expect(screen.queryByText('Installed')).toBeNull();
});
