/** @vitest-environment jsdom */
// An entry in Contacts is one address: another partner of a friend's Avibe comes in with nobody asked, and a block says what it takes.
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { parseFriendFindResult, parseLetterFriend } from '@/components/workbench/letters/friendsApi';
import i18n from '@/i18n';

import { AddFriendDialog } from './AddFriendDialog';
import { FriendCardView } from './FriendCardView';
import { blockQuestion } from './friendsModel';

const friend = (address: string, id = address) => parseLetterFriend({
  id, avibe: address.split('@')[1], address, name: null, since: '2026-12-29T08:00:00Z', added_by: { kind: 'owner', bot: null }, state: 'friend', key_changed: null,
})!;

describe('one address, one entry', () => {
  beforeEach(() => i18n.changeLanguage('zh'));
  afterEach(cleanup);

  it('takes another partner of a friend’s Avibe in at once: no note, no sender, no request', async () => {
    const found = parseFriendFindResult({ result: 'beside', avibe: 'rk', address: 'testt@rk' })!;
    const onAddFriend = vi.fn();
    const onAddBeside = vi.fn().mockResolvedValue({ ok: true, data: friend('testt@rk') });
    const onAddedPerson = vi.fn();
    render(
      <AddFriendDialog
        open
        onOpenChange={() => {}}
        onFindFriend={async () => ({ ok: true, data: found })}
        onAddFriend={onAddFriend}
        onAddBeside={onAddBeside}
        onAddedPerson={onAddedPerson}
        senders={[{ bot: 'main', address: 'pm@alex', name: '歪比' }]}
      />,
      { wrapper: MemoryRouter },
    );
    fireEvent.change(screen.getByLabelText('对方给你的地址'), { target: { value: 'testt@rk' } });
    await waitFor(() => expect(screen.getByRole('status').textContent).toBe('rk 上已经有你的好友，对方不用再同意。加进来以后，它来信就叫醒伙伴。'), { timeout: 3000 });
    expect(screen.queryByText('从 pm@alex 发出')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: '加进通讯录' }));
    await waitFor(() => expect(onAddedPerson).toHaveBeenCalled());
    expect(onAddBeside).toHaveBeenCalledWith({ address: 'testt@rk' });
    expect(onAddFriend).not.toHaveBeenCalled();
  });

  it('says whether a block takes one address or the whole Avibe', () => {
    const t = i18n.getFixedT('zh');
    const all = ['vibey@rk', 'testt@rk', 'pm@other'].map((address) => friend(address));
    expect(blockQuestion(t, 'zh', all[1], all)).toBe('拉黑 testt@rk？它的信不再出现，对方不会知道。vibey@rk 不受影响。');
    expect(blockQuestion(t, 'zh', all[2], all)).toBe('拉黑 other 这台 Avibe？它上面所有伙伴的信都不再出现，对方不会知道。');
    expect(blockQuestion(i18n.getFixedT('en'), 'en', all[1], all)).toBe('Block testt@rk? Its letters stop appearing, and it is not told. vibey@rk: not affected.');
  });

  it('asks so on the card', async () => {
    const all = [friend('vibey@rk'), friend('testt@rk')];
    render(
      <FriendCardView friend={all[1]} friends={all} now={Date.parse('2026-12-29T09:00:00Z')} resolveBotName={() => '歪比'} onBlockFriend={vi.fn()} />,
      { wrapper: MemoryRouter },
    );
    fireEvent.click(screen.getByRole('button', { name: '更多操作' }));
    fireEvent.click(await screen.findByRole('button', { name: '拉黑' }));
    expect(await screen.findByText('拉黑 testt@rk？它的信不再出现，对方不会知道。vibey@rk 不受影响。')).toBeTruthy();
  });
});
