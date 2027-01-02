// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { createInstance } from 'i18next';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';

import en from '../../i18n/en.json';
import zh from '../../i18n/zh.json';
import type { WorkbenchMessage } from '../../context/ApiContext';
import { InstanceAuthorizationProvider } from '../../context/InstanceAuthorizationProvider';
import { ToastProvider } from '../../context/ToastProvider';
import { normalizeSessionInfo } from '../../lib/sessionInfo';
import { buildLocalFindMatches } from '../../lib/chatFind';
import { MessageRow } from './ChatMessageRow';

const i18n = createInstance();
void i18n.use(initReactI18next).init({
  lng: 'zh', resources: { zh: { translation: zh } }, interpolation: { escapeValue: false },
});

afterEach(cleanup);

const draw = (
  metadata: Record<string, unknown>,
  content: Record<string, unknown> = {},
  {
    text = '和模型的连接断了。',
    findQuery,
    findActiveOccurrence = null,
    type = 'notify',
    author = 'agent',
    source = 'agent',
  }: {
    text?: string;
    findQuery?: string;
    findActiveOccurrence?: number | null;
    type?: WorkbenchMessage['type'];
    author?: WorkbenchMessage['author'];
    source?: string | null;
  } = {},
) => {
  const message = {
    id: 'end', scope_id: null, session_id: 'ses_release', platform: 'avibe', author, type, source,
    author_id: null, author_name: null, native_message_id: null, parent_native_message_id: null,
    text, content, metadata,
    created_at: '2026-12-25T06:00:00Z', updated_at: '2026-12-25T06:00:00Z', delivered_at: null, read_at: null,
  } as WorkbenchMessage;
  const { container } = render(
    <I18nextProvider i18n={i18n}>
      <ToastProvider>
        <MemoryRouter>
          <InstanceAuthorizationProvider session={normalizeSessionInfo({ remote: false })}>
            <MessageRow
              message={message}
              messageFontSize={13}
              onFailureRetry={async () => true}
              findQuery={findQuery}
              findActiveOccurrence={findActiveOccurrence}
            />
          </InstanceAuthorizationProvider>
        </MemoryRouter>
      </ToastProvider>
    </I18nextProvider>,
  );
  return { container, message };
};
const label = (...args: Parameters<typeof draw>) => draw(...args).container.querySelector('[data-message-id="end"] .font-semibold')?.textContent;
const pillText = (...args: Parameters<typeof draw>) => draw(...args).container.querySelector('[data-message-id="end"] .break-words')?.textContent;
const failed = { event: 'backend_failure', backend: 'vibey', failure_id: 'turn:t1', turn_id: 't1' };

describe('the first word of a notice about failed work', () => {
  it("says that this chat's own work broke off", () => {
    expect(label(failed)).toBe('中断了');
  });

  it.each([
    ['a restart, whose own sentence says it', { ...failed, replayed: true }, {}],
    ['a task in the background', { ...failed, detached: true }, {}],
    ['a used-up quota, which may go on by itself', failed, { quota_notice: { source: 'openai', waiting: true, reset_at: null } }],
    ['another Session', failed, { failure_source: { session_id: 'ses_other' } }],
    ['a message in a topic that never started', { event: 'backend_failure', failure_id: 'turn:t1' }, {}],
    ['no failure', {}, {}],
  ])('stays a notice for %s', (_name, metadata, content) => {
    expect(label(metadata, content)).toBe('通知');
  });
});

