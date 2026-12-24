// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen } from '@testing-library/react';
import { createInstance } from 'i18next';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { MemoryRouter } from 'react-router-dom';

import en from '../../i18n/en.json';
import zh from '../../i18n/zh.json';
import type { WorkbenchMessage } from '../../context/ApiContext';
import { InstanceAuthorizationProvider } from '../../context/InstanceAuthorizationProvider';
import { ToastProvider } from '../../context/ToastProvider';
import { groupHarnessRuns } from '../../lib/harnessGroups';
import { groupNoticeRuns } from '../../lib/noticeGroups';
import { normalizeSessionInfo } from '../../lib/sessionInfo';
import { MessageRow } from './ChatMessageRow';

function makeI18n(lng: 'zh' | 'en' = 'zh') {
  const inst = createInstance();
  void inst.use(initReactI18next).init({
    lng,
    fallbackLng: 'en',
    resources: { en: { translation: en }, zh: { translation: zh } },
    interpolation: { escapeValue: false },
  });
  return inst;
}

function makeMessage(over: Partial<WorkbenchMessage> = {}): WorkbenchMessage {
  return {
    id: 'msg_1',
    scope_id: null,
    session_id: 'ses_release',
    platform: 'avibe',
    author: 'system',
    type: 'notify',
    source: 'system',
    author_id: null,
    author_name: null,
    native_message_id: null,
    parent_native_message_id: null,
    text: '发布负责人把名字从「测试」改成了「发布负责人」',
    content: {},
    metadata: { event: 'bot_profile_changed' },
    created_at: new Date(2026, 11, 24, 14, 5, 0).toISOString(),
    updated_at: new Date(2026, 11, 24, 14, 5, 0).toISOString(),
    delivered_at: null,
    read_at: null,
    ...over,
  };
}

afterEach(() => {
  cleanup();
});

describe('ChatMessageRow: bot_profile_changed quiet notice', () => {
  it('renders server text as small muted copy with no bell, no notify label, and no buttons', () => {
    const i18n = makeI18n('zh');
    const session = normalizeSessionInfo({ remote: false });
    const message = makeMessage();

    const { container } = render(
      <I18nextProvider i18n={i18n}>
        <ToastProvider>
          <MemoryRouter>
            <InstanceAuthorizationProvider session={session}>
              <MessageRow message={message} messageFontSize={13} />
            </InstanceAuthorizationProvider>
          </MemoryRouter>
        </ToastProvider>
      </I18nextProvider>,
    );

    const row = container.querySelector('[data-bot-profile-changed]');
    expect(row).not.toBeNull();
    expect(screen.getByText('发布负责人把名字从「测试」改成了「发布负责人」')).toBeTruthy();
    expect(screen.queryByText(zh.chat.notifyLabel)).toBeNull();
    expect(container.querySelector('svg')).toBeNull();
    expect(screen.queryByRole('button')).toBeNull();
  });

  it('does not fold a preceding failure notice, keeping 重试 visible', () => {
    const i18n = makeI18n('zh');
    const session = normalizeSessionInfo({ remote: false });
    const failed = makeMessage({
      id: 'msg_fail',
      author: 'agent',
      source: 'agent',
      text: '上一轮请求失败',
      metadata: { event: 'backend_failure', failure_id: 'turn:t1', turn_id: 't1' },
    });
    const changed = makeMessage({
      id: 'msg_changed',
      text: '一个会话换了头像',
    });

    const grouped = groupNoticeRuns(groupHarnessRuns([failed, changed], { hasOlder: false, hideHarness: true }));
    expect(grouped.every((item) => item.kind === 'message')).toBe(true);

    const onRetry = vi.fn(async () => true);
    render(
      <I18nextProvider i18n={i18n}>
        <ToastProvider>
          <MemoryRouter>
            <InstanceAuthorizationProvider session={session}>
              {grouped.map((item) =>
                item.kind === 'message' ? (
                  <MessageRow
                    key={item.message.id}
                    message={item.message}
                    messageFontSize={13}
                    onFailureRetry={item.message.id === failed.id ? onRetry : undefined}
                  />
                ) : null,
              )}
            </InstanceAuthorizationProvider>
          </MemoryRouter>
        </ToastProvider>
      </I18nextProvider>,
    );

    expect(screen.getByRole('button', { name: zh.chat.failureRetry.action })).toBeTruthy();
    expect(screen.getByText('一个会话换了头像')).toBeTruthy();
  });
});
