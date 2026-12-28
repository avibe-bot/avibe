/* @vitest-environment jsdom */

import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { MemoryRouter } from 'react-router-dom';

const mocks = vi.hoisted(() => ({
  listDir: vi.fn(),
  systemFavorites: vi.fn(),
  searchNames: vi.fn(),
}));

vi.mock('react-i18next', () => ({ useTranslation: () => ({ t: (key: string) => key }) }));
vi.mock('@/apps/useAppLaunch', () => ({ useAppLaunch: () => vi.fn() }));
vi.mock('@/context/WorkbenchProjectsContext', () => ({
  useWorkbenchProjectsTree: () => ({ projects: [{ id: 'p1', folder_path: '/Users/demo/project', last_active_at: null }] }),
}));
vi.mock('@/context/StandaloneAppTabContext', () => ({ useStandaloneAppTab: () => false }));
vi.mock('@/lib/useIsDesktop', () => ({ isDesktopViewport: () => false, useIsDesktop: () => false }));
vi.mock('@/lib/filesApi', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/filesApi')>()),
  listDir: (...args: unknown[]) => mocks.listDir(...args),
  systemFavorites: () => mocks.systemFavorites(),
  searchNames: (...args: unknown[]) => mocks.searchNames(...args),
}));

import { FINGER_HELD_ATTRIBUTE } from '../../lib/fingerHold';
import { AppsFileBrowserPage } from './AppsFileBrowserPage';

beforeEach(() => {
  vi.clearAllMocks();
  mocks.systemFavorites.mockResolvedValue([{ key: 'home', label: 'Home', path: '/Users/demo' }]);
  mocks.searchNames.mockResolvedValue({ results: [], truncated: false });
  mocks.listDir.mockImplementation(async (path: string) => ({
    path,
    entries:
      path === '/Users/lin/.avibe/bots/cso'
        ? [{ name: 'SOUL.md', path: `${path}/SOUL.md`, is_dir: false, ext: '.md', size: 120, mtime: 1000 }]
        : [],
    truncated: false,
  }));
});

afterEach(() => cleanup());

describe('AppsFileBrowserPage ?path= query parameter and launch search reset', () => {
  it('opens the exact server folder named by ?path= on mobile and desktop routes instead of falling back to the latest project', async () => {
    render(
      <MemoryRouter initialEntries={['/apps/files?path=%2Fsrv%2Fcustom-home%2Fbots%2Fmoney']}>
        <AppsFileBrowserPage />
      </MemoryRouter>,
    );

    await waitFor(() => expect(mocks.listDir).toHaveBeenCalledWith('/srv/custom-home/bots/money', false));
    expect(mocks.listDir).not.toHaveBeenCalledWith('/Users/demo/project', false);
  });

  it('Decision D: launching a new folder into an already-open Files window with an active search clears the search and shows the folder', async () => {
    const view = render(
      <MemoryRouter initialEntries={['/agents']}>
        <AppsFileBrowserPage
          windowed
          params={{ path: '/Users/demo/project', launchRequestId: 'launch-1' }}
        />
      </MemoryRouter>,
    );

    await waitFor(() => expect(mocks.listDir).toHaveBeenCalledWith('/Users/demo/project', false));

    // Type a search query into the open Files window so it enters search mode.
    const searchInput = screen.getByPlaceholderText('apps.fileBrowser.searchPlaceholder') as HTMLInputElement;
    fireEvent.change(searchInput, { target: { value: 'readme' } });
    expect(searchInput.value).toBe('readme');

    // Now launch a partner's memory folder into the reused Files window.
    view.rerender(
      <MemoryRouter initialEntries={['/agents']}>
        <AppsFileBrowserPage
          windowed
          params={{ path: '/Users/lin/.avibe/bots/cso', launchRequestId: 'launch-2' }}
        />
      </MemoryRouter>,
    );

    await waitFor(() => expect(searchInput.value).toBe(''));
    await waitFor(() => expect(screen.getByText('SOUL.md')).toBeTruthy());
  });
});

it('lets nothing be selected while a finger holds a file', async () => {
  render(
    <MemoryRouter initialEntries={['/apps/files?path=%2FUsers%2Flin%2F.avibe%2Fbots%2Fcso']}>
      <AppsFileBrowserPage />
    </MemoryRouter>,
  );
  const row = (await screen.findByText('SOUL.md')).closest('button')!;
  fireEvent.pointerDown(row, { pointerType: 'touch' });
  expect(document.documentElement.hasAttribute(FINGER_HELD_ATTRIBUTE)).toBe(true);
  fireEvent.pointerUp(row, { pointerType: 'touch' });
  expect(document.documentElement.hasAttribute(FINGER_HELD_ATTRIBUTE)).toBe(false);
});
