// @vitest-environment jsdom
import 'fake-indexeddb/auto';

import { act, cleanup, render } from '@testing-library/react';
import { useEffect } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { ApiError, type WorkbenchEventHandlers } from './ApiContext';
import { BotRosterContext, type BotRoster } from './BotRosterContext';
import { useBots, type BotsState } from './BotsContext';
import { BotsProvider } from './BotsProvider';
import { InstanceAuthorizationProvider } from './InstanceAuthorizationProvider';
import type { Bot } from '../lib/bots';
import {
  clearLocalSnapshots,
  readLocalSnapshot,
  setLocalSnapshotPrincipal,
  writeLocalSnapshot,
} from '../lib/localSnapshots';
import { capabilitiesFor } from '../lib/testing/instanceRoleCapabilities';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

const apiRef = { current: null as unknown };
vi.mock('./ApiContext', async () => {
  const actual = await vi.importActual<typeof import('./ApiContext')>('./ApiContext');
  return { ...actual, useApi: () => apiRef.current };
});

const MAIN: Bot = {
  handle: 'main', display_name: 'Main', avatar: { kind: 'mascot' }, role: 'Primary',
  agent_name: 'main', session_id: 'ses_main', builtin: true, hide_details: true,
};
const PARTNER: Bot = {
  handle: 'product', display_name: 'Product', avatar: { kind: 'emoji', emoji: '🧭', hue: 200 },
  role: 'Leads product', agent_name: 'product', session_id: 'ses_product', builtin: false, hide_details: true,
  agent_status: 'running',
};

function mount({
  reader = 'local',
  role = 'owner' as 'owner' | 'viewer',
}: { reader?: string; role?: 'owner' | 'viewer' } = {}) {
  const state = { current: null as BotsState | null };
  const published: BotRoster[] = [];
  const Probe = () => {
    const bots = useBots();
    useEffect(() => { state.current = bots; });
    return null;
  };
  const tree = (authorId: string, nextRole: 'owner' | 'viewer') => (
    <BotRosterContext.Provider
      value={{
        roster: published.at(-1) ?? { sessionIds: new Set(), known: false },
        publish: (next) => { published.push(next); },
      }}
    >
      <InstanceAuthorizationProvider
        session={{
          remote: authorId !== 'local',
          authenticated: authorId !== 'local' ? true : undefined,
          authorization_state: authorId !== 'local' ? 'current' : undefined,
          instance_kind: authorId !== 'local' ? 'personal' : null,
          instance_role: nextRole,
          capabilities: capabilitiesFor(nextRole),
          author_id: authorId,
        }}
      >
        <BotsProvider>
          <Probe />
        </BotsProvider>
      </InstanceAuthorizationProvider>
    </BotRosterContext.Provider>
  );
  const view = render(tree(reader, role));
  return Object.assign(state, {
    published,
    switchReader: (nextReader: string, nextRole: 'owner' | 'viewer' = role) =>
      view.rerender(tree(nextReader, nextRole)),
  });
}

const settle = () => act(async () => {
  for (let i = 0; i < 20; i += 1) await new Promise((resolve) => setTimeout(resolve, 5));
});

afterEach(async () => {
  cleanup();
  apiRef.current = null;
  setLocalSnapshotPrincipal(null);
  await clearLocalSnapshots();
});

