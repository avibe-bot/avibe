/* @vitest-environment jsdom */

import { cleanup, render } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import {
  buildContactMentionEntries,
  ownPartnerLabel,
} from '@/components/workbench/contacts/friendsModel';
import { useFriends } from '@/components/workbench/letters/useFriends';
import { InstanceAuthorizationContext } from '@/context/InstanceAuthorizationContext';
import { writtenOf } from '@/lib/letters';
import { OWNER_INSTANCE_CAPABILITIES } from '@/lib/sessionInfo';
import { Markdown } from './markdown';

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe('MailMentionChip & Markdown rendering', () => {
  it('shows owner display_name with address tooltip and shows address alone for non-owner readers', () => {
    const { container, rerender } = render(
      <Markdown
        content="Ping @<mail:pm@littlemax> and @<mail:wai@test>"
        references={[
          { kind: 'mail', address: 'pm@littlemax', display_name: 'max' },
          { kind: 'mail', address: 'wai@test', display_name: '歪比 · test' },
        ]}
      />,
    );
    const ownerChips = Array.from(container.querySelectorAll<HTMLElement>('[data-mail-mention]'));
    expect(ownerChips).toHaveLength(2);
    expect(ownerChips[0].textContent).toBe('@max');
    expect(ownerChips[0].getAttribute('title')).toBe('pm@littlemax');
    expect(writtenOf(ownerChips[0])).toBe('@<mail:pm@littlemax>');
    expect(ownerChips[1].textContent).toBe('@歪比 · test');
    expect(ownerChips[1].getAttribute('title')).toBe('wai@test');
    expect(writtenOf(ownerChips[1])).toBe('@<mail:wai@test>');

    // Non-owner receives refs without display_name -> address alone.
    rerender(
      <Markdown
        content="Ping @<mail:pm@littlemax> and @<mail:wai@test>"
        references={[
          { kind: 'mail', address: 'pm@littlemax' },
          { kind: 'mail', address: 'wai@test' },
        ]}
      />,
    );
    const memberChips = Array.from(container.querySelectorAll<HTMLElement>('[data-mail-mention]'));
    expect(memberChips.map((el) => el.textContent)).toEqual(['@pm@littlemax', '@wai@test']);
  });
});

describe('friendsModel contact mention helpers', () => {
  it('formats ownPartnerLabel with called first, else display · avibe, and includes ordinary email contacts', () => {
    const sampleOwn = {
      id: 'own1',
      avibe: 'test',
      since: '2026-12-19T00:00:00Z',
      last: '2026-12-29T09:00:00Z',
      state: 'friend' as const,
      key_changed: null,
      friend: false,
      names: [],
    };
    expect(ownPartnerLabel(sampleOwn, { name: 'wai', display: '歪比', called: null, last: null, with: [] })).toBe('歪比 · test');
    expect(ownPartnerLabel(sampleOwn, { name: 'wai', display: '歪比', called: '老歪', last: null, with: [] })).toBe('老歪');
    expect(ownPartnerLabel(sampleOwn, { name: 'wai', display: null, called: null, last: null, with: [] })).toBeNull();

    const entries = buildContactMentionEntries(
      [
        {
          id: 'fr1',
          avibe: 'littlemax',
          address: 'pm@littlemax',
          name: 'max',
          named: true,
          since: '2026-12-20T00:00:00Z',
          added_by: { kind: 'owner', bot: null },
          state: 'friend',
          key_changed: null,
          same_owner: false,
          same_owner_claim: false,
          with: [],
          last: '2026-12-29T10:00:00Z',
        },
        {
          id: 'fr2',
          avibe: 'example.com',
          address: 'alice@example.com',
          name: 'max',
          named: true,
          since: '2026-12-21T00:00:00Z',
          added_by: { kind: 'owner', bot: null },
          state: 'friend',
          key_changed: null,
          same_owner: null,
          same_owner_claim: false,
          outside: { proof: 'domain' },
          with: [],
          last: '2026-12-29T08:00:00Z',
        },
        {
          id: 'fr3',
          avibe: 'harbor',
          address: 'ops@harbor',
          name: null,
          named: false,
          since: '2026-12-22T00:00:00Z',
          added_by: { kind: 'owner', bot: null },
          state: 'friend',
          key_changed: null,
          same_owner: false,
          same_owner_claim: false,
          with: [],
          last: null,
        },
      ],
      [
        {
          id: 'own1',
          avibe: 'test',
          since: '2026-12-19T00:00:00Z',
          last: '2026-12-29T09:00:00Z',
          state: 'friend',
          key_changed: null,
          friend: false,
          names: [{ name: 'wai', display: '歪比', called: null, last: '2026-12-29T09:00:00Z', with: [] }],
        },
      ],
    );

    // Ordered by newest last, keeping both same-named contacts distinct by address.
    expect(entries).toEqual([
      { kind: 'mail', address: 'pm@littlemax', display_name: 'max', has_name: true },
      { kind: 'mail', address: 'wai@test', display_name: '歪比 · test', has_name: true },
      { kind: 'mail', address: 'alice@example.com', display_name: 'max', has_name: true },
      { kind: 'mail', address: 'ops@harbor', display_name: 'ops@harbor', has_name: false },
    ]);
  });

  it('skips /api/mail/friends when useFriends is disabled (ordinary chats)', () => {
    const fetchSpy = vi.spyOn(globalThis, 'fetch');
    function Probe() {
      const { friends, own } = useFriends({ enabled: false });
      return <span>{friends.length + own.length}</span>;
    }
    render(
      <InstanceAuthorizationContext.Provider
        value={{
          remote: false,
          instanceKind: 'personal',
          instanceRole: 'owner',
          capabilities: { ...OWNER_INSTANCE_CAPABILITIES, is_instance_owner: true },
          letters: true,
        }}
      >
        <Probe />
      </InstanceAuthorizationContext.Provider>,
    );
    expect(fetchSpy).not.toHaveBeenCalled();
  });
});
