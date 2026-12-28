// @vitest-environment jsdom
import { afterEach, describe, expect, it } from 'vitest';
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
import { MessageRow } from './ChatMessageRow';

const i18n = createInstance();
void i18n.use(initReactI18next).init({
  lng: 'zh', resources: { zh: { translation: zh } }, interpolation: { escapeValue: false },
});

afterEach(cleanup);

const draw = (metadata: Record<string, unknown>, content: Record<string, unknown> = {}) => {
  const message = {
    id: 'end', scope_id: null, session_id: 'ses_release', platform: 'avibe', author: 'agent', type: 'notify', source: 'agent',
    author_id: null, author_name: null, native_message_id: null, parent_native_message_id: null,
    text: '和模型的连接断了。', content, metadata,
    created_at: '2026-12-25T06:00:00Z', updated_at: '2026-12-25T06:00:00Z', delivered_at: null, read_at: null,
  } as WorkbenchMessage;
  const { container } = render(
    <I18nextProvider i18n={i18n}>
      <ToastProvider>
        <MemoryRouter>
          <InstanceAuthorizationProvider session={normalizeSessionInfo({ remote: false })}>
            <MessageRow message={message} messageFontSize={13} onFailureRetry={async () => true} />
          </InstanceAuthorizationProvider>
        </MemoryRouter>
      </ToastProvider>
    </I18nextProvider>,
  );
  return container;
};
const label = (...args: Parameters<typeof draw>) => draw(...args).querySelector('[data-message-id="end"] .font-semibold')?.textContent;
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
