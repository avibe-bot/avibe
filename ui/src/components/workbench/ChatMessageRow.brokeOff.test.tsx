// @vitest-environment jsdom
import { afterEach, describe, expect, it } from 'vitest';
import { cleanup, render } from '@testing-library/react';
import { createInstance } from 'i18next';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { MemoryRouter } from 'react-router-dom';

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
