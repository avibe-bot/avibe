/* @vitest-environment jsdom */

import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { createInstance } from 'i18next';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import en from '../../i18n/en.json';

const mocks = vi.hoisted(() => ({
  searchFiles: vi.fn(),
  replaceInFiles: vi.fn(),
  undoReplace: vi.fn(),
}));

vi.mock('../../lib/filesApi', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../lib/filesApi')>()),
  searchFiles: (...args: unknown[]) => mocks.searchFiles(...args),
  replaceInFiles: (...args: unknown[]) => mocks.replaceInFiles(...args),
  undoReplace: (...args: unknown[]) => mocks.undoReplace(...args),
}));

import { FilesApiError } from '../../lib/filesApi';
import { EditorSearchView } from './EditorSearchView';

const i18n = createInstance();
void i18n.use(initReactI18next).init({
  lng: 'en',
  fallbackLng: false,
  resources: { en: { translation: en } },
  interpolation: { escapeValue: false },
});

const THREE_FILE_SEARCH = {
  root: '/Users/demo/Docs',
  query: 'foo',
  results: [
    {
      path: '/Users/demo/Docs/f1.txt',
      rel: 'f1.txt',
      mtime: 100,
      match_count: 4,
      matches: [{ line: 1, col: 0, end: 3, preview_col: 0, preview_end: 3, text: 'foo', line_truncated: false }],
    },
    {
      path: '/Users/demo/Docs/f2.txt',
      rel: 'f2.txt',
      mtime: 100,
      match_count: 5,
      matches: [{ line: 1, col: 0, end: 3, preview_col: 0, preview_end: 3, text: 'foo', line_truncated: false }],
    },
    {
      path: '/Users/demo/Docs/f3.txt',
      rel: 'f3.txt',
      mtime: 100,
      match_count: 3,
      matches: [{ line: 1, col: 0, end: 3, preview_col: 0, preview_end: 3, text: 'foo', line_truncated: false }],
    },
  ],
  total_matches: 12,
  total_files: 3,
  truncated: false,
  truncated_reason: null,
};

async function openAndSearch(onFilesChanged = vi.fn()) {
  render(
    <I18nextProvider i18n={i18n}>
      <EditorSearchView
        root="/Users/demo/Docs"
        onOpenFolder={vi.fn()}
        onJump={vi.fn()}
        onFilesChanged={onFilesChanged}
      />
    </I18nextProvider>,
  );
  fireEvent.change(screen.getByPlaceholderText(i18n.t('apps.editor.search.placeholder')), { target: { value: 'foo' } });
  await screen.findByText(i18n.t('apps.editor.search.summary', { matches: 12, files: 3 }));
  fireEvent.click(screen.getByLabelText(i18n.t('apps.editor.search.toggleReplace')));
  fireEvent.change(screen.getByPlaceholderText(i18n.t('apps.editor.search.replacePlaceholder')), { target: { value: 'bar' } });
  return { onFilesChanged };
}

beforeEach(() => {
  vi.clearAllMocks();
  mocks.searchFiles.mockResolvedValue(THREE_FILE_SEARCH);
});

afterEach(cleanup);

