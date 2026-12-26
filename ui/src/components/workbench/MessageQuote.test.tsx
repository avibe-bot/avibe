/** @vitest-environment jsdom */
import { createRef, type ComponentProps, type MutableRefObject } from 'react';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { createInstance } from 'i18next';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { MemoryRouter } from 'react-router-dom';

import zh from '../../i18n/zh.json';
import type { WorkbenchMessage, WorkbenchSession } from '../../context/ApiContext';
import { InstanceAuthorizationProvider } from '../../context/InstanceAuthorizationProvider';
import { ToastProvider } from '../../context/ToastProvider';
import { applyMessageUpdateById } from '../../lib/messageRevision';
import { normalizeSessionInfo } from '../../lib/sessionInfo';
import { mergeById } from '../../lib/transcriptOrder';

vi.mock('../../context/ApiContext', () => ({ useApi: () => ({}) }));
vi.mock('../../context/BotsContext', () => ({
  useBots: () => ({ botForSession: () => undefined, displayName: () => '' }),
}));
vi.mock('../../context/WindowManagerContext', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../context/WindowManagerContext')>()),
  useWindowManager: () => ({ focusedId: null, focusCanvas: vi.fn() }),
}));
vi.mock('../../lib/useIsDesktop', () => ({ isDesktopViewport: () => false, useIsDesktop: () => false }));

import { Transcript } from './ChatTranscript';

const i18n = createInstance();
void i18n.use(initReactI18next).init({
  lng: 'zh', fallbackLng: 'zh', resources: { zh: { translation: zh } }, interpolation: { escapeValue: false },
});

const at = (second: number) => `2026-12-26T12:00:${String(second).padStart(2, '0')}Z`;
const row = (id: string, second: number, over: Partial<WorkbenchMessage>): WorkbenchMessage => ({
  id, scope_id: null, session_id: 'ses_quote', platform: 'avibe', author: 'user', type: 'user', source: 'user',
  author_id: null, author_name: null, native_message_id: null, parent_native_message_id: null, text: `Words of ${id}`,
  content: {}, metadata: {}, created_at: at(second), updated_at: at(second), delivered_at: null, read_at: null, ...over,
});
const his = (id: string, second: number) => row(id, second, {});
const its = (id: string, second: number, answers?: string, over: object = {}) => row(id, second, {
  author: 'agent', type: 'result', source: 'agent',
  ...(answers ? { quote: { message_id: answers, number: 7, author: 'user', author_name: null, at: at(1), state: 'ok', text: `Words of ${answers}`, answers: true, ...over } } : {}),
});

type TranscriptProps = ComponentProps<typeof Transcript>;

function open(messages: WorkbenchMessage[], over: Partial<TranscriptProps> = {}) {
  const followingTailRef = createRef<boolean>() as MutableRefObject<boolean>;
  followingTailRef.current = true;
  const props: TranscriptProps = {
    messages,
    session: {
      id: 'ses_quote', scope_id: null, project_id: null, title: 'Quote', agent_id: null, agent_name: 'vibey', agent_backend: 'vibey',
      agent_variant: null, model: null, reasoning_effort: null, status: 'active', pinned: false, agent_status: 'idle', workdir: null,
      native_session_id: null, created_at: at(0), updated_at: at(0), last_active_at: at(0), metadata: {},
    } as WorkbenchSession,
    agentDisplayName: 'Vibey', working: false, hasOlder: false, loadingOlder: false, historyGap: false,
    onLoadOlder: vi.fn().mockResolvedValue(true), needsLatestReload: false, onReloadLatest: vi.fn().mockResolvedValue(true),
    jumpTarget: null, onJumpHandled: vi.fn(), highlightedId: null, messageFontSize: 13, onQuickReply: vi.fn(),
    onFailureRetry: vi.fn(), onQuotaContinuationSettled: vi.fn(), provisionRequestsByMessage: new Map(),
    onVaultRequestResolved: vi.fn(), onQuoteSelection: vi.fn(), onAskInNewSession: vi.fn(), readOnly: false, followingTailRef, ...over,
  };
  const page = (next: Partial<TranscriptProps>) => (
    <I18nextProvider i18n={i18n}>
      <ToastProvider>
        <MemoryRouter>
          <InstanceAuthorizationProvider session={normalizeSessionInfo({ remote: false })}>
            <Transcript {...props} {...next} />
          </InstanceAuthorizationProvider>
        </MemoryRouter>
      </ToastProvider>
    </I18nextProvider>
  );
  const view = render(page({}));
  return {
    session: props.session,
    show: (next: WorkbenchMessage[], more: Partial<TranscriptProps> = {}) => view.rerender(page({ messages: next, ...more })),
    /** The bubbles that show what they answer. */
    quoting: () => Array.from(view.container.querySelectorAll('[data-message-quote]'), (each) => (
      each.closest('[data-message-id]')?.getAttribute('data-message-id'))),
  };
}

