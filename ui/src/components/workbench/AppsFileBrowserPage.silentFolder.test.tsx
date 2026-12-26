/* @vitest-environment jsdom */

import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { createInstance } from 'i18next';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import en from '../../i18n/en.json';

const mocks = vi.hoisted(() => ({
  listDir: vi.fn(),
  systemFavorites: vi.fn(),
  deletePath: vi.fn(),
}));

vi.mock('@/apps/useAppLaunch', () => ({ useAppLaunch: () => vi.fn() }));
vi.mock('@/context/WorkbenchProjectsContext', () => ({
  useWorkbenchProjectsTree: () => ({ projects: [{ id: 'p1', display_name: 'Docs', folder_path: '/Users/demo/Documents', last_active_at: null }] }),
}));
vi.mock('@/context/StandaloneAppTabContext', () => ({ useStandaloneAppTab: () => false }));
vi.mock('@/lib/useIsDesktop', () => ({ isDesktopViewport: () => true, useIsDesktop: () => true }));
vi.mock('@/lib/filesApi', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/filesApi')>()),
  listDir: (...args: unknown[]) => mocks.listDir(...args),
  systemFavorites: () => mocks.systemFavorites(),
  deletePath: (...args: unknown[]) => mocks.deletePath(...args),
}));

import { FilesApiError } from '@/lib/filesApi';
import { AppsFileBrowserPage } from './AppsFileBrowserPage';

const i18n = createInstance();
void i18n.use(initReactI18next).init({
  lng: 'en',
  fallbackLng: false,
  resources: { en: { translation: en } },
  interpolation: { escapeValue: false },
});

beforeEach(() => {
  vi.clearAllMocks();
  Object.defineProperty(window, 'matchMedia', {
    configurable: true,
    value: vi.fn().mockReturnValue({ matches: false, addEventListener: vi.fn(), removeEventListener: vi.fn() }),
  });
  mocks.systemFavorites.mockResolvedValue([{ key: 'home', path: '/Users/demo' }]);
});

afterEach(() => cleanup());

describe('AppsFileBrowserPage silent-folder partial batch handling', () => {
  it('keeps the outcome_unknown warning when the post-delete refresh listing fails with folder_silent', async () => {
    let rejectRefresh: ((err: unknown) => void) | null = null;
    mocks.listDir
      .mockResolvedValueOnce({
        ok: true,
        path: '/Users/demo/Documents',
        parent: '/Users/demo',
        entries: [
          { name: 'a.txt', kind: 'file', size: 10, mtime: 100, ext: 'txt' },
          { name: 'b.txt', kind: 'file', size: 20, mtime: 100, ext: 'txt' },
        ],
      })
      .mockImplementationOnce(
        () => new Promise((_resolve, reject) => { rejectRefresh = reject; }),
      );

    mocks.deletePath
      .mockResolvedValueOnce({ ok: true, undo_token: null, undo_expires_seconds: null })
      .mockRejectedValueOnce(new FilesApiError('outcome_unknown', 'server fallback', true));

    render(
      <I18nextProvider i18n={i18n}>
        <MemoryRouter initialEntries={['/apps/files?path=%2FUsers%2Fdemo%2FDocuments']}>
          <AppsFileBrowserPage />
        </MemoryRouter>
      </I18nextProvider>,
    );

    const rowA = (await screen.findByText('a.txt')).closest('button')!;
    const rowB = (await screen.findByText('b.txt')).closest('button')!;

    // Select both rows, open Delete confirmation, and confirm.
    fireEvent.click(rowA);
    fireEvent.click(rowB, { metaKey: true });
    fireEvent.click(screen.getByRole('button', { name: i18n.t('apps.fileBrowser.delete') }));
    const confirmButtons = await screen.findAllByRole('button', { name: i18n.t('apps.fileBrowser.delete') });
    fireEvent.click(confirmButtons[confirmButtons.length - 1]);

    const expectedUncertain =
      "b.txt: It isn't certain whether this went through: the folder stopped answering. Reload and check before you do it again. Check your Mac's screen: macOS may be waiting for an answer.";
    expect(await screen.findByText(expectedUncertain)).toBeTruthy();
    await waitFor(() => expect(rejectRefresh).not.toBeNull());

    // The refresh listing fails ~3s later with folder_silent: it must not overwrite the uncertain sentence.
    await act(async () => {
      rejectRefresh?.(new FilesApiError('folder_silent', "Avibe can't read this folder right now.", true));
      await Promise.resolve();
    });

    expect(screen.getByText(expectedUncertain)).toBeTruthy();
    expect(screen.queryByText(/Avibe can't read this folder right now\./)).toBeNull();
  });
});
