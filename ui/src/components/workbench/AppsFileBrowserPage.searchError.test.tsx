/* @vitest-environment jsdom */

import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const mocks = vi.hoisted(() => ({
  listDir: vi.fn(),
  searchNames: vi.fn(),
  searchFiles: vi.fn(),
  systemFavorites: vi.fn(),
  resolveDirectoryPath: vi.fn(),
}));

const PROJECTS = [{ id: 'p1', display_name: 'Docs', folder_path: '/Users/demo/Documents', last_active_at: null }];

vi.mock('@/apps/useAppLaunch', () => ({ useAppLaunch: () => vi.fn() }));
vi.mock('@/context/WorkbenchProjectsContext', () => ({
  useWorkbenchProjectsTree: () => ({
    projects: PROJECTS,
    projectsError: null,
  }),
}));
vi.mock('@/context/StandaloneAppTabContext', () => ({ useStandaloneAppTab: () => false }));
vi.mock('@/lib/useIsDesktop', () => ({ isDesktopViewport: () => true, useIsDesktop: () => true }));
vi.mock('@/lib/filesApi', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/filesApi')>()),
  listDir: (...args: unknown[]) => mocks.listDir(...args),
  searchNames: (...args: unknown[]) => mocks.searchNames(...args),
  searchFiles: (...args: unknown[]) => mocks.searchFiles(...args),
  systemFavorites: () => mocks.systemFavorites(),
  resolveDirectoryPath: (...args: unknown[]) => mocks.resolveDirectoryPath(...args),
}));
vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, opts?: Record<string, unknown>) =>
      opts ? `${key}:${JSON.stringify(opts)}` : key,
  }),
}));

import { FilesApiError } from '@/lib/filesApi';
import { FolderBrowser } from '../ui/folder-browser';
import { AppsFileBrowserPage } from './AppsFileBrowserPage';

const LISTING = {
  ok: true,
  path: '/Users/demo/Documents',
  parent: '/Users/demo',
  entries: [
    { name: 'notes.md', kind: 'file' as const, size: 12, mtime: 100, ext: 'md' },
  ],
};

beforeEach(() => {
  mocks.listDir.mockReset();
  mocks.searchNames.mockReset();
  mocks.searchFiles.mockReset();
  mocks.systemFavorites.mockReset();
  mocks.resolveDirectoryPath.mockReset();
  Object.defineProperty(window, 'matchMedia', {
    configurable: true,
    value: vi.fn().mockReturnValue({ matches: false, addEventListener: vi.fn(), removeEventListener: vi.fn() }),
  });
  mocks.systemFavorites.mockResolvedValue([{ key: 'home', path: '/Users/demo' }]);
  mocks.resolveDirectoryPath.mockImplementation(async (p: string) => p);
  mocks.listDir.mockResolvedValue(LISTING);
  mocks.searchNames.mockResolvedValue({ ok: true, results: [], truncated: false });
  mocks.searchFiles.mockResolvedValue({ ok: true, results: [], truncated: false });
});

afterEach(() => {
  cleanup();
});

