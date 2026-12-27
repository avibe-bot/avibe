/** @vitest-environment jsdom */
// A name in front of us that once meant another Avibe: said when it is looked up, asked before
// it is added, and written on a request that comes from whoever has the name now.
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import {
  parseFriendFindResult,
  parseFriendsRefusal,
  parseLetterFriendProposal,
  parseLetterIncomingRequest,
} from '@/components/workbench/letters/friendsApi';
import i18n from '@/i18n';

import { AddFriendDialog } from './AddFriendDialog';
import { FriendRequestsView } from './FriendRequestsView';
import { formatFriendsRefusal } from './friendsModel';

const FORMER = '这不是你以前认识的 harbor，是另一台现在用这个名字的 Avibe。';
const refusal = parseFriendsRefusal(409, { error: 'confirm', other_avibe: 'harbor' });

describe('a name that went to somebody else', () => {
  beforeEach(() => i18n.changeLanguage('zh'));
  afterEach(cleanup);

  it('is said on the look-up and takes a second yes', async () => {
    const found = parseFriendFindResult({ result: 'found', avibe: 'harbor', same_owner: false, former: true })!;
    const onAddFriend = vi.fn().mockResolvedValue({ ok: false, refusal });
    render(
      <AddFriendDialog open onOpenChange={() => {}} onFindFriend={async () => ({ ok: true, data: found })} onAddFriend={onAddFriend} />,
      { wrapper: MemoryRouter },
    );
    fireEvent.change(screen.getByLabelText('对方给你的地址'), { target: { value: 'qa@harbor' } });
    await waitFor(() => expect(screen.getByRole('status').textContent).toBe(FORMER), { timeout: 3000 });
    fireEvent.click(screen.getByRole('button', { name: '加为好友' }));
    expect((await screen.findByRole('alert')).textContent).toContain(FORMER);
    fireEvent.click(screen.getByRole('button', { name: '仍然发送' }));
    await waitFor(() => expect(onAddFriend).toHaveBeenLastCalledWith({ address: 'qa@harbor', confirmed: true }));
    expect(onAddFriend.mock.calls[0][0]).toEqual({ address: 'qa@harbor' });
  });

  it('says both when the one who has the name now also has another key than before', () => {
    const both = parseFriendsRefusal(409, { error: 'confirm', other_avibe: 'harbor', key_changed_on: '2026-12-26' });
    const text = formatFriendsRefusal(both, i18n.getFixedT('zh'));
    expect(text.split('\n')).toEqual([FORMER, expect.stringContaining('对方的钥匙和你以前认识的不一样了')]);
    expect(formatFriendsRefusal(parseFriendsRefusal(409, { error: 'confirm', key_changed_on: '2026-12-26' }), i18n.getFixedT('zh')))
      .not.toContain('harbor');
    expect(parseFriendsRefusal(409, { error: 'confirm' })).toEqual({ error: 'unknown' });
  });

  it('is written on the request of the one who has it now, and asked before a proposal goes out', async () => {
    const request = parseLetterIncomingRequest({
      id: 'r1', avibe: 'harbor', address: 'qa@harbor', name: null, wants: 'main', note: '', at: '2026-12-26T01:00:00Z',
      same_owner_claim: false, warning: { kind: 'other_avibe', friend: 'qa@harbor', former: true }, key_changed_on: null,
    })!;
    const proposal = parseLetterFriendProposal({ id: 'p1', bot: 'main', address: 'desk@harbor', reason: '', at: '2026-12-26T01:00:00Z' })!;
    const onAnswerProposal = vi.fn().mockResolvedValue({ ok: false, refusal });
    render(
      <FriendRequestsView
        requests={[request]}
        proposals={[proposal]}
        cannotCheck={false}
        loaded
        now={Date.parse('2026-12-26T02:00:00Z')}
        resolveBotName={() => '歪比'}
        isPending={() => false}
        onAgreeRequest={vi.fn()}
        onBlockRequest={vi.fn()}
        onAnswerProposal={onAnswerProposal}
      />,
    );
    expect(screen.getAllByText(FORMER)).toHaveLength(1);
    fireEvent.click(screen.getAllByRole('button', { name: '同意' }).at(-1)!);
    await waitFor(() => expect(screen.getAllByText(FORMER)).toHaveLength(2));
    fireEvent.click(screen.getByRole('button', { name: '仍然发送' }));
    await waitFor(() => expect(onAnswerProposal).toHaveBeenLastCalledWith({ id: 'p1', answer: 'agree', confirmed: true }));
  });
});
