/** @vitest-environment jsdom */
// The list of mail threads: one row is one matter. What a row must never get wrong: whose name stands on a letter
// nobody proved, that a letter of ours waits for him, and where the word for a stranger tells something.
import { cleanup, render } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';

import i18n from '@/i18n';

import { parseThreadRow } from '../../letters/threadsApi';
import { ThreadsPageView, type ThreadsPageViewProps } from './ThreadsPageView';
import type { MailParty, MailThreadRow } from './threadsModel';

const NOW = Date.parse('2026-11-01T08:00:00Z');
const partner = { bot: 'main', name: 'Vibey', address: 'vibey@home.example' };
const li: MailParty = { kind: 'person', id: 'p1', name: '李工', address: 'li@acme.example', proven: true };
const notLi: MailParty = { kind: 'address', name: null, address: 'li@acme.example', proven: false, known: '李工' };

let made = 0;
const row = (extra: Partial<MailThreadRow> = {}): MailThreadRow => ({
  id: `t${(made += 1)}`,
  subject: '十二月的账单',
  partner,
  unread: false,
  box: 'all',
  people: [li],
  count: 1,
  files: false,
  newest: { id: 'l1', at: new Date(NOW - 3_600_000).toISOString(), mine: false, text: '账单出来了。' },
  asks: null,
  ...extra,
});

const nothing = () => undefined;
function show(threads: MailThreadRow[], props: Partial<ThreadsPageViewProps> = {}) {
  render(
    <MemoryRouter>
      <ThreadsPageView
        tab="all"
        tabs={{ strangers: true }}
        onTab={nothing}
        narrowed={null}
        threads={threads}
        hasMore={false}
        loading={false}
        error={null}
        now={NOW}
        onOpen={nothing}
        {...props}
      />
    </MemoryRouter>,
  );
}
const rows = () => [...document.querySelectorAll<HTMLElement>('[data-thread]')];

describe('a row of the mail list', () => {
  beforeEach(() => i18n.changeLanguage('zh'));
  afterEach(cleanup);

  it('shows the address, not the name he knows, on a letter nobody proved', () => {
    show([row({ people: [notLi], box: 'strangers', reason: 'outside_posing' }), row()]);
    const [posing, real] = rows();
    expect(posing.hasAttribute('data-thread-posing')).toBe(true);
    expect(posing.querySelector('bdi')?.textContent).toBe('li@acme.example');
    expect(posing.querySelector('[data-thread-reason]')?.textContent).toContain('没通过验证');
    expect(real.hasAttribute('data-thread-posing')).toBe(false);
    expect(real.querySelector('bdi')?.textContent).toBe('李工');
  });

  it('says that a letter of ours waits for him, also when somebody wrote after it', () => {
    show([row({ asks: 'l0', count: 3 })]);
    expect(rows()[0].querySelector('[data-thread-state="asks"]')?.textContent).toContain('等你发送');
  });

  it('says that a mail of ours is on its way until it has gone, and then nothing more', () => {
    const ours = (state: 'sending' | 'sent') => row({ newest: { ...row().newest, mine: true, state } });
    show([ours('sending'), ours('sent')]);
    expect(rows()[0].querySelector('[data-thread-state="sending"]')?.textContent).toContain('正在发送');
    expect(rows()[1].querySelector('[data-thread-state]')).toBeNull();
  });

  it('says how far the files of our letter are where every state of ours stands, and leaves the reason to the letter', () => {
    // As the server tells it.
    const up = (more: object) => parseThreadRow(row({ newest: { ...row().newest, mine: true, delivery: { state: 'files' }, up: { gone: 40, size: 100, why: null, ...more } } as never }))!;
    show([up({}), up({ why: 'no_such_file', name: 'a.mov' }), up({ why: 'day_full' }), up({ why: 'file_changed', name: 'a.mov', ended: true })]);
    const said = rows().map((each) => each.querySelector('[data-thread-state]')!);
    expect(said.map((each) => each.textContent)).toEqual(['正在传，40%', '停在 40%', '停在 40%', '没寄出']);
    // Gold only where he can do something about it, red only where it is over.
    expect(said.map((each) => /gold|destructive/.exec(each.className)?.[0] ?? null)).toEqual([null, 'gold', null, 'destructive']);
  });

  it('writes the word for a stranger on a row only where the list holds others too', () => {
    show([row({ box: 'strangers', reason: 'outside' }), row()]);
    expect(document.querySelectorAll('[data-thread-strange]')).toHaveLength(1);
    cleanup();
    show([row({ box: 'strangers', reason: 'outside' })], { tab: 'strangers' });
    expect(document.querySelectorAll('[data-thread-strange]')).toHaveLength(0);
  });

  it('offers the way on, not "no letters", when this part of the list is empty and more follows', () => {
    show([], { hasMore: true, onMore: nothing });
    expect(document.querySelector('[data-mail-more]')).not.toBeNull();
    expect(document.querySelector('[data-mail-empty]')).toBeNull();
    cleanup();
    show([]);
    expect(document.querySelector('[data-mail-empty]')).not.toBeNull();
  });

  it('says a reason of the one who wrote the newest letter that came', () => {
    show([row({ people: [li, notLi], about: notLi, box: 'strangers', reason: 'outside_posing' })]);
    expect(rows()[0].querySelector('[data-thread-reason]')?.textContent).toContain('李工');
  });
});
