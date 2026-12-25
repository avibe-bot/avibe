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
  name: string, kinds: readonly RoomKind[], person: string, enter: (room: TestRoom) => void, suite: () => void,
): void {
  describe.each(kinds.map((kind) => ({ kind })))(`${name} [$kind]`, ({ kind }) => {
    beforeEach(() => enter(testRoom(kind, person)));
    suite();
  });
}