describe('leading ❌ stripped only on brokeOff notices', () => {
  it.each([
    ['plain ❌ + space', '❌ 这个对话的历史记录打不开了。', '中断了 · 这个对话的历史记录打不开了。'],
    ['❌ + U+FE0F + spaces', '❌\uFE0F   这个对话的历史记录打不开了。', '中断了 · 这个对话的历史记录打不开了。'],
    ['❌ with no space', '❌这个对话的历史记录打不开了。', '中断了 · 这个对话的历史记录打不开了。'],
    ['leading ❌ removed while inner ❌ stays', '❌ 第一句 ❌ 第二句', '中断了 · 第一句 ❌ 第二句'],
    ['non-leading ❌ stays untouched', '第一句 ❌ 第二句', '中断了 · 第一句 ❌ 第二句'],
    ['only one leading ❌ is removed', '❌ ❌ 第二句', '中断了 · ❌ 第二句'],
  ])('draws %s without redundant leading ❌', (_caseName, text, expected) => {
    const { container, message } = draw(failed, {}, { text });
    expect(container.querySelector('[data-message-id="end"] .break-words')?.textContent).toBe(expected);
    // Stored text is never mutated (Copy and partner reads keep what was stored).
    expect(message.text).toBe(text);
  });

  it.each([['', undefined], [' while a search is open', '历史']])('copies the sentence as it is drawn, without the cross%s', async (_name, findQuery) => {
    const writeText = vi.fn(async (_text: string) => undefined);
    Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } });
    document.execCommand = vi.fn(() => true);
    vi.stubGlobal('isSecureContext', true);
    vi.stubGlobal('fetch', vi.fn(async () => new Response('{}', { status: 503 })));
    draw({ ...failed, local_error_detail: 'database is locked' }, {}, { text: '❌ 这个对话的历史记录打不开了。', findQuery });
    fireEvent.click(await screen.findByRole('button', { name: zh.chat.failureDetails.show }));
    fireEvent.click(screen.getByRole('button', { name: zh.chat.failureDetails.copyRecord }));
    await vi.waitFor(() => expect(writeText).toHaveBeenCalledTimes(1));
    vi.unstubAllGlobals();
    expect(JSON.parse(String(writeText.mock.calls[0]?.[0]))).toEqual({
      error: '这个对话的历史记录打不开了。', error_detail: 'database is locked', turn_id: 't1',
    });
  });

  it.each([
    ['bare ❌', '❌'],
    ['❌ with trailing spaces', '❌   '],
    ['❌ + U+FE0F + trailing spaces', '❌\uFE0F  '],
  ])('omits the · separator when nothing follows %s', (_caseName, text) => {
    expect(pillText(failed, {}, { text })).toBe('中断了');
  });

  it.each([
    ['plain notify / reminder', {}, {}, 'notify', 'agent', 'agent', '通知 · ❌ 记得检查'],
    ['replayed failure', { ...failed, replayed: true }, {}, 'notify', 'agent', 'agent', '通知 · ❌ 记得检查'],
    ['detached failure', { ...failed, detached: true }, {}, 'notify', 'agent', 'agent', '通知 · ❌ 记得检查'],
    ['workspace notice', failed, { failure_source: { session_id: 'ses_other' } }, 'notify', 'agent', 'agent', '通知 · ❌ 记得检查'],
    ['Vault notice', { source_actor: 'vault:v1' }, {}, 'notify', 'harness', 'harness', '来自 Vault · ❌ 记得检查'],
    ['quota notice during Find', failed, { quota_notice: { source: 'openai', waiting: true, reset_at: null } }, 'notify', 'agent', 'agent', '通知 · ❌ 记得检查'],
    ['backend_failure without turn_id', { event: 'backend_failure', failure_id: 'turn:t1' }, {}, 'notify', 'agent', 'agent', '通知 · ❌ 记得检查'],
  ])('keeps leading ❌ untouched on %s', (name, metadata, content, type, author, source, expected) => {
    expect(
      pillText(metadata, content, {
        text: '❌ 记得检查',
        findQuery: name === 'quota notice during Find' ? '记得检查' : undefined,
        type: type as WorkbenchMessage['type'],
        author: author as WorkbenchMessage['author'],
        source,
      }),
    ).toBe(expected);
  });

  it('keeps in-chat Find marks aligned on words and never points at a stripped leading ❌', () => {
    const singleCross = '❌ 这个对话的历史记录坏了。';
    const { container: wordView, message: wordMsg } = draw(failed, {}, {
      text: singleCross,
      findQuery: '历史记录',
      findActiveOccurrence: 0,
    });
    expect(buildLocalFindMatches([wordMsg], '历史记录', false)).toEqual([{ message_id: 'end', count: 1 }]);
    expect(wordView.querySelector('[data-message-id="end"] .break-words')?.textContent).toBe('中断了 · 这个对话的历史记录坏了。');
    expect(wordView.querySelector('mark[data-chat-find-mark="active"]')?.textContent).toBe('历史记录');
    cleanup();

    const { container: noCrossView, message: noCrossMsg } = draw(failed, {}, {
      text: singleCross,
      findQuery: '❌',
      findActiveOccurrence: 0,
    });
    expect(buildLocalFindMatches([noCrossMsg], '❌', false)).toEqual([]);
    expect(noCrossView.querySelectorAll('mark')).toHaveLength(0);
    cleanup();

    const innerCross = '❌ 第一句 ❌ 第二句';
    const { container: innerView, message: innerMsg } = draw(failed, {}, {
      text: innerCross,
      findQuery: '❌',
      findActiveOccurrence: 0,
    });
    expect(buildLocalFindMatches([innerMsg], '❌', false)).toEqual([{ message_id: 'end', count: 1 }]);
    const marks = innerView.querySelectorAll('mark');
    expect(marks).toHaveLength(1);
    expect(marks[0].getAttribute('data-chat-find-mark')).toBe('active');
    expect(marks[0].textContent).toBe('❌');
  });
});