beforeEach(() => {
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} });
  vi.stubGlobal('CSS', { escape: (value: string) => value });
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe('what a message answers', () => {
  it('stands on an answer only when something is between the two', () => {
    const page = open([his('one', 1), its('right below', 2, 'one'), his('two', 3), its('late', 4, 'one'), its('free', 5)]);
    expect(page.quoting()).toEqual(['late']);
    expect(document.querySelector('[data-message-quote]')?.textContent).toBe('Words of one');
  });

  it('always stands where somebody chose it', () => {
    const page = open([his('one', 1), its('right below', 2, 'one', { answers: undefined })]);
    expect(page.quoting()).toEqual(['right below']);
  });

  it('leads to the message, and one button leads back once', () => {
    const goTo = vi.fn();
    open([his('one', 1), his('two', 2), its('late', 3, 'one')], { onGoToMessage: goTo });
    fireEvent.click(document.querySelector('[data-message-quote]')!);
    expect(goTo).toHaveBeenLastCalledWith('one');
    fireEvent.click(screen.getByRole('button', { name: '回到刚才' }));
    expect(goTo).toHaveBeenLastCalledWith('late');
    expect(screen.queryByRole('button', { name: '回到刚才' })).toBeNull();
  });

  it('says that the message was taken back, and leads nowhere', () => {
    const goTo = vi.fn();
    open([his('one', 1), his('two', 2), its('late', 3, 'one', { state: 'withdrawn', text: undefined })], { onGoToMessage: goTo });
    const quote = document.querySelector<HTMLButtonElement>('[data-message-quote]')!;
    expect(quote.textContent).toBe('已撤回');
    fireEvent.click(quote);
    expect(goTo).not.toHaveBeenCalled();
  });

  it('hides words that are taken back while the page is open, whether their own row is loaded or not', () => {
    const taken = row('one', 1, { withdrawn: true, text: '' });
    const answer = its('late', 3, 'one');
    for (const rows of [[his('one', 1), his('two', 2), answer], [his('two', 2), answer]]) {
      const quote = applyMessageUpdateById(rows, taken).find((each) => each.id === 'late')?.quote;
      expect(quote).toMatchObject({ message_id: 'one', state: 'withdrawn' });
      expect(quote?.text).toBeUndefined();
    }
    // An older frame of the same message, landing late, takes nothing back.
    const current = [row('one', 1, { revision: 3 }), his('two', 2), answer];
    expect(applyMessageUpdateById(current, { ...taken, revision: 2 })).toBe(current);
  });

  it('learns it from the next read when the page missed the event, and does not unlearn it from an older one', () => {
    const answer = its('late', 3, 'one');
    const gone = its('late', 3, 'one', { state: 'withdrawn', text: undefined });
    const after = mergeById([answer], [gone]);
    expect(after[0].quote?.state).toBe('withdrawn');
    expect(mergeById(after, [answer])[0].quote?.state).toBe('withdrawn');
  });
});
