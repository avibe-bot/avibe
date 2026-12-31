/** @vitest-environment jsdom */
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { parseLetterFriend, type FriendDealing } from '@/components/workbench/letters/friendsApi';
import i18n from '@/i18n';

import { FriendCardView } from './FriendCardView';

const NOW = Date.parse('2026-12-31T14:30:00Z');

function makeFriend(dealings: FriendDealing[]) {
  return parseLetterFriend({
    id: 'fr_harbor',
    avibe: 'harbor',
    address: 'qa@harbor',
    name: 'Harbor QA',
    named: true,
    since: '2026-12-20T09:00:00Z',
    added_by: { kind: 'owner', bot: null },
    state: 'friend',
    key_changed: null,
    with: dealings,
    last: dealings[0]?.last ?? null,
  })!;
}

describe('FriendCardView late-letter line', () => {
  beforeEach(async () => {
    await i18n.changeLanguage('zh');
  });
  afterEach(cleanup);

  it('shows nothing when no letters are late', () => {
    render(
      <FriendCardView
        friend={makeFriend([{ bot: 'release', name: '发布负责人', letters: 4, last: '2026-12-31T14:00:00Z' }])}
        now={NOW}
        resolveBotName={() => '发布负责人'}
        onOpenLetters={vi.fn()}
      />,
      { wrapper: MemoryRouter },
    );
    expect(screen.getByText(/4 封信/)).toBeTruthy();
    expect(screen.queryByText(/还没送到/)).toBeNull();
  });

  it('shows quiet singular and plural copy in zh and en, only on the late partner row, and opens letters on click', async () => {
    const onOpenLetters = vi.fn();
    const { rerender } = render(
      <FriendCardView
        friend={makeFriend([
          { bot: 'release', name: '发布负责人', letters: 4, last: '2026-12-31T14:00:00Z', late: 1 },
          { bot: 'pm', name: '产品经理', letters: 2, last: '2026-12-31T13:00:00Z' },
        ])}
        now={NOW}
        resolveBotName={(h) => (h === 'release' ? '发布负责人' : '产品经理')}
        onOpenLetters={onOpenLetters}
      />,
      { wrapper: MemoryRouter },
    );

    const oneZh = screen.getByText('1 封还没送到');
    expect(oneZh.className).toContain('text-muted');
    expect(oneZh.className).not.toMatch(/text-destructive|text-pink|text-gold|border-l/);
    fireEvent.click(oneZh);
    expect(onOpenLetters).toHaveBeenCalledWith('release');

    rerender(
      <FriendCardView
        friend={makeFriend([
          { bot: 'release', name: '发布负责人', letters: 6, last: '2026-12-31T14:00:00Z', late: 3 },
        ])}
        now={NOW}
        resolveBotName={() => '发布负责人'}
        onOpenLetters={onOpenLetters}
      />,
    );
    expect(screen.getByText('3 封还没送到')).toBeTruthy();

    await i18n.changeLanguage('en');
    rerender(
      <FriendCardView
        friend={makeFriend([
          { bot: 'release', name: 'Release lead', letters: 4, last: '2026-12-31T14:00:00Z', late: 1 },
        ])}
        now={NOW}
        resolveBotName={() => 'Release lead'}
        onOpenLetters={onOpenLetters}
      />,
    );
    expect(screen.getByText('1 letter has not arrived yet')).toBeTruthy();

    rerender(
      <FriendCardView
        friend={makeFriend([
          { bot: 'release', name: 'Release lead', letters: 6, last: '2026-12-31T14:00:00Z', late: 3 },
        ])}
        now={NOW}
        resolveBotName={() => 'Release lead'}
        onOpenLetters={onOpenLetters}
      />,
    );
    const threeEn = screen.getByText('3 letters have not arrived yet');
    expect(threeEn).toBeTruthy();
    fireEvent.click(threeEn);
    expect(onOpenLetters).toHaveBeenCalledTimes(2);
    expect(onOpenLetters).toHaveBeenLastCalledWith('release');
  });
});
