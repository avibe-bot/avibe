/** @vitest-environment jsdom */
// A name in front of us that once meant another Avibe: said when it is looked up, and asked before it is added.
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import {
  parseFriendFindResult,
  parseFriendsRefusal,
  parseLetterFriendProposal,
} from '@/components/workbench/letters/friendsApi';
import { InstanceAuthorizationContext } from '@/context/InstanceAuthorizationContext';
import i18n from '@/i18n';
import { OWNER_INSTANCE_CAPABILITIES } from '@/lib/sessionInfo';

import { AddFriendDialog } from './AddFriendDialog';
import { ProposedContact } from './ContactQuestions';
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
    expect(screen.getByText('只在你这台 Avibe 上：伙伴看得到，对方看不到。')).toBeTruthy();
    fireEvent.change(screen.getByLabelText('备注（可以不写）'), { target: { value: '电话里问过' } });
    fireEvent.click(screen.getByRole('button', { name: '加进通讯录' }));
    expect((await screen.findByRole('alert')).textContent).toContain(FORMER);
    fireEvent.click(screen.getByRole('button', { name: '仍然加进来' }));
    await waitFor(() => expect(onAddFriend).toHaveBeenLastCalledWith({ address: 'qa@harbor', remark: '电话里问过', confirmed: true }));
    expect(onAddFriend.mock.calls[0][0]).toEqual({ address: 'qa@harbor', remark: '电话里问过' });
  });

  it('asks about the letter it was opened from, as long as the address is still that one', async () => {
    const found = parseFriendFindResult({ result: 'found', avibe: 'harbor', same_owner: false })!;
    const onAddFriend = vi.fn().mockResolvedValue({ ok: false, refusal });
    render(
      <AddFriendDialog open initialAddress="qa@harbor" letter="L1" onOpenChange={() => {}} onFindFriend={async () => ({ ok: true, data: found })} onAddFriend={onAddFriend} />,
      { wrapper: MemoryRouter },
    );
    await screen.findByText('有 harbor 这台 Avibe。', undefined, { timeout: 3000 });
    fireEvent.click(screen.getByRole('button', { name: '加进通讯录' }));
    expect((await screen.findByRole('alert')).textContent).toContain(FORMER);
    fireEvent.click(screen.getByRole('button', { name: '仍然加进来' }));
    await waitFor(() => expect(onAddFriend.mock.calls.map(([input]) => input)).toEqual([{ address: 'qa@harbor', letter: 'L1' }, { address: 'qa@harbor', letter: 'L1', confirmed: true }]));
    fireEvent.change(screen.getByLabelText('对方给你的地址'), { target: { value: 'li@harbor' } });
    await waitFor(() => expect((screen.getByRole('button', { name: '加进通讯录' }) as HTMLButtonElement).disabled).toBe(false), { timeout: 3000 });
    fireEvent.click(screen.getByRole('button', { name: '加进通讯录' }));
    await waitFor(() => expect(onAddFriend).toHaveBeenLastCalledWith({ address: 'li@harbor' }));
  });

  it('says both when the one who has the name now also has another key than before', () => {
    const both = parseFriendsRefusal(409, { error: 'confirm', other_avibe: 'harbor', key_changed_on: '2026-12-26' });
    const text = formatFriendsRefusal(both, i18n.getFixedT('zh'));
    expect(text.split('\n')).toEqual([FORMER, expect.stringContaining('对方的钥匙和你以前认识的不一样了')]);
    expect(formatFriendsRefusal(parseFriendsRefusal(409, { error: 'confirm', key_changed_on: '2026-12-26' }), i18n.getFixedT('zh')))
      .not.toContain('harbor');
    expect(parseFriendsRefusal(409, { error: 'confirm' })).toEqual({ error: 'unknown' });
  });

  it.each([
    [true, '这是你的另一台 Avibe。'],
    [false, '这是所有者的另一台 Avibe。'],
  ])('distinguishes own other Avibe copy for owner vs manager (owner=%s)', async (isOwner, expected) => {
    const found = parseFriendFindResult({ result: 'found', avibe: 'studio2', same_owner: true })!;
    const capabilities = { ...OWNER_INSTANCE_CAPABILITIES, is_instance_owner: isOwner, can_manage_instance: true };
    render(
      <InstanceAuthorizationContext.Provider value={{ capabilities } as never}>
        <MemoryRouter>
          <AddFriendDialog open onOpenChange={() => {}} onFindFriend={async () => ({ ok: true, data: found })} onAddFriend={vi.fn()} />
        </MemoryRouter>
      </InstanceAuthorizationContext.Provider>,
    );
    fireEvent.change(screen.getByLabelText('对方给你的地址'), { target: { value: 'main@studio2' } });
    await waitFor(() => expect(screen.getByRole('status').textContent).toBe(expected), { timeout: 3000 });
  });

  it('is asked too before somebody a partner proposes comes in', async () => {
    const proposal = parseLetterFriendProposal({ id: 'p1', bot: 'main', address: 'desk@harbor', reason: '', at: '2026-12-26T01:00:00Z' })!;
    const onAnswerProposal = vi.fn().mockResolvedValue({ ok: false, refusal });
    render(
      <ProposedContact proposal={proposal} partnerName="歪比" pending={false} onAnswer={onAnswerProposal} />,
    );
    expect(screen.getByText('歪比想加 desk@harbor')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: '加进来' }));
    expect(await screen.findByText(FORMER)).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: '仍然加进来' }));
    await waitFor(() => expect(onAnswerProposal).toHaveBeenLastCalledWith({ id: 'p1', answer: 'agree', confirmed: true }));
  });
});
