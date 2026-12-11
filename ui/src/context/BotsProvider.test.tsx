// @vitest-environment jsdom

import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { useEffect, useRef } from 'react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { ApiError, type WorkbenchEventHandlers } from './ApiContext';
import { BotsProvider } from './BotsProvider';
import { BotRosterContext, type BotRoster } from './BotRosterContext';
import { useBots } from './BotsContext';
import { InstanceAuthorizationContext } from './InstanceAuthorizationContext';
import { ToastContext } from './ToastContext';
import { BotProfileDialogHost } from '../components/workbench/bots/BotProfileDialog';
import type { Bot, MainBotUnavailableCode } from '../lib/bots';
import { voiceVocabulary } from '../lib/voiceVocabulary';
import { DENIED_INSTANCE_CAPABILITIES, type InstanceCapabilities } from '../lib/sessionInfo';
import { capabilitiesFor } from '../lib/testing/instanceRoleCapabilities';
import type { WorkbenchEventConnectionState } from '../lib/workbenchEventConnection';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, values?: Record<string, unknown>) => (values ? `${key}:${JSON.stringify(values)}` : key),
  }),
}));

const apiRef = { current: null as unknown };
vi.mock('./ApiContext', async () => {
  const actual = await vi.importActual<typeof import('./ApiContext')>('./ApiContext');
  return { ...actual, useApi: () => apiRef.current };
});

const MAIN: Bot = {
  handle: 'main', display_name: '', avatar: { kind: 'mascot' }, role: 'First point of contact',
  agent_name: 'main', session_id: 'ses_main', builtin: true, hide_details: true,
};
const CSO: Bot = {
  handle: 'cso', display_name: 'Security Lead', avatar: null, role: 'Audits',
  agent_name: 'cso', session_id: 'ses_cso', builtin: false, hide_details: true,
};

function fakeApi() {
  const stream: { handlers: WorkbenchEventHandlers | null } = { handlers: null };
  const api = {
    listBots: vi.fn(async () => ({ bots: [MAIN, CSO], limit: { count: 1, max: 5 } })),
    getSession: vi.fn(async () => ({ agent_status: 'idle' })),
    listVibeAgents: vi.fn(async () => ({ ok: true, agents: [], default_agent_name: null })),
    updateBot: vi.fn(async (_handle: string, patch: { display_name?: string }) => ({ ...CSO, ...patch })),
    connectWorkbenchEvents: vi.fn((handlers: WorkbenchEventHandlers) => {
      stream.handlers = handlers;
      return () => {
        stream.handlers = null;
      };
    }),
  };
  return { api, stream };
}

const OpenEdit = () => {
  const { loaded, openProfile } = useBots();
  const opened = useRef(false);
  useEffect(() => {
    if (!loaded || opened.current) return;
    opened.current = true;
    openProfile({ kind: 'edit', handle: 'cso' });
  }, [loaded, openProfile]);
  return null;
};

/** Opens the add dialog once the list has answered, as the strip's Add does. */
const OpenCreate = () => {
  const { loaded, openProfile } = useBots();
  const opened = useRef(false);
  useEffect(() => {
    if (!loaded || opened.current) return;
    opened.current = true;
    openProfile({ kind: 'create' });
  }, [loaded, openProfile]);
  return null;
};

function renderDialog(api: ReturnType<typeof fakeApi>['api'], opener: React.ReactNode) {
  apiRef.current = api;
  return render(
    <MemoryRouter>
      <ToastContext.Provider value={{ showToast: () => undefined }}>
        <InstanceAuthorizationContext.Provider
          value={{
            remote: false,
            instanceKind: null,
            instanceRole: null,
            capabilities: { ...DENIED_INSTANCE_CAPABILITIES, is_instance_owner: true },
          }}
        >
          <BotsProvider>
            {opener}
            <BotProfileDialogHost />
          </BotsProvider>
        </InstanceAuthorizationContext.Provider>
      </ToastContext.Provider>
    </MemoryRouter>,
  );
}