describe('EditorSearchView partial replace and undo on outcome_unknown', () => {
  it('keeps Undo bar with only certainly finished counts when replace goes silent at file 2 of 3, and notifies changed tabs', async () => {
    mocks.replaceInFiles.mockRejectedValueOnce(
      new FilesApiError('outcome_unknown', 'server fallback', true, {
        changed: [{ path: '/Users/demo/Docs/f1.txt', rel: 'f1.txt', replacements: 4 }],
        skipped: [],
        files_changed: 1,
        total_replacements: 4,
        undo_token: 'tok_partial_f1',
      }),
    );
    mocks.undoReplace.mockResolvedValueOnce({ restored: ['/Users/demo/Docs/f1.txt'], skipped: [] });

    const { onFilesChanged } = await openAndSearch();
    fireEvent.click(screen.getByLabelText(i18n.t('apps.editor.search.replaceAll')));

    expect(
      await screen.findByText(
        "It isn't certain whether this went through: the folder stopped answering. Reload and check before you do it again. Check your Mac's screen: macOS may be waiting for an answer.",
      ),
    ).toBeTruthy();
    expect(screen.getByText(i18n.t('apps.editor.search.replaced', { total: 4, files: 1 }))).toBeTruthy();
    expect(onFilesChanged).toHaveBeenCalledWith(['/Users/demo/Docs/f1.txt']);

    // Clicking Undo sends the exact partial token for f1 only.
    fireEvent.click(screen.getByRole('button', { name: i18n.t('apps.editor.search.undo') }));
    await waitFor(() => expect(mocks.undoReplace).toHaveBeenCalledWith('tok_partial_f1'));
  });

  it('shows no Undo bar when replace goes silent at the first file (no undo_token)', async () => {
    mocks.replaceInFiles.mockRejectedValueOnce(
      new FilesApiError('outcome_unknown', 'server fallback', false, {
        changed: [],
        skipped: [],
        files_changed: 0,
        total_replacements: 0,
        undo_token: null,
      }),
    );

    const { onFilesChanged } = await openAndSearch();
    fireEvent.click(screen.getByLabelText(i18n.t('apps.editor.search.replaceAll')));

    expect(
      await screen.findByText(
        "It isn't certain whether this went through: the folder stopped answering. Reload and check before you do it again.",
      ),
    ).toBeTruthy();
    expect(screen.queryByRole('button', { name: i18n.t('apps.editor.search.undo') })).toBeNull();
    expect(onFilesChanged).not.toHaveBeenCalled();
  });

  it('replaces the Undo bar with the remaining certain token and counts when undo goes silent in the middle', async () => {
    mocks.replaceInFiles.mockResolvedValueOnce({
      changed: [
        { path: '/Users/demo/Docs/f1.txt', rel: 'f1.txt', replacements: 4 },
        { path: '/Users/demo/Docs/f2.txt', rel: 'f2.txt', replacements: 5 },
        { path: '/Users/demo/Docs/f3.txt', rel: 'f3.txt', replacements: 3 },
      ],
      skipped: [],
      total_replacements: 12,
      files_changed: 3,
      truncated: false,
      undo_token: 'tok_all_3',
    });
    // Undo restores f1, goes silent at f2, and returns a new token for f3 only (3 replacements, 1 file).
    mocks.undoReplace
      .mockRejectedValueOnce(
        new FilesApiError('outcome_unknown', 'server fallback', false, {
          restored: ['/Users/demo/Docs/f1.txt'],
          skipped: [],
          files_changed: 1,
          total_replacements: 3,
          undo_token: 'tok_remaining_f3',
        }),
      )
      .mockResolvedValueOnce({ restored: ['/Users/demo/Docs/f3.txt'], skipped: [] });

    const { onFilesChanged } = await openAndSearch();
    fireEvent.click(screen.getByLabelText(i18n.t('apps.editor.search.replaceAll')));
    expect(await screen.findByText(i18n.t('apps.editor.search.replaced', { total: 12, files: 3 }))).toBeTruthy();
    onFilesChanged.mockClear();

    // First Undo hits outcome_unknown at f2: f1 is reported restored, bar updates to f3's remaining count & new token.
    fireEvent.click(screen.getByRole('button', { name: i18n.t('apps.editor.search.undo') }));
    expect(
      await screen.findByText(
        "It isn't certain whether this went through: the folder stopped answering. Reload and check before you do it again.",
      ),
    ).toBeTruthy();
    expect(screen.getByText(i18n.t('apps.editor.search.replaced', { total: 3, files: 1 }))).toBeTruthy();
    expect(onFilesChanged).toHaveBeenCalledWith(['/Users/demo/Docs/f1.txt']);

    // Second Undo uses the new token for f3 only, never reusing tok_all_3.
    fireEvent.click(screen.getByRole('button', { name: i18n.t('apps.editor.search.undo') }));
    await waitFor(() => expect(mocks.undoReplace).toHaveBeenNthCalledWith(2, 'tok_remaining_f3'));
  });

  it('surfaces skipped files via undoSkipped notice rather than replace-bar skipped text when undo goes silent', async () => {
    mocks.replaceInFiles.mockResolvedValueOnce({
      changed: [
        { path: '/Users/demo/Docs/f1.txt', rel: 'f1.txt', replacements: 4 },
        { path: '/Users/demo/Docs/f2.txt', rel: 'f2.txt', replacements: 5 },
        { path: '/Users/demo/Docs/f3.txt', rel: 'f3.txt', replacements: 3 },
      ],
      skipped: [],
      total_replacements: 12,
      files_changed: 3,
      truncated: false,
      undo_token: 'tok_all_3',
    });
    // Undo skips f1 (modified after replace), goes silent at f2, and returns a new token for f3 only.
    mocks.undoReplace.mockRejectedValueOnce(
      new FilesApiError('outcome_unknown', 'server fallback', false, {
        restored: [],
        skipped: [{ path: '/Users/demo/Docs/f1.txt', reason: 'modified' }],
        files_changed: 1,
        total_replacements: 3,
        undo_token: 'tok_remaining_f3',
      }),
    );

    await openAndSearch();
    fireEvent.click(screen.getByLabelText(i18n.t('apps.editor.search.replaceAll')));
    expect(await screen.findByText(i18n.t('apps.editor.search.replaced', { total: 12, files: 3 }))).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: i18n.t('apps.editor.search.undo') }));
    expect(
      await screen.findByText(
        "It isn't certain whether this went through: the folder stopped answering. Reload and check before you do it again.",
      ),
    ).toBeTruthy();
    // Bar shows only the remaining replaceable count (no replaceSkipped suffix); notice carries undoSkipped.
    expect(screen.getByText(i18n.t('apps.editor.search.replaced', { total: 3, files: 1 }))).toBeTruthy();
    expect(screen.queryByText(new RegExp(i18n.t('apps.editor.search.replaceSkipped', { n: 1 }).replace(/[()]/g, '\\$&')))).toBeNull();
    expect(screen.getByText(i18n.t('apps.editor.search.undoSkipped', { n: 1 }))).toBeTruthy();
  });

  it('behaves unchanged when an older server returns outcome_unknown without partial fields', async () => {
    mocks.replaceInFiles.mockRejectedValueOnce(new FilesApiError('outcome_unknown', 'server fallback', false));

    const { onFilesChanged } = await openAndSearch();
    fireEvent.click(screen.getByLabelText(i18n.t('apps.editor.search.replaceAll')));

    expect(
      await screen.findByText(
        "It isn't certain whether this went through: the folder stopped answering. Reload and check before you do it again.",
      ),
    ).toBeTruthy();
    expect(screen.queryByRole('button', { name: i18n.t('apps.editor.search.undo') })).toBeNull();
    expect(onFilesChanged).not.toHaveBeenCalled();
  });
});
