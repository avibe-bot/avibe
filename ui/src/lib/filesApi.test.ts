import { createInstance } from 'i18next';
import { afterEach, describe, expect, it, vi } from 'vitest';

import en from '../i18n/en.json';
import zh from '../i18n/zh.json';

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock('./apiFetch', () => ({ apiFetch }));

import { FilesApiError, fileBrowserErrorMessage, listDir, resolveDirectoryPath, writeFile } from './filesApi';

function translator(lng: 'en' | 'zh') {
  const instance = createInstance();
  void instance.init({ lng, fallbackLng: false, resources: { en: { translation: en }, zh: { translation: zh } } });
  return instance.t.bind(instance);
}

function jsonResponse(body: unknown, status: number): Response {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });
}

afterEach(() => {
  apiFetch.mockReset();
});

const EXPECTED: Record<'en' | 'zh', Record<'folder_silent' | 'folder_silent_unchanged' | 'outcome_unknown', { plain: string; macos: string }>> = {
  en: {
    folder_silent: {
      plain: "Avibe can't read this folder right now.",
      macos: "Avibe can't read this folder right now. Check your Mac's screen: macOS may be waiting for an answer.",
    },
    folder_silent_unchanged: {
      plain: "Nothing was changed: this folder isn't answering right now.",
      macos: "Nothing was changed: this folder isn't answering right now. Check your Mac's screen: macOS may be waiting for an answer.",
    },
    outcome_unknown: {
      plain: "It isn't certain whether this went through: the folder stopped answering. Reload and check before you do it again.",
      macos: "It isn't certain whether this went through: the folder stopped answering. Reload and check before you do it again. Check your Mac's screen: macOS may be waiting for an answer.",
    },
  },
  zh: {
    folder_silent: {
      plain: '现在读不到这个文件夹。',
      macos: '现在读不到这个文件夹。请到 Mac 屏幕上看看，是不是有系统提问没回答。',
    },
    folder_silent_unchanged: {
      plain: '没有改动：这个文件夹现在没有回应。',
      macos: '没有改动：这个文件夹现在没有回应。请到 Mac 屏幕上看看，是不是有系统提问没回答。',
    },
    outcome_unknown: {
      plain: '不确定有没有成功：这个文件夹没有回应了。先刷新看看，再决定要不要重做。',
      macos: '不确定有没有成功：这个文件夹没有回应了。先刷新看看，再决定要不要重做。请到 Mac 屏幕上看看，是不是有系统提问没回答。',
    },
  },
};

describe('silent-folder error mapping and parsing', () => {
  it.each(['en', 'zh'] as const)('formats all three silent-folder codes with and without on_macos in %s', (lng) => {
    const t = translator(lng);
    for (const code of ['folder_silent', 'folder_silent_unchanged', 'outcome_unknown'] as const) {
      expect(fileBrowserErrorMessage(new FilesApiError(code, 'server fallback', false), t, 'fallback')).toBe(
        EXPECTED[lng][code].plain,
      );
      expect(fileBrowserErrorMessage(new FilesApiError(code, 'server fallback', true), t, 'fallback')).toBe(
        EXPECTED[lng][code].macos,
      );
    }
  });

  it('preserves code, message, and on_macos from HTTP 423 responses in parse() and resolveDirectoryPath()', async () => {
    apiFetch.mockResolvedValueOnce(
      jsonResponse(
        { ok: false, error: { code: 'folder_silent', message: "Avibe can't read this folder right now.", on_macos: true } },
        423,
      ),
    );
    await expect(listDir('/Users/demo/Documents')).rejects.toMatchObject({
      name: 'FilesApiError',
      code: 'folder_silent',
      message: "Avibe can't read this folder right now.",
      onMacos: true,
    });

    apiFetch.mockResolvedValueOnce(
      jsonResponse(
        { ok: false, error: { code: 'outcome_unknown', message: 'server message' } },
        423,
      ),
    );
    await expect(writeFile('/Users/demo/Documents/a.txt', 'hello')).rejects.toMatchObject({
      name: 'FilesApiError',
      code: 'outcome_unknown',
      onMacos: false,
    });

    // resolveDirectoryPath preserves structured 423 errors instead of flattening to invalid_path.
    apiFetch.mockResolvedValueOnce(
      jsonResponse(
        { ok: false, error: { code: 'folder_silent', message: "Avibe can't read this folder right now.", on_macos: true } },
        423,
      ),
    );
    await expect(resolveDirectoryPath('~/Documents')).rejects.toMatchObject({
      name: 'FilesApiError',
      code: 'folder_silent',
      onMacos: true,
    });

    // Ordinary legacy string /api/browse error still maps to invalid_path.
    apiFetch.mockResolvedValueOnce(jsonResponse({ ok: false, error: 'Directory does not exist' }, 400));
    await expect(resolveDirectoryPath('~/nope')).rejects.toMatchObject({
      name: 'FilesApiError',
      code: 'invalid_path',
      message: 'Directory does not exist',
      onMacos: false,
    });
  });

  it('preserves top-level partial replace/undo fields on HTTP 423 outcome_unknown and leaves them undefined when absent', async () => {
    apiFetch.mockResolvedValueOnce(
      jsonResponse(
        {
          ok: false,
          error: { code: 'outcome_unknown', message: "It isn't certain whether this went through.", on_macos: true },
          changed: [{ path: '/Users/demo/Docs/a.txt', rel: 'a.txt', replacements: 4 }],
          skipped: [],
          files_changed: 1,
          total_replacements: 4,
          undo_token: 'tok_partial_1',
        },
        423,
      ),
    );
    await expect(listDir('/Users/demo/Docs')).rejects.toMatchObject({
      name: 'FilesApiError',
      code: 'outcome_unknown',
      onMacos: true,
      partial: {
        changed: [{ path: '/Users/demo/Docs/a.txt', rel: 'a.txt', replacements: 4 }],
        skipped: [],
        files_changed: 1,
        total_replacements: 4,
        undo_token: 'tok_partial_1',
      },
    });

    // Older server without partial fields: partial is undefined.
    apiFetch.mockResolvedValueOnce(
      jsonResponse({ ok: false, error: { code: 'outcome_unknown', message: 'unknown' } }, 423),
    );
    await expect(writeFile('/Users/demo/Docs/a.txt', 'x')).rejects.toMatchObject({
      name: 'FilesApiError',
      code: 'outcome_unknown',
      partial: undefined,
    });
  });
});
