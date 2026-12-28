// @vitest-environment jsdom
import { cleanup, render, screen } from '@testing-library/react';
import { createInstance } from 'i18next';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, expect, it } from 'vitest';

import type { Bot, WorkbenchMessage } from '../../context/ApiContext';
import { BotsContext, type BotsState } from '../../context/BotsContext';
import { InstanceAuthorizationProvider } from '../../context/InstanceAuthorizationProvider';
import { ToastProvider } from '../../context/ToastProvider';
import en from '../../i18n/en.json';
import zh from '../../i18n/zh.json';
import { isFoldableNoticeRow } from '../../lib/noticeGroups';
import { normalizeSessionInfo } from '../../lib/sessionInfo';
import { MessageRow } from './ChatMessageRow';

afterEach(cleanup);

const makeLine = (options: {
  event?: 'topic_opened' | 'topic_ended';
  title?: string;
  actor?: WorkbenchMessage['topic_actor'];
  text?: string;
}): WorkbenchMessage => ({
  id: 'bot-profile:msg_1',
  scope_id: null,
  session_id: 'ses_product',
  platform: 'avibe',
  author: 'system',
  type: 'notify',
  source: null,
  author_id: null,
  author_name: null,
  native_message_id: null,
  parent_native_message_id: null,
  text: options.text ?? (options.event === 'topic_ended' ? '结束了话题' : '开了新话题'),
  content: {
    references: options.title
      ? [{ kind: 'session', session_id: 'topk7m2x9qf4c', title: options.title, openable: true }]
      : [],
  },
  metadata: { event: options.event ?? 'topic_opened' },
  ...(options.actor !== undefined ? { topic_actor: options.actor } : {}),
  created_at: '2026-12-26T00:55:00Z',
  updated_at: '2026-12-26T00:55:00Z',
  delivered_at: null,
  read_at: null,
} as unknown as WorkbenchMessage);

const botsState = (bots: Bot[] = []): BotsState => ({
  bots,
  loaded: true,
  canManage: true,
  mainBotUnavailable: null,
  refresh: async () => undefined,
  reorder: async () => undefined,
  displayName: (b: Bot) => b.display_name,
});

function show(message: WorkbenchMessage, lng: string, bots: Bot[] = []) {
  const i18n = createInstance();
  void i18n.use(initReactI18next).init({
    lng,
    resources: { en: { translation: en }, zh: { translation: zh } },
    interpolation: { escapeValue: false },
  });
  return render(
    <I18nextProvider i18n={i18n}>
      <ToastProvider>
        <MemoryRouter>
          <InstanceAuthorizationProvider session={normalizeSessionInfo({ remote: false })}>
            <BotsContext.Provider value={botsState(bots)}>
              <MessageRow message={message} messageFontSize={13} />
            </BotsContext.Provider>
          </InstanceAuthorizationProvider>
        </MemoryRouter>
      </ToastProvider>
    </I18nextProvider>,
  ).container.querySelector('[data-topic-opened], [data-topic-ended]');
}

it.each([
  ['zh', '开了新话题「画画 <b>」'],
  ['en', 'Opened a new topic: 画画 <b>'],
])('keeps legacy pre-actor opened line wording (%s)', (lng, text) => {
  const row = show(makeLine({ title: '画画 <b>' }), lng);
  expect(row?.textContent).toContain(text);
  expect(screen.getByRole('link', { name: '画画 <b>' }).getAttribute('href')).toBe('/chat/topk7m2x9qf4c');
  expect(row?.querySelector('svg')).toBeNull();
});

it.each([
  ['zh', 'topic_opened' as const, { kind: 'partner' as const, handle: 'product', name: '产品伙伴' }, '产品伙伴开了话题「画画」'],
  ['zh', 'topic_opened' as const, { kind: 'you' as const }, '你开了话题「画画」'],
  ['zh', 'topic_opened' as const, { kind: 'person' as const, name: 'Alex' }, 'Alex开了话题「画画」'],
  ['zh', 'topic_ended' as const, { kind: 'you' as const }, '你结束了话题「画画」'],
  ['zh', 'topic_ended' as const, { kind: 'person' as const, name: 'Alex' }, 'Alex结束了话题「画画」'],
  ['en', 'topic_opened' as const, { kind: 'partner' as const, handle: 'product', name: 'Product' }, 'Product opened 画画'],
  ['en', 'topic_opened' as const, { kind: 'you' as const }, 'You opened 画画'],
  ['en', 'topic_ended' as const, { kind: 'you' as const }, 'You ended 画画'],
  ['en', 'topic_ended' as const, { kind: 'person' as const, name: 'Alex' }, 'Alex ended 画画'],
])('renders actor-attributed opened and ended lines (%s %s %o)', (lng, event, actor, expected) => {
  const row = show(makeLine({ event, title: '画画', actor }), lng);
  expect(row?.textContent).toContain(expected);
  expect(screen.getByRole('link', { name: '画画' }).getAttribute('href')).toBe('/chat/topk7m2x9qf4c');
});

it('uses live partner display name from BotsContext when partner was renamed', () => {
  const renamedBot = {
    handle: 'product',
    display_name: '产品总监',
    avatar: null,
    builtin: false,
    session_id: 'ses_product',
    created_at: '2026-12-01T00:00:00Z',
  } as Bot;
  const row = show(
    makeLine({ event: 'topic_opened', title: '新功能', actor: { kind: 'partner', handle: 'product', name: '旧名' } }),
    'zh',
    [renamedBot],
  );
  expect(row?.textContent).toContain('产品总监开了话题「新功能」');
});

it('names no topic title or link to somebody who may not read the topic, and never folds into notice groups', () => {
  const legacyPrivate = makeLine({});
  expect(show(legacyPrivate, 'zh')?.textContent).toMatch(/^开了新话题\d/);
  expect(screen.queryByRole('link')).toBeNull();
  expect(isFoldableNoticeRow(legacyPrivate)).toBe(false);
  cleanup();

  const actorPrivateEnded = makeLine({ event: 'topic_ended', actor: { kind: 'person', name: 'Alex' } });
  expect(show(actorPrivateEnded, 'en')?.textContent).toContain('Alex ended a topic');
  expect(screen.queryByRole('link')).toBeNull();
  expect(isFoldableNoticeRow(actorPrivateEnded)).toBe(false);
});
