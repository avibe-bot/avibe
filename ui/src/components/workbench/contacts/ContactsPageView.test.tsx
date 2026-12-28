/** @vitest-environment jsdom */
// 通讯录 names its kinds: 本机伙伴 and 我的好友. A kind is never drawn as "nobody" while it is only unread.
import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';

import i18n from '@/i18n';

import { ContactsPageView, type ContactsPageViewProps } from './ContactsPageView';
import type { PartnerListRowModel } from './contactsModel';
import type { FriendListRowModel } from './friendsModel';

const partner: PartnerListRowModel = { handle: 'main', displayName: 'Vibey', avatar: null, line: null, href: '/contacts/main' };
const friend: FriendListRowModel = { kind: 'friend', id: 'f1', title: 'Harbor QA', mono: false, aside: 'harbor', line: '', tone: 'default' };

function show(props: Partial<ContactsPageViewProps>) {
  render(<ContactsPageView partners={[]} waitsRow={null} selectedHandle={null} detailOpen={false} {...props} />);
}
const headings = () => screen.queryAllByRole('heading', { level: 2 }).map((each) => each.textContent);

describe('the kinds of 通讯录', () => {
  beforeEach(() => i18n.changeLanguage('zh'));
  afterEach(cleanup);

  it('names both when both are there, this Avibe first', () => {
    show({ partners: [partner], outsideFriends: [friend] });
    expect(headings()).toEqual(['本机伙伴', '我的好友']);
  });

  it('has no heading where only one kind stands, and says how to get a first friend under it', () => {
    show({ partners: [partner], inviteHint: 'Tell a friend an address.' });
    expect(headings()).toEqual([]);
    expect(screen.getByText('Tell a friend an address.')).toBeTruthy();
  });

  it('says that the partners could not be read, under their heading, above friends that were read', () => {
    show({ outsideFriends: [friend], listError: 'The list cannot be read right now.' });
    expect(headings()).toEqual(['本机伙伴', '我的好友']);
    expect(screen.getByRole('status').textContent).toBe('The list cannot be read right now.');
  });

  it('keeps the place of the partners while they are read, so that friends are not the whole page', () => {
    show({ outsideFriends: [friend], partnersLoading: true });
    expect(headings()).toEqual(['本机伙伴', '我的好友']);
    expect(document.querySelector('[data-contacts-kind="here"]')).not.toBeNull();
  });
});
