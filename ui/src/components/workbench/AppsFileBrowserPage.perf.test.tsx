// @vitest-environment jsdom
import * as React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';

import type { WorkbenchProject } from '../../context/ApiContext';
import type { FsEntry } from '../../lib/filesApi';

const perfState = vi.hoisted(() => ({
  rowRenders: 0,
  projects: [] as WorkbenchProject[],
  listDir: vi.fn(),
}));

vi.mock('../../context/WorkbenchProjectsContext', () => ({
  useWorkbenchProjectsTree: () => ({ projects: perfState.projects }),
}));
vi.mock('../../context/WindowManagerContext', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../context/WindowManagerContext')>()),
  useWindowManager: () => null,
}));
vi.mock('../../context/StandaloneAppTabContext', () => ({ useStandaloneAppTab: () => false }));
vi.mock('../../lib/useIsDesktop', () => ({ useIsDesktop: () => true, isDesktopViewport: () => true }));
vi.mock('../../lib/routeSurfaceActivity', () => ({
  useRouteSurfaceWindowEvent: () => {},
  useRouteSurfaceActive: () => true,
}));
vi.mock('react-i18next', () => ({ useTranslation: () => ({ t: (key: string) => key }) }));
vi.mock('../../lib/filesApi', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../lib/filesApi')>()),
  listDir: perfState.listDir,
  systemFavorites: async () => [{ key: 'home', label: 'Home', path: '/tmp/home' }],
}));
vi.mock('./AppsFileBrowserRow', async (importOriginal) => {
  const actual = await importOriginal<typeof import('./AppsFileBrowserRow')>();
  const ActualRow = actual.AppsFileBrowserRow;
  return {
    ...actual,
    AppsFileBrowserRow: React.memo(function InstrumentedFileBrowserRow(props: React.ComponentProps<typeof ActualRow>) {
      perfState.rowRenders += 1;
      return React.createElement(ActualRow, props);
    }),
  };
});

import { AppsFileBrowserPage } from './AppsFileBrowserPage';

function makeEntries(count: number): FsEntry[] {
  return Array.from({ length: count }, (_, index) => ({
    name: `file-${String(index).padStart(3, '0')}.ts`,
    kind: 'file',
    size: 1024 + index * 10,
    mtime: 1760000000 + index * 60,
    ext: 'ts',
  }));
}

beforeEach(() => {
  Object.defineProperty(window, 'matchMedia', {
    writable: true,
    value: vi.fn().mockImplementation((query: string) => ({
      matches: false,
      media: query,
      onchange: null,
      addListener: vi.fn(),
      removeListener: vi.fn(),
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      dispatchEvent: vi.fn(),
    })),
  });
  perfState.rowRenders = 0;
  perfState.projects = [
    {
      id: 'proj-1',
      scope_id: 'avibe::project::proj-1',
      display_name: 'Project 1',
      folder_path: '/tmp/proj-1',
      created_at: '2026-01-01T00:00:00Z',
      last_active_at: '2026-02-02T00:00:00Z',
      archived: false,
      capabilities: { can_chat: true, has_folder: true },
    },
  ];
  const entries = makeEntries(120);
  perfState.listDir.mockReset().mockResolvedValue({ path: '/tmp/proj-1', entries });
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe('AppsFileBrowserPage render performance', () => {
  it('re-renders only the 1-2 rows whose selection state changes across clicks in a 120-file directory', async () => {
    render(
      <MemoryRouter>
        <AppsFileBrowserPage />
      </MemoryRouter>,
    );

    await waitFor(() => expect(screen.getByText('file-119.ts')).toBeTruthy());
    expect(perfState.rowRenders).toBe(120);

    perfState.rowRenders = 0;

    // Click 5 distinct files sequentially.
    for (let i = 0; i < 5; i += 1) {
      fireEvent.click(screen.getByText(`file-${String(i).padStart(3, '0')}.ts`));
    }

    // Before optimization: 5 clicks × 120 rows = 600 row renders.
    // After optimization: click 1 renders 1 row, clicks 2..5 render 2 rows each = 9 renders (66.7x fewer).
    expect(perfState.rowRenders).toBe(9);
  });

  it('re-renders zero rows when opening and closing a context menu on an already-selected file and only 1 row when starting rename', async () => {
    render(
      <MemoryRouter>
        <AppsFileBrowserPage />
      </MemoryRouter>,
    );

    await waitFor(() => expect(screen.getByText('file-010.ts')).toBeTruthy());

    // Select file-010 first.
    fireEvent.click(screen.getByText('file-010.ts'));
    perfState.rowRenders = 0;

    // Right-click the already-selected file to open context menu -> 0 row re-renders.
    fireEvent.contextMenu(screen.getByText('file-010.ts'));
    expect(perfState.rowRenders).toBe(0);

    // Click Rename from the context menu -> only file-010 re-renders into inline rename mode (1 vs 120).
    fireEvent.click(screen.getByText('apps.fileBrowser.rename'));
    expect(perfState.rowRenders).toBe(1);
  });
});