describe('model subscription sign-in expired notice', () => {
  function ModelsLanding() {
    return <output data-testid="models-location">{useLocation().pathname + useLocation().search}</output>;
  }

  function renderNotice(metadata: Record<string, unknown>, text: string, lang: 'zh' | 'en' = 'zh') {
    const localI18n = createInstance();
    void localI18n.use(initReactI18next).init({
      lng: lang,
      resources: { zh: { translation: zh }, en: { translation: en } },
      interpolation: { escapeValue: false },
    });
    const message = {
      id: 'auth-exp', scope_id: null, session_id: 'ses-workspace-notices', platform: 'avibe', author: 'agent', type: 'notify', source: 'agent',
      author_id: null, author_name: null, native_message_id: 'model-auth-expired:test', parent_native_message_id: null,
      text, content: {}, metadata,
      created_at: '2026-12-28T03:00:00Z', updated_at: '2026-12-28T03:00:00Z', delivered_at: null, read_at: null,
    } as WorkbenchMessage;
    return render(
      <I18nextProvider i18n={localI18n}>
        <ToastProvider>
          <MemoryRouter initialEntries={['/chat/ses-workspace-notices']}>
            <InstanceAuthorizationProvider session={normalizeSessionInfo({ remote: false })}>
              <Routes>
                <Route path="/chat/:sessionId" element={<MessageRow message={message} messageFontSize={13} onFailureRetry={async () => true} />} />
                <Route path="/settings/models" element={<ModelsLanding />} />
              </Routes>
            </InstanceAuthorizationProvider>
          </MemoryRouter>
        </ToastProvider>
      </I18nextProvider>,
    );
  }

  it('draws 通知 and 打开「模型」页 for one source, with no 中断了 and no 重试', () => {
    const { container } = renderNotice(
      { event: 'model_auth_expired', failure_next_step: 'models', failure_source_id: 'src-claude' },
      'Claude Pro 的登录过期了，重新登录后才能用。',
      'zh',
    );
    expect(container.querySelector('[data-message-id="auth-exp"] .font-semibold')?.textContent).toBe('通知');
    expect(container.textContent).not.toContain('中断了');
    expect(screen.queryByRole('button', { name: '重试' })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: '打开「模型」页' }));
    expect(screen.getByTestId('models-location').textContent).toBe('/settings/models?source=src-claude');
  });

  it('draws Notify and Open Models for several sources without a source query, and no Retry or Interrupted', () => {
    const { container } = renderNotice(
      { event: 'model_auth_expired', failure_next_step: 'models' },
      'The sign-ins for Claude, Codex and Gemini have expired. Sign in again to use them.',
      'en',
    );
    expect(container.querySelector('[data-message-id="auth-exp"] .font-semibold')?.textContent).toBe('Notify');
    expect(container.textContent).not.toContain('Interrupted');
    expect(screen.queryByRole('button', { name: 'Retry' })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Open Models' }));
    expect(screen.getByTestId('models-location').textContent).toBe('/settings/models');
  });
});