async function flush() {
  await act(async () => {
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}

afterEach(() => {
  cleanup();
  apiRef.current = null;
});

// A Bot write from this page reaches the list through the server's `bots.changed`
// once it commits. With the stream live that event is the one refetch, so a save
// from the dialog reads `GET /api/bots` once, not once for the save and again for
// the event. Without a live stream nothing else would read it, so the write does.
describe('saving a Bot from the dialog reads the Bots once', () => {
  it.each<[WorkbenchEventConnectionState, number]>([
    ['connected', 1],
    ['reconnecting', 1],
  ])('with the event stream %s', async (state, expectedReads) => {
    const { api, stream } = fakeApi();
    apiRef.current = api;
    render(
      <MemoryRouter>
        <ToastContext.Provider value={{ showToast: () => undefined }}>
          <InstanceAuthorizationContext.Provider
            value={{
              remote: false,
              instanceKind: null,
              instanceRole: null,
              capabilities: { ...DENIED_INSTANCE_CAPABILITIES, is_instance_owner: true },
            }}
          >
            <BotsProvider>
              <OpenEdit />
              <BotProfileDialogHost />
            </BotsProvider>
          </InstanceAuthorizationContext.Provider>
        </ToastContext.Provider>
      </MemoryRouter>,
    );
    await flush();
    act(() => stream.handlers?.onConnectionState?.(state));
    const name = await screen.findByDisplayValue('Security Lead');
    const readsBefore = api.listBots.mock.calls.length;

    fireEvent.change(name, { target: { value: 'Security Chief' } });
    fireEvent.click(screen.getByRole('button', { name: 'bots.dialog.save' }));
    await flush();
    expect(api.updateBot).toHaveBeenCalledWith('cso', { display_name: 'Security Chief' });
    // The server publishes the write; a live stream delivers it.
    if (state === 'connected') {
      act(() => stream.handlers?.onBotsChanged?.({ handle: 'cso' }));
      await flush();
    }

    expect(api.listBots.mock.calls.length - readsBefore).toBe(expectedReads);
  });
});

// docs/plans/bots.md D12; ui/design: sidebar/bot-profile/at-limit. The dialog knows the
// limit from the same read as the list, and a refusal that still happens says the same.
describe('the add dialog and the places for custom Bots', () => {
  const create = () => screen.getByRole('button', { name: 'bots.dialog.create' }) as HTMLButtonElement;
  // The main Bot does not count, so the reason names it.
  const reason = 'bots.limit.reached:{"max":8,"main":"bots.mainDefaultName"}';

  it('opened with every place taken, says why and adds nothing', async () => {
    const { api } = fakeApi();
    api.listBots.mockResolvedValue({ bots: [MAIN, CSO], limit: { count: 8, max: 8 } });
    renderDialog(api, <OpenCreate />);
    await flush();

    expect(await screen.findByText(reason)).toBeTruthy();
    expect(screen.getByText('bots.limit.places:{"taken":8,"max":8}')).toBeTruthy();
    expect(create().disabled).toBe(true);
    // Asking the main Bot instead would meet the same limit, so the dialog does not suggest it.
    expect(screen.queryByText(/^bots\.dialog\.chatHint/)).toBeNull();
  });

  it('shows the same words when another add took the last place first, until the list frees a place', async () => {
    const { api, stream } = fakeApi();
    // Every read parses a fresh body, as `api.listBots` does.
    api.listBots.mockImplementation(async () => ({ bots: [MAIN, CSO], limit: { count: 7, max: 8 } }));
    const suggestBotHandle = vi.fn(async () => ({ handle: 'iota', source: 'transliteration' }));
    const createBot = vi.fn(async () => {
      throw new ApiError('最多 8 位伙伴，移出一位后可以再添加。移出的伙伴会保留对话和记忆。', 409, 'bot_limit_reached');
    });
    Object.assign(api, { suggestBotHandle, createBot });
    renderDialog(api, <OpenCreate />);
    await flush();
    // A live stream: the list is read again only when the server says it changed.
    act(() => stream.handlers?.onConnectionState?.('connected'));
    expect(screen.queryByText(reason)).toBeNull();
    expect(screen.getByText(/^bots\.dialog\.chatHint/)).toBeTruthy();

    fireEvent.change(await screen.findByPlaceholderText('bots.dialog.namePlaceholder'), { target: { value: 'Iota' } });
    fireEvent.click(create());
    await flush();

    expect(createBot).toHaveBeenCalledTimes(1);
    // The list has not been read since; the refusal itself says every place is taken.
    expect(await screen.findByText(reason)).toBeTruthy();
    expect(screen.getByText('bots.limit.places:{"taken":8,"max":8}')).toBeTruthy();
    expect(screen.queryByRole('alert')).toBeNull();
    expect(create().disabled).toBe(true);

    // Then a Bot is removed elsewhere: the next read decides, and what was entered can be added.
    act(() => stream.handlers?.onBotsChanged?.({ handle: 'pm' }));
    await flush();
    expect(screen.queryByText(reason)).toBeNull();
    expect(create().disabled).toBe(false);
    expect(screen.getByDisplayValue('Iota')).toBeTruthy();
  });
});

// The Inbox above the router splits its counts by this list (BotRosterContext),
// the server's definition of a Bot conversation: a current Bot's Session.
describe('publishing the Bot list to the Inbox', () => {
  function mountRoster(owner: boolean) {
    const { api, stream } = fakeApi();
    apiRef.current = api;
    const published: BotRoster[] = [];
    const ids = () => [...(published.at(-1)?.sessionIds ?? [])].sort();
    const view = render(
      <BotRosterContext.Provider value={{ roster: published.at(-1) ?? { sessionIds: new Set(), known: false }, publish: (roster) => published.push(roster) }}>
        <InstanceAuthorizationContext.Provider
          value={{
            remote: false,
            instanceKind: null,
            instanceRole: null,
            capabilities: { ...DENIED_INSTANCE_CAPABILITIES, is_instance_owner: owner },
          }}
        >
          <BotsProvider>{null}</BotsProvider>
        </InstanceAuthorizationContext.Provider>
      </BotRosterContext.Provider>,
    );
    return { api, stream, published, ids, view };
  }

  it("publishes the Owner's Bot Sessions once the list answers, and drops a removed Bot's", async () => {
    const { api, stream, published, ids, view } = mountRoster(true);
    // Before the list answers, nothing is known: no Session is a Bot's yet, nor a Session's.
    expect(published[0]).toMatchObject({ known: false });
    await flush();
    expect(published.at(-1)?.known).toBe(true);
    expect(ids()).toEqual(['ses_cso', 'ses_main']);

    api.listBots.mockResolvedValueOnce({ bots: [MAIN], limit: { count: 0, max: 5 } });
    act(() => stream.handlers?.onBotsChanged?.({ handle: 'cso' }));
    await flush();
    expect(ids()).toEqual(['ses_main']);

    // Signing out unmounts the provider: the next reader's list is not known.
    view.unmount();
    expect(published.at(-1)).toMatchObject({ known: false });
    expect(published.at(-1)?.sessionIds.size).toBe(0);
  });

  it('gives dictation every Bot by its shown name, the main Bot first, renamed from the next one on', async () => {
    const { api, stream, view } = mountRoster(true);
    await flush();
    // The main Bot has no name of its own: the default it is shown by.
    expect(voiceVocabulary()).toEqual(['bots.mainDefaultName', 'Security Lead']);

    api.listBots.mockResolvedValueOnce({
      bots: [{ ...CSO, display_name: 'Security Chief' }, { ...MAIN, display_name: '歪比' }],
      limit: { count: 1, max: 5 },
    });
    act(() => stream.handlers?.onBotsChanged?.({ handle: 'cso' }));
    await flush();
    expect(voiceVocabulary()).toEqual(['歪比', 'Security Chief']);

    // Signed out: no reader's names linger.
    view.unmount();
    expect(voiceVocabulary()).toEqual([]);
  });

  it('gives dictation no names for a reader who is not the Owner', async () => {
    mountRoster(false);
    await flush();
    expect(voiceVocabulary()).toEqual([]);
  });

  it("keeps the Owner's list unknown while it cannot be read", async () => {
    const { api, stream, published, ids } = mountRoster(true);
    api.listBots.mockReset();
    api.listBots.mockRejectedValueOnce(new Error('offline')).mockResolvedValueOnce({ bots: [MAIN, CSO], limit: { count: 1, max: 5 } });
    await flush();
    // A failed read is not "no Bots": counting every Bot reply as a Session's would be wrong.
    expect(published.at(-1)).toMatchObject({ known: false });

    act(() => stream.handlers?.onConnected?.());
    await flush();
    expect(published.at(-1)?.known).toBe(true);
    expect(ids()).toEqual(['ses_cso', 'ses_main']);
  });

  it('publishes a known, empty list for a reader who cannot read the instance', async () => {
    const { api, published } = mountRoster(false);
    await flush();
    expect(published.at(-1)).toMatchObject({ known: true });
    expect(published.at(-1)?.sessionIds.size).toBe(0);
    expect(api.listBots).not.toHaveBeenCalled();
  });

  describe('split readable roster vs owner-only management by capability', () => {
    const SLIM_MAIN: Bot = {
      handle: 'main', display_name: '', avatar: { kind: 'mascot' }, role: '',
      agent_name: '', session_id: 'ses_main', builtin: true, hide_details: true, agent_status: 'idle',
    };
    const SLIM_CSO: Bot = {
      handle: 'cso', display_name: 'Security Lead', avatar: null, role: '',
      agent_name: '', session_id: 'ses_cso', builtin: false, hide_details: true, agent_status: 'running',
    };

    function mountWithCapabilities(capabilities: InstanceCapabilities) {
      const { api, stream } = fakeApi();
      if (!capabilities.is_instance_owner) {
        api.listBots.mockResolvedValue({ bots: [SLIM_MAIN, SLIM_CSO], limit: null as unknown as { count: number; max: number } });
      }
      apiRef.current = api;
      const published: BotRoster[] = [];
      const latestRef: { current: ReturnType<typeof useBots> | null } = { current: null };
      const Probe = () => {
        const state = useBots();
        useEffect(() => { latestRef.current = state; });
        return null;
      };
      const view = render(
        <MemoryRouter>
          <ToastContext.Provider value={{ showToast: () => undefined }}>
            <BotRosterContext.Provider
              value={{ roster: published.at(-1) ?? { sessionIds: new Set(), known: false }, publish: (roster) => published.push(roster) }}
            >
              <InstanceAuthorizationContext.Provider
                value={{ remote: true, instanceKind: 'personal', instanceRole: null, capabilities }}
              >
                <BotsProvider>
                  <Probe />
                  <BotProfileDialogHost />
                </BotsProvider>
              </InstanceAuthorizationContext.Provider>
            </BotRosterContext.Provider>
          </ToastContext.Provider>
        </MemoryRouter>,
      );
      return { api, stream, published, latestRef, view };
    }

    it('reads only: loads slim roster with inline agent_status (no extra getSession calls), keeps live events authoritative, publishes BotRoster, and keeps management inert', async () => {
      const { api, stream, published, latestRef } = mountWithCapabilities(capabilitiesFor('viewer'));
      await flush();

      expect(api.listBots).toHaveBeenCalledTimes(1);
      expect(api.getSession).not.toHaveBeenCalled();
      expect(latestRef.current?.enabled).toBe(true);
      expect(latestRef.current?.canManage).toBe(false);
      expect(latestRef.current?.bots.map((b) => b.handle)).toEqual(['main', 'cso']);
      expect(latestRef.current?.statusBySession).toEqual({ ses_main: 'idle', ses_cso: 'running' });
      expect(latestRef.current?.mainBot?.session_id).toBe('ses_main');
      expect(latestRef.current?.limit).toBeNull();
      expect(latestRef.current?.atLimit).toBe(false);
      expect(latestRef.current?.botForSession('ses_cso')?.handle).toBe('cso');
      expect(latestRef.current?.botForHandle('cso')?.session_id).toBe('ses_cso');
      expect(latestRef.current?.botForAgent('cso')).toBeUndefined();
      expect(published.at(-1)?.known).toBe(true);
      expect([...(published.at(-1)?.sessionIds ?? [])].sort()).toEqual(['ses_cso', 'ses_main']);
      expect(voiceVocabulary()).toEqual([]);

      // Live session.status event overrides the initial roster status and survives a later bots.changed refetch.
      act(() => stream.handlers?.onSessionStatus?.({ session_id: 'ses_cso', agent_status: 'idle' }));
      expect(latestRef.current?.statusBySession.ses_cso).toBe('idle');
      act(() => stream.handlers?.onBotsChanged?.({ handle: 'cso' }));
      await flush();
      expect(latestRef.current?.statusBySession.ses_cso).toBe('idle');
      expect(api.getSession).not.toHaveBeenCalled();

      // Management actions are inert and never hit owner-only routes.
      let hideResult = true;
      await act(async () => {
        latestRef.current?.openProfile({ kind: 'create' });
        hideResult = await latestRef.current!.setHideDetails('cso', false);
        await latestRef.current?.afterWrite();
      });
      expect(hideResult).toBe(false);
      expect(latestRef.current?.profileRequest).toBeNull();
      expect(screen.queryByRole('dialog')).toBeNull();
      expect(api.updateBot).not.toHaveBeenCalled();
      expect(api.listVibeAgents).not.toHaveBeenCalled();
    });

    it('reads and chats: loads slim roster and voice vocabulary while keeping management inert', async () => {
      const { api, latestRef } = mountWithCapabilities(capabilitiesFor('member'));
      await flush();

      expect(latestRef.current?.enabled).toBe(true);
      expect(latestRef.current?.canManage).toBe(false);
      expect(latestRef.current?.bots.map((b) => b.handle)).toEqual(['main', 'cso']);
      expect(latestRef.current?.limit).toBeNull();
      expect(voiceVocabulary()).toEqual(['bots.mainDefaultName', 'Security Lead']);

      let hideResult = true;
      await act(async () => {
        latestRef.current?.openProfile({ kind: 'edit', handle: 'cso' });
        hideResult = await latestRef.current!.setHideDetails('cso', false);
      });
      expect(hideResult).toBe(false);
      expect(latestRef.current?.profileRequest).toBeNull();
      expect(api.updateBot).not.toHaveBeenCalled();
      expect(api.listVibeAgents).not.toHaveBeenCalled();
    });

    it('owner: enables both readable roster and management state', async () => {
      const { api, latestRef } = mountWithCapabilities(capabilitiesFor('owner'));
      await flush();

      expect(latestRef.current?.enabled).toBe(true);
      expect(latestRef.current?.canManage).toBe(true);
      expect(latestRef.current?.limit).toEqual({ count: 1, max: 5 });
      expect(latestRef.current?.botForAgent('cso')?.handle).toBe('cso');
      expect(voiceVocabulary()).toEqual(['bots.mainDefaultName', 'Security Lead']);

      act(() => latestRef.current?.openProfile({ kind: 'edit', handle: 'cso' }));
      expect(latestRef.current?.profileRequest).toEqual({ kind: 'edit', handle: 'cso' });
      expect(api.listBots).toHaveBeenCalledTimes(1);
    });

    it('degrades cleanly on 403 for a non-owner (older backend): keeps enabled false and publishes known empty BotRoster', async () => {
      const { api, published, latestRef } = mountWithCapabilities(capabilitiesFor('member'));
      api.listBots.mockRejectedValueOnce(new ApiError('Forbidden', 403, 'forbidden'));
      await flush();

      expect(latestRef.current?.enabled).toBe(false);
      expect(latestRef.current?.listed).toBe(false);
      expect(latestRef.current?.bots).toEqual([]);
      expect(published.at(-1)).toMatchObject({ known: true });
      expect(published.at(-1)?.sessionIds.size).toBe(0);
    });

    it('preserves reconnect status reconciliation when an overlapping bots.changed refresh supersedes it', async () => {
      const { api, stream, latestRef } = mountWithCapabilities(capabilitiesFor('owner'));
      api.getSession.mockResolvedValue({ agent_status: 'running' });
      await flush();
      expect(latestRef.current?.statusBySession.ses_cso).toBe('running');

      let resolveReconnect!: (value: { bots: Bot[]; limit: { count: number; max: number } | null }) => void;
      let resolveChanged!: (value: { bots: Bot[]; limit: { count: number; max: number } | null }) => void;
      api.listBots
        .mockImplementationOnce(() => new Promise((resolve) => { resolveReconnect = resolve; }))
        .mockImplementationOnce(() => new Promise((resolve) => { resolveChanged = resolve; }));
      api.getSession.mockClear();
      api.getSession.mockResolvedValue({ agent_status: 'idle' });

      // Reconnect starts a status-reconciling list read; bots.changed supersedes it before it settles.
      act(() => {
        stream.handlers?.onConnected?.();
        stream.handlers?.onBotsChanged?.();
      });

      await act(async () => {
        resolveReconnect({ bots: [MAIN, CSO], limit: { count: 1, max: 5 } });
        resolveChanged({ bots: [MAIN, { ...CSO, display_name: 'CSO Renamed' }], limit: { count: 1, max: 5 } });
        await Promise.resolve();
        await Promise.resolve();
      });
      await flush();

      expect(api.getSession).toHaveBeenCalledWith('ses_cso', { cache: false, handleError: false });
      expect(latestRef.current?.statusBySession.ses_cso).toBe('idle');
    });

    it.each<[MainBotUnavailableCode, Bot[]]>([
      ['builtin_agent_unavailable', [CSO]],
      ['main_session_archived', [CSO]],
      ['main_session_invalid', [MAIN, CSO]],
    ])('owner: exposes main_bot_unavailable=%s while keeping other Bots usable and skipping main session status reads', async (code, listedBots) => {
      const { api, latestRef } = mountWithCapabilities(capabilitiesFor('owner'));
      api.listBots.mockResolvedValue({
        bots: listedBots,
        limit: { count: 1, max: 8 },
        main_bot_unavailable: code,
      } as never);
      await flush();

      expect(latestRef.current?.enabled).toBe(true);
      expect(latestRef.current?.listed).toBe(true);
      expect(latestRef.current?.mainBotUnavailable).toBe(code);
      expect(latestRef.current?.bots.map((b) => b.handle)).toEqual(listedBots.map((b) => b.handle));
      expect(api.getSession).toHaveBeenCalledWith('ses_cso', { cache: false, handleError: false });
      expect(api.getSession).not.toHaveBeenCalledWith('ses_main', expect.anything());
      expect(latestRef.current?.statusBySession.ses_main).toBeUndefined();
      expect(voiceVocabulary()).toEqual(['Security Lead']);
    });

    it('non-owner: ignores main_bot_unavailable and stays unchanged', async () => {
      const { api, latestRef } = mountWithCapabilities(capabilitiesFor('member'));
      api.listBots.mockResolvedValue({
        bots: [SLIM_MAIN, SLIM_CSO],
        limit: null,
        main_bot_unavailable: 'main_session_invalid',
      } as never);
      await flush();

      expect(latestRef.current?.enabled).toBe(true);
      expect(latestRef.current?.canManage).toBe(false);
      expect(latestRef.current?.mainBotUnavailable).toBeNull();
      expect(latestRef.current?.bots.map((b) => b.handle)).toEqual(['main', 'cso']);
    });
  });
});

// docs/plans/bots.md D13: the server orders the Bots by recent use and says so with
// `bots.changed`. A list under the user's hand holds the order it shows, with every
// Bot's latest details, and takes the server's once the last hold is released.
describe('holding the order of the Bots', () => {
  const PM: Bot = { ...CSO, handle: 'pm', display_name: 'Product', agent_name: 'pm', session_id: 'ses_pm' };
  const OPS: Bot = { ...CSO, handle: 'writer', display_name: 'Writer', agent_name: 'writer', session_id: 'ses_writer' };

  it('keeps the order shown while any hold is open, and moves once the last is released', async () => {
    const { api, stream } = fakeApi();
    apiRef.current = api;
    api.listBots.mockResolvedValue({ bots: [MAIN, CSO, PM], limit: { count: 2, max: 5 } });
    const latestRef: { current: ReturnType<typeof useBots> | null } = { current: null };
    const Probe = ({ onState }: { onState: (state: ReturnType<typeof useBots>) => void }) => {
      const state = useBots();
      useEffect(() => onState(state));
      return null;
    };
    render(
      <InstanceAuthorizationContext.Provider
        value={{
          remote: false,
          instanceKind: null,
          instanceRole: null,
          capabilities: { ...DENIED_INSTANCE_CAPABILITIES, is_instance_owner: true },
        }}
      >
        <BotsProvider>
          <Probe onState={(state) => { latestRef.current = state; }} />
        </BotsProvider>
      </InstanceAuthorizationContext.Provider>,
    );
    await flush();
    const shown = () => latestRef.current!.bots.map((bot) => `${bot.handle}:${bot.display_name}`);
    expect(shown()).toEqual(['main:', 'cso:Security Lead', 'pm:Product']);

    let releaseCard = () => {};
    let releaseStrip = () => {};
    act(() => {
      releaseStrip = latestRef.current!.holdOrder();
      releaseCard = latestRef.current!.holdOrder();
    });
    // The user writes to PM elsewhere, renames it, and adds a Bot: the details and the new Bot show, in place.
    api.listBots.mockResolvedValue({
      bots: [MAIN, { ...PM, display_name: 'Product Lead' }, OPS, CSO],
      limit: { count: 3, max: 5 },
    });
    act(() => stream.handlers?.onBotsChanged?.({ handle: 'pm' }));
    await flush();
    expect(shown()).toEqual(['main:', 'cso:Security Lead', 'pm:Product Lead', 'writer:Writer']);

    act(() => releaseCard());
    act(() => releaseCard());
    expect(shown()).toEqual(['main:', 'cso:Security Lead', 'pm:Product Lead', 'writer:Writer']);
    act(() => releaseStrip());
    expect(shown()).toEqual(['main:', 'pm:Product Lead', 'writer:Writer', 'cso:Security Lead']);
  });
});
