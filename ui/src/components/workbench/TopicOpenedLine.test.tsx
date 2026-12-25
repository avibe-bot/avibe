// @vitest-environment jsdom
import { cleanup, render, screen } from '@testing-library/react';
import { createInstance } from 'i18next';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, expect, it } from 'vitest';

import type { WorkbenchMessage } from '../../context/ApiContext';
import { InstanceAuthorizationProvider } from '../../context/InstanceAuthorizationProvider';
import { ToastProvider } from '../../context/ToastProvider';
import en from '../../i18n/en.json';
import zh from '../../i18n/zh.json';
import { isFoldableNoticeRow } from '../../lib/noticeGroups';
import { normalizeSessionInfo } from '../../lib/sessionInfo';
import { MessageRow } from './ChatMessageRow';

afterEach(cleanup);

const line = (reference: Record<string, unknown>): WorkbenchMessage => ({
  id: 'bot-profile:msg_1', scope_id: null, session_id: 'ses_guancha', platform: 'avibe', author: 'system', type: 'notify',
  source: null, author_id: null, author_name: null, native_message_id: null, parent_native_message_id: null,
  text: '开了新话题', content: { references: [{ kind: 'session', session_id: 'topk7m2x9qf4c', ...reference }] },
  metadata: { event: 'topic_opened', topic_id: 'topk7m2x9qf4c' },
  created_at: '2026-12-26T00:55:00Z', updated_at: '2026-12-26T00:55:00Z', delivered_at: null, read_at: null,
} as unknown as WorkbenchMessage);

function show(message: WorkbenchMessage, lng: string) {
  const i18n = createInstance();
  void i18n.use(initReactI18next).init({
    lng, resources: { en: { translation: en }, zh: { translation: zh } }, interpolation: { escapeValue: false },
  });
  return render(
    <I18nextProvider i18n={i18n}><ToastProvider><MemoryRouter>
      <InstanceAuthorizationProvider session={normalizeSessionInfo({ remote: false })}>
        <MessageRow message={message} messageFontSize={13} />
      </InstanceAuthorizationProvider>
    </MemoryRouter></ToastProvider></I18nextProvider>,
  ).container.querySelector('[data-topic-opened]');
}

it.each([['zh', '开了新话题「画画 <b>」'], ['en', 'Opened a new topic: 画画 <b>']])('leads into the topic by its title (%s)', (lng, text) => {
  const row = show(line({ title: '画画 <b>', openable: true }), lng);
  expect(row?.textContent).toContain(text);
  expect(screen.getByRole('link', { name: '画画 <b>' }).getAttribute('href')).toBe('/chat/topk7m2x9qf4c');
  expect(row?.querySelector('svg')).toBeNull();
});

it('names nothing to somebody who may not read the topic, and stands alone among notices', () => {
  const message = line({ openable: false });
  expect(show(message, 'zh')?.textContent).toMatch(/^开了新话题\d/);
  expect(screen.queryByRole('link')).toBeNull();
  expect(isFoldableNoticeRow(message)).toBe(false);
});
