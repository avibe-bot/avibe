/* @vitest-environment jsdom */

import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { createInstance } from 'i18next';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import en from '../../i18n/en.json';
import { WINDOW_RESTORE_PARAM } from '../../lib/workbenchPersistence';

const mocks = vi.hoisted(() => ({
  fileMeta: vi.fn(),
  readText: vi.fn(),
  writeFile: vi.fn(),
  listDir: vi.fn(),
  stateProvider: null as null | (() => unknown),
}));

vi.mock('../../lib/filesApi', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../lib/filesApi')>()),
  fileMeta: (...args: unknown[]) => mocks.fileMeta(...args),
  readText: (...args: unknown[]) => mocks.readText(...args),
  writeFile: (...args: unknown[]) => mocks.writeFile(...args),
  listDir: (...args: unknown[]) => mocks.listDir(...args),
}));

vi.mock('../../context/ThemeContext', () => ({
  useTheme: () => ({ resolvedTheme: 'dark' }),
}));

vi.mock('../../context/WindowManagerContext', () => ({
  useWindowManager: () => ({ focusedId: 'win-1', setTitle: vi.fn() }),
  useWindowCloseGuard: () => {},
  useWindowState: (_windowId: string | undefined, provider: () => unknown) => {
    mocks.stateProvider = provider;
  },
}));

vi.mock('./MonacoEditor', () => ({
  default: ({ value, onChange }: { value: string; onChange: (next: string) => void }) => (
    <textarea aria-label="editor-buffer" value={value} onChange={(e) => onChange(e.target.value)} />
  ),
  MonacoDiffEditor: () => null,
}));

const previewState = vi.hoisted(() => ({ mounts: 0, shouldLoad: false }));
vi.mock('../ui/file-preview', async () => {
  const React = await import('react');
  return {
    FilePreview: ({ source, onLoadState }: { source: { name: string }; onLoadState?: (loaded: boolean) => void }) => {
      React.useEffect(() => {
        previewState.mounts += 1;
        onLoadState?.(previewState.shouldLoad);
      }, [onLoadState]);
      return <div data-testid="file-preview">{source.name}</div>;
    },
  };
});

import { FilesApiError, type FsMeta } from '../../lib/filesApi';
import { EditorApp } from './EditorApp';

const i18n = createInstance();
void i18n.use(initReactI18next).init({
  lng: 'en',
  fallbackLng: false,
  resources: { en: { translation: en } },
  interpolation: { escapeValue: false },
});

function textMeta(name: string, mtime: number): FsMeta {
  return { ok: true, name, ext: 'txt', kind: 'file', size: 16, mtime, mime: 'text/plain', text: true };
}

function renderRestored(restore: { root: string; tabs: { path: string; name: string; kind?: 'edit' | 'preview' }[]; activePath: string | null }) {
  return render(
    <I18nextProvider i18n={i18n}>
      <EditorApp windowId="win-1" params={{ [WINDOW_RESTORE_PARAM]: restore }} />
    </I18nextProvider>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  mocks.stateProvider = null;
  previewState.mounts = 0;
  previewState.shouldLoad = false;
  mocks.listDir.mockResolvedValue({ ok: true, path: '/Users/demo/Docs', parent: '/Users/demo', entries: [] });
});

afterEach(cleanup);

