/* @vitest-environment jsdom */

import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { createInstance } from 'i18next';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { afterEach, describe, expect, it, vi } from 'vitest';

import en from '../../i18n/en.json';
import zh from '../../i18n/zh.json';

const readTextMock = vi.hoisted(() => vi.fn());
const writeFileMock = vi.hoisted(() => vi.fn());
const fileMetaMock = vi.hoisted(() => vi.fn());

vi.mock('../../lib/filesApi', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../lib/filesApi')>();
  return {
    ...actual,
    readText: readTextMock,
    writeFile: writeFileMock,
    fileMeta: fileMetaMock,
  };
});

vi.mock('../../context/ThemeContext', () => ({
  useTheme: () => ({ resolvedTheme: 'light' }),
}));

vi.mock('../../context/WindowManagerContext', () => ({
  useWindowCloseGuard: () => {},
}));

vi.mock('./MonacoEditor', () => ({
  default: ({ value, onChange }: { value: string; onChange: (next: string) => void }) => (
    <textarea
      aria-label="editor-buffer"
      value={value}
      onChange={(e) => onChange(e.target.value)}
    />
  ),
  MonacoDiffEditor: () => null,
}));

import { FilesApiError } from '../../lib/filesApi';
import { FileEditorPane } from './FileEditorPane';

function makeI18n(lng: 'en' | 'zh') {
  const instance = createInstance();
  void instance.use(initReactI18next).init({
    lng,
    fallbackLng: false,
    resources: { en: { translation: en }, zh: { translation: zh } },
    interpolation: { escapeValue: false },
  });
  return instance;
}

afterEach(() => {
  cleanup();
  readTextMock.mockReset();
  writeFileMock.mockReset();
  fileMetaMock.mockReset();
});

describe('FileEditorPane silent-folder saves', () => {
  it.each([
    {
      lng: 'en' as const,
      code: 'folder_silent_unchanged' as const,
      onMacos: true,
      expected: "Nothing was changed: this folder isn't answering right now. Check your Mac's screen: macOS may be waiting for an answer.",
    },
    {
      lng: 'en' as const,
      code: 'outcome_unknown' as const,
      onMacos: false,
      expected: "It isn't certain whether this went through: the folder stopped answering. Reload and check before you do it again.",
    },
    {
      lng: 'zh' as const,
      code: 'folder_silent_unchanged' as const,
      onMacos: false,
      expected: '没有改动：这个文件夹现在没有回应。',
    },
    {
      lng: 'zh' as const,
      code: 'outcome_unknown' as const,
      onMacos: true,
      expected: '不确定有没有成功：这个文件夹没有回应了。先刷新看看，再决定要不要重做。请到 Mac 屏幕上看看，是不是有系统提问没回答。',
    },
  ])('keeps typed text and stays unsaved on $code (onMacos=$onMacos, $lng) without retrying', async ({ lng, code, onMacos, expected }) => {
    readTextMock.mockResolvedValueOnce('initial content');
    writeFileMock.mockRejectedValueOnce(new FilesApiError(code, 'server fallback', onMacos));

    const dirtyChanges: boolean[] = [];
    const i18n = makeI18n(lng);
    render(
      <I18nextProvider i18n={i18n}>
        <FileEditorPane
          path="/Users/demo/Documents/note.txt"
          filename="note.txt"
          mtime={100}
          onDirtyChange={(dirty) => dirtyChanges.push(dirty)}
        />
      </I18nextProvider>,
    );

    const textarea = (await screen.findByLabelText('editor-buffer')) as HTMLTextAreaElement;
    expect(textarea.value).toBe('initial content');

    fireEvent.change(textarea, { target: { value: 'unsaved user draft' } });
    expect(textarea.value).toBe('unsaved user draft');
    await waitFor(() => expect(dirtyChanges.at(-1)).toBe(true));

    const saveBtn = screen.getByRole('button', { name: i18n.t('apps.fileBrowser.save') }) as HTMLButtonElement;
    expect(saveBtn.disabled).toBe(false);
    fireEvent.click(saveBtn);

    expect(await screen.findByText(expected)).toBeTruthy();
    // Draft text stays intact, buffer remains dirty/unsaved, Save stays enabled, and no auto-retry fires.
    expect(textarea.value).toBe('unsaved user draft');
    expect(dirtyChanges.at(-1)).toBe(true);
    expect(saveBtn.disabled).toBe(false);
    expect(writeFileMock).toHaveBeenCalledTimes(1);
  });
});
