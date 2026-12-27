/* @vitest-environment jsdom */
import { act, cleanup, render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, describe, expect, it, vi } from 'vitest';

import type { InboxSession, WorkbenchMessage } from '@/context/ApiContext';
import { WorkbenchProjectsActionsContext, type WorkbenchProjectsActions } from '@/context/WorkbenchProjectsContext';
import { seenChats } from '@/lib/seenChats';
import type { TopicRowData } from '@/lib/topicList/types';

vi.mock('react-i18next', () => ({ useTranslation: () => ({ t: (key: string) => key }) }));

import { InboxRow } from '../InboxRow';
import { SidebarTopicRow } from './SidebarTopicRow';
import { TopicRow } from './TopicRow';

const topic = (over: Partial<TopicRowData> = {}) => ({
  id: 'top_tea', scope_id: 'avibe::topic::top_tea', project_id: null, title: 'Which tea', agent_id: null, agent_name: null, agent_backend: 'vibey', agent_variant: null,
  model: null, reasoning_effort: null, status: 'active', pinned: false, agent_status: 'idle', workdir: null, native_session_id: null, created_at: '2026-12-20T00:00:00Z',
  updated_at: '2026-12-20T00:00:00Z', last_active_at: '2026-12-20T00:00:00Z', partner: null, sentence: null, sorted_at: '2026-12-20T00:00:00Z',
  capabilities: { can_chat: true, can_move: true, can_edit: true }, ...over,
} as unknown as TopicRowData);
const inbox = { session_id: 'top_tea', title: 'Which tea', unread_count: 0, unread: false, last_activity_at: '2026-12-20T00:00:00Z', summary: { text: 'Green' }, preview_text: 'Green' } as unknown as InboxSession;
const t = ((key: string) => key) as never;

const rows = {
  'a topic on the phone': (unread: number, over = {}) => <TopicRow topic={topic(over)} unread={unread} />,
  'a topic in the sidebar': (unread: number, over = {}) => (
    <SidebarTopicRow topic={topic(over)} unread={unread} inGroup={false} canManageMetadata onNavigate={() => undefined} onMenu={() => undefined} />
  ),
  'a row of the Inbox': (unread: number) => (
    <InboxRow session={inbox} unread={unread} quiet={false} bot={undefined} botLabel="" canMark finePointer minute={0} t={t} onOpen={() => undefined} />
  ),
};
const show = (row: React.ReactElement) => render(
  <WorkbenchProjectsActionsContext.Provider value={{} as WorkbenchProjectsActions}><MemoryRouter>{row}</MemoryRouter></WorkbenchProjectsActionsContext.Provider>,
);
const eyes = () => document.querySelector<HTMLElement>('[data-seen-in-row]');
const seen = (over: Partial<WorkbenchMessage> = {}) => act(() => seenChats.hear({
  id: 'his', session_id: 'top_tea', author: 'user', type: 'user', created_at: '2026-12-27T08:00:00Z', seen_at: '2026-12-27T08:00:01.000000Z', ...over,
} as WorkbenchMessage));

describe.each(Object.entries(rows))('the one place at the end of %s', (name, row) => {
  afterEach(() => {
    cleanup();
    seenChats.clear();
  });

  it('has the eyes while they stand in the chat, live, and nothing without them', () => {
    show(row(0));
    expect(eyes()).toBeNull();
    seen();
    expect(eyes()?.querySelector<HTMLElement>('[data-drawing]')?.style.width).toBe(name.includes('sidebar') ? '14px' : '16px');
    seen({ seen_over: true });
    expect(eyes()).toBeNull();
  });

  it('has the count alone where something is unread', () => {
    seen();
    show(row(2));
    expect(eyes()).toBeNull();
    expect(document.querySelector('[data-unread-count]')?.textContent).toBe('2');
  });

  it('says the words of the chat to a screen reader', () => {
    seen();
    show(row(0));
    const link = screen.queryByRole('link');
    expect(link?.getAttribute('aria-label')?.includes('chat.seen') || eyes()?.getAttribute('aria-label') === 'chat.seen').toBe(true);
  });

  if (name.includes('topic')) it('has the pin before it', () => {
    seen();
    show(row(0, { pinned: true }));
    const line = eyes()!.parentElement!;
    expect(line.lastElementChild).toBe(eyes());
    expect(line.children.length).toBeGreaterThan(1);
  });
});