describe('EditorApp session restore across silent folders', () => {
  it('keeps one silent tab in order among three, keeps it active, persists it, and loads when retried', async () => {
    let silentAllowed = false;
    mocks.fileMeta.mockImplementation(async (path: string) => {
      if (path === '/Users/demo/Docs/a.txt') return textMeta('a.txt', 100);
      if (path === '/Users/demo/Docs/c.txt') return textMeta('c.txt', 300);
      if (path === '/Users/demo/Docs/b.txt') {
        if (!silentAllowed) throw new FilesApiError('folder_silent', "Avibe can't read this folder right now.", true);
        return textMeta('b.txt', 200);
      }
      throw new FilesApiError('not_found', 'Path not found.');
    });
    mocks.readText.mockImplementation(async (path: string) => {
      if (path === '/Users/demo/Docs/b.txt' && !silentAllowed) {
        throw new FilesApiError('folder_silent', "Avibe can't read this folder right now.", true);
      }
      return `body:${path}`;
    });

    const { container } = renderRestored({
      root: '/Users/demo/Docs',
      tabs: [
        { path: '/Users/demo/Docs/a.txt', name: 'a.txt' },
        { path: '/Users/demo/Docs/b.txt', name: 'b.txt' },
        { path: '/Users/demo/Docs/c.txt', name: 'c.txt' },
      ],
      activePath: '/Users/demo/Docs/b.txt',
    });

    // Silent tab shows the standard read error and stays in its exact order and active state.
    expect(
      await screen.findByText("Avibe can't read this folder right now. Check your Mac's screen: macOS may be waiting for an answer."),
    ).toBeTruthy();

    const tabNames = Array.from(container.querySelectorAll('.group\\/tab > button:first-child')).map((el) => el.textContent);
    expect(tabNames).toEqual(['a.txt', 'b.txt', 'c.txt']);
    expect(mocks.stateProvider?.()).toEqual({
      root: '/Users/demo/Docs',
      tabs: [
        { path: '/Users/demo/Docs/a.txt', name: 'a.txt', kind: undefined },
        { path: '/Users/demo/Docs/b.txt', name: 'b.txt', kind: undefined },
        { path: '/Users/demo/Docs/c.txt', name: 'c.txt', kind: undefined },
      ],
      activePath: '/Users/demo/Docs/b.txt',
    });

    // Once the folder answers, clicking the silent tab retries and loads the file with its fresh mtime.
    silentAllowed = true;
    fireEvent.click(screen.getByRole('button', { name: 'b.txt' }));
    await waitFor(() => {
      const buffers = screen.getAllByLabelText('editor-buffer') as HTMLTextAreaElement[];
      expect(buffers.some((el) => el.value === 'body:/Users/demo/Docs/b.txt')).toBe(true);
    });
  });

  it('keeps all tabs and their persisted state when every saved tab is in a silent folder', async () => {
    mocks.fileMeta.mockRejectedValue(new FilesApiError('folder_silent', "Avibe can't read this folder right now.", false));
    mocks.readText.mockRejectedValue(new FilesApiError('folder_silent', "Avibe can't read this folder right now.", false));

    const { container } = renderRestored({
      root: '/Users/demo/Docs',
      tabs: [
        { path: '/Users/demo/Docs/one.txt', name: 'one.txt' },
        { path: '/Users/demo/Docs/two.txt', name: 'two.txt' },
      ],
      activePath: '/Users/demo/Docs/one.txt',
    });

    await waitFor(() => {
      const tabNames = Array.from(container.querySelectorAll('.group\\/tab > button:first-child')).map((el) => el.textContent);
      expect(tabNames).toEqual(['one.txt', 'two.txt']);
    });

    expect(mocks.stateProvider?.()).toEqual({
      root: '/Users/demo/Docs',
      tabs: [
        { path: '/Users/demo/Docs/one.txt', name: 'one.txt', kind: undefined },
        { path: '/Users/demo/Docs/two.txt', name: 'two.txt', kind: undefined },
      ],
      activePath: '/Users/demo/Docs/one.txt',
    });
  });

  it('drops a gone (not_found) tab and a non-editable file while keeping a silent tab', async () => {
    mocks.fileMeta.mockImplementation(async (path: string) => {
      if (path === '/Users/demo/Docs/gone.txt') throw new FilesApiError('not_found', 'Path not found.');
      if (path === '/Users/demo/Docs/now-binary.bin') {
        return { ok: true, name: 'now-binary.bin', ext: 'bin', kind: 'file', size: 128, mtime: 50, mime: 'application/octet-stream', text: false };
      }
      throw new FilesApiError('folder_silent', "Avibe can't read this folder right now.", false);
    });
    mocks.readText.mockRejectedValue(new FilesApiError('folder_silent', "Avibe can't read this folder right now.", false));

    const { container } = renderRestored({
      root: '/Users/demo/Docs',
      tabs: [
        { path: '/Users/demo/Docs/gone.txt', name: 'gone.txt' },
        { path: '/Users/demo/Docs/now-binary.bin', name: 'now-binary.bin' },
        { path: '/Users/demo/Docs/silent.txt', name: 'silent.txt' },
      ],
      activePath: '/Users/demo/Docs/gone.txt',
    });

    await waitFor(() => {
      const tabNames = Array.from(container.querySelectorAll('.group\\/tab > button:first-child')).map((el) => el.textContent);
      expect(tabNames).toEqual(['silent.txt']);
    });

    expect(mocks.stateProvider?.()).toEqual({
      root: '/Users/demo/Docs',
      tabs: [{ path: '/Users/demo/Docs/silent.txt', name: 'silent.txt', kind: undefined }],
      activePath: '/Users/demo/Docs/silent.txt',
    });
  });

  it('preserves text typed in a user-opened file while restore is still waiting on a silent tab', async () => {
    let rejectPending: ((err: unknown) => void) | null = null;
    mocks.listDir.mockResolvedValue({
      ok: true,
      path: '/Users/demo/Docs',
      parent: '/Users/demo',
      entries: [{ name: 'a.txt', kind: 'file', size: 16, mtime: 100, ext: 'txt' }],
    });
    mocks.fileMeta.mockImplementation((path: string) => {
      if (path === '/Users/demo/Docs/a.txt') return Promise.resolve(textMeta('a.txt', 100));
      return new Promise((_resolve, reject) => {
        rejectPending = reject;
      });
    });
    mocks.readText.mockImplementation(async (path: string) => {
      if (path === '/Users/demo/Docs/a.txt') return 'disk a';
      throw new FilesApiError('folder_silent', "Avibe can't read this folder right now.", false);
    });

    const { container } = renderRestored({
      root: '/Users/demo/Docs',
      tabs: [
        { path: '/Users/demo/Docs/a.txt', name: 'a.txt' },
        { path: '/Users/demo/Docs/b.txt', name: 'b.txt' },
      ],
      activePath: '/Users/demo/Docs/b.txt',
    });

    // While b.txt's restore fileMeta is still pending, user opens a.txt from the explorer and types.
    fireEvent.click(await screen.findByRole('button', { name: 'a.txt' }));
    const buffer = (await screen.findByLabelText('editor-buffer')) as HTMLTextAreaElement;
    expect(buffer.value).toBe('disk a');
    fireEvent.change(buffer, { target: { value: 'typed during restore' } });
    expect(buffer.value).toBe('typed during restore');

    // Now b.txt fails with folder_silent and restore finishes merging.
    await waitFor(() => expect(rejectPending).not.toBeNull());
    await act(async () => {
      rejectPending?.(new FilesApiError('folder_silent', "Avibe can't read this folder right now.", false));
      await Promise.resolve();
    });

    await waitFor(() => {
      const tabNames = Array.from(container.querySelectorAll('.group\\/tab > button:first-child')).map((el) => el.textContent);
      expect(tabNames).toEqual(['a.txt', 'b.txt']);
    });
    expect(buffer.value).toBe('typed during restore');
    expect(mocks.stateProvider?.()).toMatchObject({ activePath: '/Users/demo/Docs/a.txt' });
  });

  it('keeps a silent preview tab retryable across failed content loads until content actually loads', async () => {
    mocks.fileMeta.mockRejectedValue(new FilesApiError('folder_silent', "Avibe can't read this folder right now.", false));

    renderRestored({
      root: '/Users/demo/Docs',
      tabs: [{ path: '/Users/demo/Docs/photo.png', name: 'photo.png', kind: 'preview' }],
      activePath: '/Users/demo/Docs/photo.png',
    });

    await screen.findByTestId('file-preview');
    await waitFor(() => expect(previewState.mounts).toBe(1)); // It is counted just after it is drawn.

    // First retry still fails to load content: tab must remain retryable.
    fireEvent.click(screen.getByRole('button', { name: 'photo.png' }));
    await waitFor(() => expect(previewState.mounts).toBe(2));

    // Content now loads on the second retry: clears the retry marker.
    previewState.shouldLoad = true;
    fireEvent.click(screen.getByRole('button', { name: 'photo.png' }));
    await waitFor(() => expect(previewState.mounts).toBe(3));

    // Once content loaded, clicking the tab again does not remount FilePreview.
    fireEvent.click(screen.getByRole('button', { name: 'photo.png' }));
    await act(async () => { await Promise.resolve(); });
    expect(previewState.mounts).toBe(3);
  });

  it('retries an unloaded text tab from the explorer even when mtime is unchanged', async () => {
    let allowRead = false;
    mocks.listDir.mockResolvedValue({
      ok: true,
      path: '/Users/demo/Docs',
      parent: '/Users/demo',
      entries: [{ name: 'a.txt', kind: 'file', size: 16, mtime: 100, ext: 'txt' }],
    });
    mocks.fileMeta.mockResolvedValue(textMeta('a.txt', 100));
    mocks.readText.mockImplementation(async () => {
      if (!allowRead) throw new FilesApiError('folder_silent', "Avibe can't read this folder right now.", false);
      return 'recovered text';
    });

    renderRestored({
      root: '/Users/demo/Docs',
      tabs: [{ path: '/Users/demo/Docs/a.txt', name: 'a.txt' }],
      activePath: '/Users/demo/Docs/a.txt',
    });

    // Stat succeeded (mtime: 100) at restore, but readText failed with folder_silent.
    expect(await screen.findByText("Avibe can't read this folder right now.")).toBeTruthy();

    // Clicking a.txt in the explorer returns the same mtime: 100, yet still reloads the unloaded tab.
    allowRead = true;
    const buttons = screen.getAllByRole('button', { name: 'a.txt' });
    fireEvent.click(buttons[0]); // explorer row
    const buffer = (await screen.findByLabelText('editor-buffer')) as HTMLTextAreaElement;
    expect(buffer.value).toBe('recovered text');
  });
});
