/** @vitest-environment jsdom */
// His words in a topic whose work failed say that they got no answer, and the whole line leads to the card in the main chat
// (ui/design: chat/topic-unsent). It goes with the first answer, before the instance has said so.
import { createRef, type ComponentProps, type MutableRefObject } from 'react';
import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { createInstance } from 'i18next';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { MemoryRouter } from 'react-router-dom';

import en from '../../i18n/en.json';
import zh from '../../i18n/zh.json';
import type { WorkbenchMessage, WorkbenchSession } from '../../context/ApiContext';
import { InstanceAuthorizationProvider } from '../../context/InstanceAuthorizationProvider';
import { ToastProvider } from '../../context/ToastProvider';
import { patchReadProvenance } from '../../lib/messageRevision';
import { normalizeSessionInfo } from '../../lib/sessionInfo';

vi.mock('../../context/ApiContext', () => ({ useApi: () => ({}) }));
vi.mock('../../context/BotsContext', () => ({ useBots: () => ({ botForSession: () => undefined, botForHandle: () => undefined, displayName: () => '', statusBySession: {} }) }));
vi.mock('../../context/WindowManagerContext', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../context/WindowManagerContext')>()),
  useWindowManager: () => ({ focusedId: null, focusCanvas: vi.fn() }),
}));
vi.mock('../../lib/useIsDesktop', () => ({ isDesktopViewport: () => false, useIsDesktop: () => false }));

import { Transcript } from './ChatTranscript';

const i18n = createInstance();
void i18n.use(initReactI18next).init({
  lng: 'zh', fallbackLng: 'en', resources: { en: { translation: en }, zh: { translation: zh } }, interpolation: { escapeValue: false },
});

vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} });
afterEach(cleanup);

const TOPIC = 'topk7m2x9qf4c';
const at = (minute: number) => `2026-12-24T12:0${minute}:00Z`;
const row = (id: string, minute: number, over: Partial<WorkbenchMessage>): WorkbenchMessage => ({
  id, scope_id: null, session_id: TOPIC, platform: 'avibe', author: 'user', type: 'user', source: 'user', author_id: null, author_name: null,
  native_message_id: null, parent_native_message_id: null, text: `Words of ${id}`, content: {}, metadata: {}, created_at: at(minute),
  updated_at: at(minute), delivered_at: null, read_at: at(minute), ...over,
});
const his = row('msg_his', 1, { unanswered: { session_id: 'ses_main', message_id: 'msg_card' } });
const answer = row('msg_answer', 2, { author: 'agent', type: 'result', source: 'agent', author_name: 'vibey' });

type TranscriptProps = ComponentProps<typeof Transcript>;

function shows(messages: WorkbenchMessage[]) {
  const followingTailRef = createRef<boolean>() as MutableRefObject<boolean>;
  followingTailRef.current = true;
  const props = {
    messages,
    session: {
      id: TOPIC, scope_id: null, project_id: null, title: 'A topic', visibility: 'topic', partner: 'main', agent_id: null, agent_name: null,
      agent_backend: null, agent_variant: null, model: null, reasoning_effort: null, status: 'active', pinned: false, agent_status: 'idle',
      workdir: null, native_session_id: null, created_at: at(0), updated_at: at(0), last_active_at: at(0), metadata: {},
    } as unknown as WorkbenchSession,
    agentDisplayName: 'Vibey', working: false, hasOlder: false, loadingOlder: false, historyGap: false, needsLatestReload: false,
    onLoadOlder: vi.fn().mockResolvedValue(true), onReloadLatest: vi.fn().mockResolvedValue(true), jumpTarget: null, onJumpHandled: vi.fn(),
    highlightedId: null, messageFontSize: 13, onQuickReply: vi.fn(), onFailureRetry: vi.fn(), onQuotaContinuationSettled: vi.fn(),
    provisionRequestsByMessage: new Map(), onVaultRequestResolved: vi.fn(), onQuoteSelection: vi.fn(), onAskInNewSession: vi.fn(),
    readOnly: false, followingTailRef,
  } as TranscriptProps;
  render(
    <I18nextProvider i18n={i18n}><ToastProvider><MemoryRouter>
      <InstanceAuthorizationProvider session={normalizeSessionInfo({ remote: false })}><Transcript {...props} /></InstanceAuthorizationProvider>
    </MemoryRouter></ToastProvider></I18nextProvider>,
  );
  return screen.queryAllByRole('link', { name: '这条没有得到回答，原因在主对话里' });
}

it('leads from his words to the card in the main chat', () => {
  const [line, ...more] = shows([row('msg_before', 0, {}), his]);
  expect(more).toEqual([]);
  expect(line.getAttribute('href')).toBe('/chat/ses_main?msg=msg_card');
  expect(line.closest('[data-message-id]')?.getAttribute('data-message-id')).toBe('msg_his');
});

it('goes with an answer, and stays when he only writes again', () => {
  expect(shows([his, answer])).toEqual([]);
  cleanup();
  expect(shows([his, row('msg_again', 2, {})])).toHaveLength(1);
});

it('comes and goes with what a later read says of the row', () => {
  const plain = { ...his, unanswered: undefined };
  expect(patchReadProvenance(plain, his).unanswered).toEqual(his.unanswered);
  expect(patchReadProvenance(his, plain).unanswered).toBeUndefined();
});
