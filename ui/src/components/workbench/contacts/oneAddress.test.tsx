/** @vitest-environment jsdom */
// An entry in Contacts is one address, there at one tap with nobody asked and nobody told, and a block says what it takes.
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { parseFriendFindResult, parseLetterBlockedEntry, parseLetterFriend } from '@/components/workbench/letters/friendsApi';
import i18n from '@/i18n';

import { AddFriendDialog } from './AddFriendDialog';
import { BlockedCardView } from './BlockedCardView';
import { FriendCardView } from './FriendCardView';
import { blockQuestion } from './friendsModel';

const friend = (address: string, id = address) => parseLetterFriend({
  id, avibe: address.split('@')[1], address, name: null, since: '2026-12-29T08:00:00Z', added_by: { kind: 'owner', bot: null }, state: 'friend', key_changed: null,
})!;

describe('one address, one entry', () => {
  beforeEach(() => i18n.changeLanguage('zh'));
  afterEach(cleanup);

  it('takes an address in at once: no word to the other side, no sender, no request', async () => {
    const found = parseFriendFindResult({ result: 'found', avibe: 'rk', same_owner: false })!;
    const onAddFriend = vi.fn().mockResolvedValue({ ok: true, data: friend('testt@rk') });
    const onAdded = vi.fn();
    render(
      <AddFriendDialog open onOpenChange={() => {}} onFindFriend={async () => ({ ok: true, data: found })} onAddFriend={onAddFriend} onAdded={onAdded} />,
      { wrapper: MemoryRouter },
    );
    expect(screen.queryByText(/它来信会叫醒伙伴/)).toBeNull(); // Not before there is somebody to add.
    fireEvent.change(screen.getByLabelText('对方给你的地址'), { target: { value: 'testt@rk' } });
    await waitFor(() => expect(screen.getByRole('status').textContent).toBe('有 rk 这台 Avibe。'), { timeout: 3000 });
    expect(screen.getByText('加进来以后，它来信会叫醒伙伴，伙伴也能直接给它写信。')).toBeTruthy();
    expect(screen.getAllByRole('textbox')).toHaveLength(3); // The address, and for himself what he calls it and a note.
    fireEvent.click(screen.getByRole('button', { name: '加进通讯录' }));
    await waitFor(() => expect(onAdded).toHaveBeenCalled());
    expect(onAddFriend).toHaveBeenCalledWith({ address: 'testt@rk' });
  });

  it('says whether a block takes one address or the whole Avibe', () => {
    const t = i18n.getFixedT('zh');
    const all = ['vibey@rk', 'testt@rk', 'pm@other'].map((address) => friend(address));
    expect(blockQuestion(t, 'zh', all[1], all)).toBe('拉黑 testt@rk？它的信不再出现，对方不会知道。vibey@rk 不受影响。');
    expect(blockQuestion(t, 'zh', all[2], all)).toBe('拉黑 other 这台 Avibe？它上面所有伙伴的信都不再出现，对方不会知道。');
    expect(blockQuestion(i18n.getFixedT('en'), 'en', all[1], all)).toBe('Block testt@rk? Its letters stop appearing, and it is not told. vibey@rk: not affected.');
  });

  it('says on the card of one address that its whole Avibe goes with it, before he presses', () => {
    const show = (whole: boolean) => render(
      <BlockedCardView entry={parseLetterBlockedEntry({ id: 'b1', avibe: 'rk', address: 'testt@rk', name: null, at: '2026-12-29T08:00:00Z', was: 'request', quiet: 0, whole })} now={Date.parse('2026-12-29T09:00:00Z')} onUnblock={vi.fn()} />,
      { wrapper: MemoryRouter },
    );
    show(true);
    expect(screen.getByText('rk 整台也拉黑着，会一起取消。')).toBeTruthy();
    expect(screen.getByRole('button', { name: '都取消拉黑' })).toBeTruthy();
    cleanup();
    show(false);
    expect(screen.queryByText(/整台也拉黑着/)).toBeNull();
    expect(screen.getByRole('button', { name: '取消拉黑' })).toBeTruthy();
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
