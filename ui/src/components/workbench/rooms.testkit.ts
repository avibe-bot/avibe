import { beforeEach, describe } from 'vitest';

import type { WorkbenchSession } from '../../context/ApiContext';

// A partner is one person with many rooms. What the page does in its main chat it does in a topic with it, by the
// same code: a test of the one runs in both. Rows, drafts and requests name the room; the partner's work, queue and
// model are told under the id of its own Session.

export type RoomKind = 'ordinary' | 'main' | 'topic';

export interface TestRoom {
  kind: RoomKind;
  /** What the page has open. */
  id: string;
  /** Whose Turn, queue and model events it follows. */
  person: string;
  /** What the server says of a topic beside its own fields. */
  fields: Partial<WorkbenchSession>;
}

const TOPIC = 'topk7m2x9qf4c';

export function testRoom(kind: RoomKind, person: string, ordinary = 'sesplain00000'): TestRoom {
  if (kind === 'topic') {
    const handle = person.replace(/^ses_/, '');
    return { kind, id: TOPIC, person, fields: { visibility: 'topic', partner: handle, person_id: person } };
  }
  const id = kind === 'main' ? person : ordinary;
  return { kind, id, person: id, fields: {} };
}

/** ``describe`` once per room; ``enter`` puts the file's fixtures there before each test. */
export function describeInRooms(
  name: string, kinds: readonly RoomKind[], person: string, enter: (room: TestRoom) => void, suite: (kind: RoomKind) => void,
): void {
  describe.each(kinds.map((kind) => ({ kind })))(`${name} [$kind]`, ({ kind }) => {
    beforeEach(() => enter(testRoom(kind, person)));
    suite(kind);
  });
}

type Api = Record<string, (...args: never[]) => unknown>;
type Told = Record<string, ((data: { session_id: string; event?: string }) => void) | undefined>;
/** What the server tells under the id of the partner's own Session. The rest names the room. */
const TOLD_OF_THE_PERSON = ['onTurnStart', 'onTurnEnd', 'onQueueUpdated'];
const PERSON = 'ses_of_';

/** The same server for a page that has topics open: a test's own answers and events, told as they are for a topic. */
export function asTopics<T extends object>(api: T): T {
  const calls = api as unknown as Api;
  const row = (session: { id: string } | null) => session && { visibility: 'topic', partner: 'cso', person_id: PERSON + session.id, ...session };
  const answer = (name: string, change: (body: never) => unknown) =>
    async (...args: never[]) => change((await calls[name](...args)) as never);
  const topics: Api = {
    getSession: answer('getSession', row),
    getSessionBootstrap: answer('getSessionBootstrap', (body: { session: { id: string } | null }) => body && { ...body, session: row(body.session) }),
    connectWorkbenchEvents: (page: Told) => {
      const told: Told = { ...page };
      const ofPerson = (name: string) => (data: { session_id: string }) => page[name]?.({ ...data, session_id: PERSON + data.session_id });
      for (const name of TOLD_OF_THE_PERSON) told[name] = ofPerson(name);
      told.onSessionActivity = (data) => (data.event === 'model_recovery' ? ofPerson('onSessionActivity')(data) : page.onSessionActivity?.(data));
      return calls.connectWorkbenchEvents(told as never);
    },
  };
  return new Proxy(api, { get: (target, name, self) => topics[name as string] ?? Reflect.get(target, name, self) });
}
