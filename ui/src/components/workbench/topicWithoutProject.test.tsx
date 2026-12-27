/* @vitest-environment jsdom */

import { cleanup, render } from '@testing-library/react';
import type { ReactElement } from 'react';
import type { TFunction } from 'i18next';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, expect, it, vi } from 'vitest';

import type { InboxSession, MessageSearchSession, WorkbenchSession } from '../../context/ApiContext';
import { InstanceAuthorizationContext } from '../../context/InstanceAuthorizationContext';
import type { WorkbenchProjectsTree } from '../../context/WorkbenchProjectsContext';
import { DENIED_INSTANCE_CAPABILITIES } from '../../lib/sessionInfo';
import { sessionOf, topicServer } from '../../lib/__fixtures__/topicServer';
import { listedSession } from './chatListSeed';
import { InboxRow } from './InboxRow';
import { SearchResultGroup } from './search/SearchResultGroup';

// A topic may stand in no project. The places that name a chat's project then say
// nothing, where they used to say something that is not one; with the topic list
// off they draw what they always drew.

vi.mock('react-i18next', () => ({ useTranslation: () => ({ t: (key: string) => key }) }));
afterEach(cleanup);

const draw = (topicList: boolean, element: ReactElement) => render(
  <InstanceAuthorizationContext.Provider
    value={{ remote: false, instanceKind: null, instanceRole: 'owner', capabilities: DENIED_INSTANCE_CAPABILITIES, topicList }}
  >
    <MemoryRouter>{element}</MemoryRouter>
  </InstanceAuthorizationContext.Provider>,
).container;

const rowEl = (project: string | null) => {
  const session: InboxSession = {
    session_id: 's', scope_id: null, project_id: project, project_name: project, title: 'Plan the trip',
    last_activity_at: '2026-11-06T07:50:00Z', last_message_author: 'agent',
    summary: null, preview_text: '', preview_at: null, unread_count: 0, unread: false,
  };
  return (
    <InboxRow
      session={session} unread={0} quiet={false} bot={undefined} botLabel="" canMark finePointer minute={0}
      t={((key: string) => key) as unknown as TFunction} onOpen={() => undefined} onMarkRead={() => undefined}
    />
  );
};
const hit = (project: string | null) => {
  const session: MessageSearchSession = {
    session_id: 's', title: 'Plan the trip', project_id: project, project_name: project, archived: false, matches: [],
  };
  return <SearchResultGroup session={session} />;
};
/** What stands before the chat's title in a hit's header. */
const before = (container: HTMLElement) => container.textContent!.split('Plan the trip')[0];

it('an Inbox row names no project when a conversation is in none, and shows Project after title otherwise', () => {
  const none = draw(true, rowEl(null));
  expect(none.querySelector('[data-inbox-place]')).toBeNull();
  expect(none.textContent).not.toContain('avibe');
  const named = draw(true, rowEl('Garden'));
  expect(named.querySelector('[data-inbox-place]')?.textContent).toBe(' · Garden');
});

it('a search hit names no project for a topic in none', () => {
  expect(before(draw(false, hit(null)))).toBe('— · ');
  const bare = draw(true, hit(null));
  expect(before(bare)).toBe('');
  expect(bare.querySelector('.lucide-folder')).toBeNull();
  expect(before(draw(true, hit('Garden')))).toBe(before(draw(false, hit('Garden'))));
});

it('a chat opened at the root starts from its row in the list, as one in a project does', () => {
  const server = topicServer({ projects: ['a'] });
  const rows: Record<string, WorkbenchSession[]> = {
    root: [sessionOf(server.put('r1', { agent_status: 'running' }))],
    a: [sessionOf(server.put('a1', { place: 'a' }))],
  };
  const tree = {
    projects: [{ id: 'a' }],
    sessionsOf: (place: string) => ({ sessions: rows[place] ?? null }),
  } as unknown as WorkbenchProjectsTree;
  expect(listedSession(tree, 'r1', null)?.agent_status).toBe('running');
  expect(listedSession(tree, 'a1', 'a')?.id).toBe('a1');
});
