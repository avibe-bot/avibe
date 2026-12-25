/** @vitest-environment jsdom */
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import {
  exchangedLetterState,
  FriendsApiError,
  parseExchangedLetter,
  type ExchangedLetter,
} from '@/components/workbench/letters/friendsApi';
import i18n from '@/i18n';

import { ExchangedLetterView, type ExchangedLetterViewProps } from './ExchangedLetterView';

const NOW = Date.parse('2026-12-26T02:00:00Z');
const raw = {
  id: 'l2', mine: true, partner: { bot: 'main', name: 'main' }, friend: { address: 'mia@harbor', name: 'Mia' },
  address: 'desk@home', at: '2026-12-26T01:00:00Z', subject: '', text: 'See https://example.com\n<b>now</b>',
  state: 'accepted', reason: null, uncertain: false, older: 'l1', more: 1,
};
const own = parseExchangedLetter(raw)!;
const theirs: ExchangedLetter = { ...own, id: 'l1', mine: false, address: 'mia@harbor', state: null, older: null, more: 0 };

async function show(props: Partial<ExchangedLetterViewProps> = {}) {
  await i18n.changeLanguage('zh');
  render(
    <ExchangedLetterView
      friendId="fr"
      bot="main"
      now={NOW}
      resolveBotName={(handle) => (handle === 'main' ? '歪比' : '')}
      load={async () => own}
      {...props}
    />,
  );
}

describe('ExchangedLetterView', () => {
  afterEach(cleanup);

  it('says who wrote to whom, what is known about an own letter, and opens the older one', async () => {
    const onOpenOlder = vi.fn();
    const onOpenPartner = vi.fn();
    await show({ onOpenOlder, onOpenPartner });
    fireEvent.click(await screen.findByRole('button', { name: 'desk@home' }));
    expect(onOpenPartner).toHaveBeenCalledOnce();
    expect(screen.getByText('写给Mia')).toBeTruthy();
    expect(screen.getByText('放在 avibe.bot 等对方。')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: '更早的还有 1 封。' }));
    expect(onOpenOlder).toHaveBeenCalledWith('l1');
  });

  it('draws the text of a letter as text, never as a link or markup', async () => {
    await show({ load: async () => theirs });
    const paper = await screen.findByRole('article', { name: 'mia@harbor 写的内容' });
    expect(paper.textContent).toContain('See https://example.com\n<b>now</b>');
    expect(paper.querySelector('a, b, img')).toBeNull();
    expect(screen.getByText('写给歪比')).toBeTruthy();
    expect(screen.getByText('你的好友 · 地址经过验证。')).toBeTruthy();
  });

  it('keeps a letter that is gone apart from one that could not be read, and tries again', async () => {
    await show({ load: async () => Promise.reject(new FriendsApiError(409, { error: 'changed' })) });
    expect(await screen.findByText('这封信已经不在了。')).toBeTruthy();
    expect(screen.queryByRole('button', { name: '再试一次' })).toBeNull();
    cleanup();
    const load = vi.fn().mockRejectedValueOnce(new Error('offline')).mockResolvedValue(own);
    await show({ load });
    fireEvent.click(await screen.findByRole('button', { name: '再试一次' }));
    expect(await screen.findByText('写给Mia')).toBeTruthy();
  });

  it('never calls a letter delivered on a state it does not know', () => {
    const state = (...args: [unknown, unknown, boolean?]) => exchangedLetterState(args[0], args[1], args[2] ?? false);
    expect(state('taken', null)).toBe('taken');
    expect([state('waiting', null), state('waiting', null, true)]).toEqual(['waiting', 'uncertain']);
    expect([state('failed', 'refused'), state('failed', 'not_confirmed'), state('failed', 'toString')]).toEqual([
      'refused', 'unknown', 'unknown',
    ]);
    expect([state('later version', null), state(undefined, null)]).toEqual(['unknown', 'unknown']);
    expect(parseExchangedLetter({ ...raw, mine: undefined })).toBeNull();
    expect(parseExchangedLetter({ available: false, reason: 'later' })).toBeNull();
  });
});