describe('BotsProvider offline local snapshot', () => {
  it('paints the partner strip from snapshot before live read without marking roster known or running, then stores the live answer', async () => {
    setLocalSnapshotPrincipal('local');
    await writeLocalSnapshot('bots:roster', 1, {
      bots: [MAIN, PARTNER],
      limit: { count: 1, max: 5 },
      mainBotUnavailable: null,
    });
    setLocalSnapshotPrincipal(null);

    let answer: (res: { bots: Bot[]; limit: { count: number; max: number } }) => void = () => {};
    apiRef.current = {
      listBots: vi.fn(() => new Promise((resolve) => { answer = resolve; })),
      getSession: vi.fn(async () => ({ agent_status: 'idle' })),
      connectWorkbenchEvents: () => () => undefined,
    };

    const state = mount({ reader: 'local', role: 'owner' });
    await settle();

    // Partner strip paints immediately offline / before live answer, with no stale running status
    // and without flipping `listed` / BotRosterContext.known (OS badge stays fenced).
    expect(state.current!.enabled).toBe(true);
    expect(state.current!.bots.map((b) => b.handle)).toEqual(['main', 'product']);
    expect(state.current!.listed).toBe(false);
    expect(state.current!.statusBySession).toEqual({});
    expect(state.published.at(-1)?.known).toBe(false);

    // Live answer replaces painted strip and updates snapshot (stripping transient agent_status).
    const NEW_PARTNER: Bot = { ...PARTNER, handle: 'steward', display_name: 'Steward', session_id: 'ses_steward', agent_status: 'running' };
    await act(async () => {
      answer({ bots: [MAIN, NEW_PARTNER], limit: { count: 1, max: 5 } });
    });
    await settle();

    expect(state.current!.listed).toBe(true);
    expect(state.current!.bots.map((b) => b.handle)).toEqual(['main', 'steward']);
    expect(state.published.at(-1)?.known).toBe(true);

    const saved = await readLocalSnapshot('bots:roster', 1, (v) => v as { bots: Bot[] });
    expect(saved?.bots.map((b) => b.handle)).toEqual(['main', 'steward']);
    expect(saved?.bots.every((b) => b.agent_status === undefined)).toBe(true);
  });

  it('keeps the partner strip visible offline for viewers too, and reconciles on reconnect', async () => {
    setLocalSnapshotPrincipal('remote:viewer1');
    await writeLocalSnapshot('bots:roster', 1, {
      bots: [{ ...MAIN, role: '', agent_name: '', hide_details: false }, { ...PARTNER, role: '', agent_name: '', hide_details: false }],
      limit: { count: 9, max: 10 },
      mainBotUnavailable: 'main_session_invalid',
    });
    setLocalSnapshotPrincipal(null);

    const handlers: WorkbenchEventHandlers[] = [];
    const listBots = vi.fn()
      .mockRejectedValueOnce(new Error('offline'))
      .mockResolvedValueOnce({ bots: [MAIN], limit: null });
    apiRef.current = {
      listBots,
      getSession: vi.fn(async () => ({ agent_status: 'idle' })),
      connectWorkbenchEvents: (next: WorkbenchEventHandlers) => {
        handlers.push(next);
        return () => undefined;
      },
    };

    const state = mount({ reader: 'remote:viewer1', role: 'viewer' });
    await settle();

    expect(state.current!.enabled).toBe(true);
    expect(state.current!.bots.map((b) => b.handle)).toEqual(['main', 'product']);
    // Non-owner never receives owner-only fields from snapshot.
    expect(state.current!.limit).toBeNull();
    expect(state.current!.mainBotUnavailable).toBeNull();

    // Reconnect replaces painted strip with live server list.
    await act(async () => { for (const h of handlers) h.onConnected?.(); });
    await settle();
    expect(state.current!.listed).toBe(true);
    expect(state.current!.bots.map((b) => b.handle)).toEqual(['main']);
  });

  it('drops painted bots on 401/403 refusal, blocks offline refill after refusal, and clears on authorization.changed', async () => {
    setLocalSnapshotPrincipal('remote:alice');
    await writeLocalSnapshot('bots:roster', 1, {
      bots: [MAIN, PARTNER],
      limit: null,
      mainBotUnavailable: null,
    });
    setLocalSnapshotPrincipal(null);

    const handlers: WorkbenchEventHandlers[] = [];
    const listBots = vi.fn()
      .mockRejectedValueOnce(new ApiError('forbidden', 403, 'forbidden'))
      .mockRejectedValueOnce(new Error('offline'))
      .mockResolvedValueOnce({ bots: [MAIN], limit: null });
    apiRef.current = {
      listBots,
      getSession: vi.fn(async () => ({ agent_status: 'idle' })),
      connectWorkbenchEvents: (next: WorkbenchEventHandlers) => {
        handlers.push(next);
        return () => undefined;
      },
    };

    const state = mount({ reader: 'remote:alice', role: 'viewer' });
    await settle();

    // 403 dropped painted bots, deleted the stored snapshot, and degraded viewer to enabled=false.
    expect(state.current!.bots).toEqual([]);
    expect(state.current!.enabled).toBe(false);
    expect(await readLocalSnapshot('bots:roster', 1, (v) => v)).toBeNull();

    // Subsequent offline error does not resurrect painted bots.
    await act(async () => { await state.current!.refresh(); });
    await settle();
    expect(state.current!.bots).toEqual([]);

    // authorization.changed resets loaded while the replacement read is out, then loads live.
    await act(async () => { for (const h of handlers) h.onAuthorizationChanged?.(); });
    await settle();
    expect(state.current!.bots.map((b) => b.handle)).toEqual(['main']);
    expect(state.current!.loaded).toBe(true);
  });

  it('drops one reader’s painted and live partner strip on reader switch and fetches the new reader’s partners', async () => {
    setLocalSnapshotPrincipal('remote:alice');
    await writeLocalSnapshot('bots:roster', 1, {
      bots: [MAIN, PARTNER],
      limit: { count: 1, max: 5 },
      mainBotUnavailable: null,
    });
    setLocalSnapshotPrincipal(null);

    const BOB_PARTNER: Bot = { ...PARTNER, handle: 'bobbot', display_name: 'Bob Bot', session_id: 'ses_bobbot' };
    let answerBob: ((res: { bots: Bot[]; limit: { count: number; max: number } }) => void) | null = null;
    const listBots = vi.fn(() => new Promise((resolve) => {
      answerBob = resolve;
    }));
    apiRef.current = {
      listBots,
      getSession: vi.fn(async () => ({ agent_status: 'idle' })),
      connectWorkbenchEvents: () => () => undefined,
    };

    const state = mount({ reader: 'remote:alice', role: 'owner' });
    await settle();
    expect(state.current!.bots.map((b) => b.handle)).toEqual(['main', 'product']);

    // Switch Alice -> Bob (InstanceAuthorizationProvider passes through null before naming Bob):
    // Alice's bots vanish immediately, loaded resets while Bob's read is out, and Bob's own read starts.
    const callsBeforeSwitch = listBots.mock.calls.length;
    state.switchReader('remote:bob', 'owner');
    await settle();
    expect(state.current!.bots).toEqual([]);
    expect(state.current!.limit).toBeNull();
    expect(state.current!.loaded).toBe(false);
    expect(listBots.mock.calls.length).toBeGreaterThan(callsBeforeSwitch);

    // Bob's live read lands and populates Bob's partners + marks roster known.
    await act(async () => {
      answerBob?.({ bots: [MAIN, BOB_PARTNER], limit: { count: 1, max: 5 } });
    });
    await settle();
    expect(state.current!.listed).toBe(true);
    expect(state.current!.loaded).toBe(true);
    expect(state.current!.bots.map((b) => b.handle)).toEqual(['main', 'bobbot']);
    expect(state.published.at(-1)?.known).toBe(true);
  });
});