describe('AppsFileBrowserPage search failure and count honesty', () => {
  it('hides itemCount when initial listing fails, shows Retry on search failure without noMatches, and drops rows on 403 refusal', async () => {
    mocks.listDir.mockRejectedValueOnce(new FilesApiError('list_failed', 'unavailable', false, undefined, 500));

    render(
      <MemoryRouter>
        <AppsFileBrowserPage />
      </MemoryRouter>,
    );

    await waitFor(() => expect(mocks.listDir).toHaveBeenCalledTimes(1));
    expect(screen.queryByText(/apps\.fileBrowser\.itemCount/)).toBeNull();
    expect(screen.queryByText('apps.fileBrowser.empty')).toBeNull();

    cleanup();
    mocks.listDir.mockReset().mockResolvedValue(LISTING);
    mocks.searchNames
      .mockReset()
      .mockResolvedValue({ ok: true, results: [], truncated: false })
      .mockRejectedValueOnce(new FilesApiError('search_failed', 'boom', false, undefined, 500))
      .mockResolvedValueOnce({
        ok: true,
        results: [{ ...LISTING.entries[0], path: '/Users/demo/Documents/notes.md', rel: 'notes.md' }],
        truncated: false,
      })
      .mockRejectedValueOnce(new FilesApiError('forbidden', 'forbidden', false, undefined, 403));

    render(
      <MemoryRouter>
        <AppsFileBrowserPage />
      </MemoryRouter>,
    );

    expect(await screen.findByText('notes.md')).toBeTruthy();
    expect(screen.getByText('apps.fileBrowser.itemCount:{"count":1}')).toBeTruthy();

    const searchInput = screen.getByPlaceholderText('apps.fileBrowser.searchPlaceholder') as HTMLInputElement;
    fireEvent.change(searchInput, { target: { value: 'notes' } });

    // Search failure: never shows noMatches, searchCount:0, or duplicate page-level searchFailed banner.
    expect(await screen.findByText('waits.loadErrorInitial')).toBeTruthy();
    expect(screen.queryByText('apps.fileBrowser.noMatches')).toBeNull();
    expect(screen.queryByText('apps.fileBrowser.errors.searchFailed')).toBeNull();
    expect(screen.queryByText(/apps\.fileBrowser\.searchCount/)).toBeNull();
    expect(searchInput.value).toBe('notes');

    // Retry succeeds and shows the hit + searchCount:1.
    fireEvent.click(screen.getByRole('button', { name: 'common.retry' }));
    expect(await screen.findByText('apps.fileBrowser.searchCount:{"count":1}')).toBeTruthy();
    expect(screen.getByText('notes.md')).toBeTruthy();

    // Clicking Refresh while search is active hits 403 on searchNames -> drops older hit and hides count.
    mocks.listDir.mockResolvedValueOnce(LISTING);
    fireEvent.click(screen.getByRole('button', { name: 'apps.fileBrowser.refresh' }));
    expect(await screen.findByText('waits.loadErrorInitial')).toBeTruthy();
    expect(screen.queryByText('notes.md')).toBeNull();
    expect(screen.queryByText(/apps\.fileBrowser\.searchCount/)).toBeNull();
  });
});

describe('FolderBrowser search failure and count honesty', () => {
  it('hides itemCount on failed initial listing, offers Retry on search failure, and drops rows on 403', async () => {
    mocks.listDir.mockRejectedValueOnce(new FilesApiError('list_failed', 'unavailable', false, undefined, 500));

    render(
      <MemoryRouter>
        <FolderBrowser initialPath="/Users/demo/Documents" onSelect={vi.fn()} onClose={vi.fn()} />
      </MemoryRouter>,
    );

    await waitFor(() => expect(mocks.listDir).toHaveBeenCalledTimes(1));
    expect(screen.queryByText(/apps\.fileBrowser\.itemCount/)).toBeNull();

    cleanup();
    mocks.listDir
      .mockReset()
      .mockResolvedValue(LISTING)
      .mockResolvedValueOnce(LISTING)
      .mockRejectedValueOnce(new FilesApiError('forbidden', 'forbidden', false, undefined, 403));
    mocks.searchNames
      .mockReset()
      .mockResolvedValue({ ok: true, results: [], truncated: false })
      .mockRejectedValueOnce(new FilesApiError('search_failed', 'boom', false, undefined, 500))
      .mockResolvedValueOnce({
        ok: true,
        results: [{ ...LISTING.entries[0], path: '/Users/demo/Documents/notes.md', rel: 'notes.md' }],
        truncated: false,
      });

    render(
      <MemoryRouter>
        <FolderBrowser initialPath="/Users/demo/Documents" onSelect={vi.fn()} onClose={vi.fn()} />
      </MemoryRouter>,
    );

    expect(await screen.findByText('notes.md')).toBeTruthy();
    expect(screen.getByText('apps.fileBrowser.itemCount:{"count":1}')).toBeTruthy();

    const searchInput = screen.getByPlaceholderText('apps.fileBrowser.searchPlaceholder') as HTMLInputElement;
    fireEvent.change(searchInput, { target: { value: 'notes' } });

    expect(await screen.findByText('waits.loadErrorInitial')).toBeTruthy();
    expect(screen.queryByText('apps.fileBrowser.noMatches')).toBeNull();
    expect(screen.queryByText(/apps\.fileBrowser\.searchCount/)).toBeNull();
    expect(searchInput.value).toBe('notes');

    fireEvent.click(screen.getByRole('button', { name: 'common.retry' }));
    expect(await screen.findByText('apps.fileBrowser.searchCount:{"count":1}')).toBeTruthy();

    // Clear query and refresh -> 403 drops older folder listing and hides itemCount.
    fireEvent.change(searchInput, { target: { value: '' } });
    fireEvent.click(screen.getByRole('button', { name: 'apps.fileBrowser.refresh' }));
    await waitFor(() => {
      expect(screen.queryByText('notes.md')).toBeNull();
      expect(screen.queryByText(/apps\.fileBrowser\.itemCount/)).toBeNull();
    });
  });
});
