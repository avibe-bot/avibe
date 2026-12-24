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
import { InboxCard } from './InboxCard';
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

const card = (project: string | null) => {
  const session: InboxSession = {
    session_id: 's', scope_id: null, project_id: project, project_name: project, title: 'Plan the trip',
    last_activity_at: '2026-11-06T07:50:00Z', last_message_author: 'agent', replied: false,
    preview_text: '', preview_at: null, unread_count: 0, unread: false,
  };
  return (
    <InboxCard
      session={session} unread={0} quiet={false} inBotSection={false} bot={undefined} botLabel="" canChat minute={0}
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
/** What stands before the chat's title in a card or a hit's header. */
const before = (container: HTMLElement) => container.textContent!.split('Plan the trip')[0];

it.each([
  ['an Inbox card', card, 'avibe·'],
  ['a search hit', hit, '— · '],
])('%s names no project for a topic in none', (_what, element, today) => {
  expect(before(draw(false, element(null)))).toBe(today);
  const bare = draw(true, element(null));
  expect(before(bare)).toBe('');
  expect(bare.querySelector('.lucide-folder')).toBeNull();
  // One in a project is drawn as ever.
  expect(before(draw(true, element('Garden')))).toBe(before(draw(false, element('Garden'))));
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
