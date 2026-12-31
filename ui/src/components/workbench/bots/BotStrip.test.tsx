/* @vitest-environment jsdom */

import { useEffect } from 'react';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { MemoryRouter, useLocation } from 'react-router-dom';

import { BotsContext, type BotsState } from '../../../context/BotsContext';
import { InstanceAuthorizationContext } from '../../../context/InstanceAuthorizationContext';
import { UnsavedChangesContext } from '../../../context/unsavedChangesContext';
import type { Bot } from '../../../lib/bots';
import { capabilitiesFor } from '../../../lib/testing/instanceRoleCapabilities';
import { BotHoldProvider } from './BotHold';
import { BotHoldContext, useBotHold, type HeldBot } from './BotHoldContext';
import { BotStrip } from './BotStrip';

const avatarSlotRenderCounts = vi.hoisted(() => new Map<string, number>());

vi.mock('../../ui/bot-avatar', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../ui/bot-avatar')>();
  return {
    ...actual,
    BotAvatar: (props: React.ComponentProps<typeof actual.BotAvatar>) => {
      if (props.size === 40) {
        avatarSlotRenderCounts.set(props.name, (avatarSlotRenderCounts.get(props.name) ?? 0) + 1);
      }
      return actual.BotAvatar(props);
    },
  };
});

const api = vi.hoisted(() => ({
  removeBot: vi.fn(),
  getBotRemovalCounts: vi.fn(async () => ({ waits: 0, stoppedCommands: 0, groups: 0, direct: 0 })),
  listInbox: vi.fn(),
  listSessionMessages: vi.fn(),
  sendSessionMessage: vi.fn(),
}));
const showToast = vi.hoisted(() => vi.fn());

vi.mock('../../../context/ApiContext', async () => {
  const actual = await vi.importActual<typeof import('../../../context/ApiContext')>('../../../context/ApiContext');
  return { ...actual, useApi: () => api };
});
vi.mock('../../../context/ToastContext', () => ({ useToast: () => ({ showToast }) }));
vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, values?: Record<string, unknown>) => (values ? `${key}:${JSON.stringify(values)}` : key),
  }),
}));

vi.stubGlobal('ResizeObserver', class {
  observe() {}
  unobserve() {}
  disconnect() {}
});

const bot = (handle: string, displayName: string, builtin = false): Bot => ({
  handle,
  display_name: displayName,
  avatar: null,
  role: '',
  agent_name: handle,
  session_id: `ses_${handle}`,
  builtin,
});

const bots = [bot('main', '', true), bot('cso', 'Security lead')];

const state = (extra: Partial<BotsState> = {}): BotsState => ({
  enabled: true,
  canManage: true,
  bots,
  loaded: true,
  listed: true,
  mainBot: bots[0],
  limit: { count: 1, max: 5 },
  atLimit: false,
  statusBySession: {},
  botForSession: (sessionId) => bots.find((each) => each.session_id === sessionId),
  botForAgent: (name) => bots.find((each) => each.agent_name === name),
  botForHandle: (handle) => bots.find((each) => each.handle === handle),
  displayName: (each) => each.display_name || 'Vibey',
  afterWrite: vi.fn().mockResolvedValue(undefined),
  holdOrder: () => () => undefined,
  setHideDetails: vi.fn().mockResolvedValue(true),
  openProfile: vi.fn(),
  profileRequest: null,
  closeProfile: vi.fn(),
  ...extra,
});

const renderStrip = (value: BotsState, placement?: 'sidebar' | 'page') => render(
  <UnsavedChangesContext.Provider value={{ setRegistration: () => {}, authorizeRouteAction: () => null }}>
    <BotsContext.Provider value={value}>
      <MemoryRouter>
        <BotStrip unreadBySession={{}} placement={placement} />
      </MemoryRouter>
    </BotsContext.Provider>
  </UnsavedChangesContext.Provider>,
);

describe('BotStrip', () => {
  afterEach(() => {
    cleanup();
    avatarSlotRenderCounts.clear();
    vi.clearAllMocks();
    vi.useRealTimers();
    vi.restoreAllMocks();
    Reflect.deleteProperty(window, '__AVIBE_DESKTOP_SHELL__');
    Reflect.deleteProperty(window, 'avibeNative');
    Reflect.deleteProperty(window, '__AVIBE_DESKTOP_PET_SETTINGS__');
    Reflect.deleteProperty(window, '__TAURI_INTERNALS__');
  });

  it('leaves a persisted Mini digit binding to Mini while other Bot chords remain usable', async () => {
    Object.defineProperty(navigator, 'platform', { configurable: true, value: 'MacIntel' });
    Object.defineProperty(window, '__AVIBE_DESKTOP_SHELL__', { configurable: true, value: true });
    Object.defineProperty(window, '__AVIBE_DESKTOP_PET_SETTINGS__', { configurable: true, value: true });
    const saved = { enabled: false, toggle_shortcut: 'Super+Digit2', voice_shortcut: 'Alt+KeyZ', voice_mode: 'hold', errors: [] };
    const invoke = vi.fn().mockResolvedValue(saved);
    Object.defineProperty(window, '__TAURI_INTERNALS__', { configurable: true, value: { invoke } });
    renderStrip(state());
    await waitFor(() => expect(screen.getByRole('button', { name: 'Security lead' }).hasAttribute('aria-keyshortcuts')).toBe(false));
    const occupied = new KeyboardEvent('keydown', { code: 'Digit2', metaKey: true, cancelable: true });
    window.dispatchEvent(occupied);
    expect(occupied.defaultPrevented).toBe(false);
    const available = new KeyboardEvent('keydown', { code: 'Digit1', metaKey: true, cancelable: true });
    window.dispatchEvent(available);
    expect(available.defaultPrevented).toBe(true);
    expect(invoke.mock.calls.every(([command]) => command === 'pet_settings')).toBe(true);
  });

  it.each(['Web', 'iOS'])('does not register Bot keyboard listeners in %s, regardless of Apple platform', (host) => {
    vi.useFakeTimers();
    Object.defineProperty(navigator, 'platform', { configurable: true, value: 'MacIntel' });
    if (host === 'iOS') {
      Object.defineProperty(window, 'avibeNative', { configurable: true, value: {
        contract: 1, platform: 'ios', shellVersion: 'test', capabilities: {},
        call: vi.fn(), on: () => () => {},
      } });
    }
    const addListener = vi.spyOn(window, 'addEventListener');
    renderStrip(state());
    expect(addListener.mock.calls.filter(([type]) => type === 'keydown' || type === 'keyup')).toHaveLength(0);
    fireEvent.keyDown(window, { code: 'MetaLeft', metaKey: true });
    act(() => vi.advanceTimersByTime(600));
    expect(document.querySelectorAll('[data-bot-shortcut-number]')).toHaveLength(0);
    for (let digit = 1; digit <= 9; digit++) {
      const event = new KeyboardEvent('keydown', { code: `Digit${digit}`, metaKey: true, cancelable: true });
      window.dispatchEvent(event);
      expect(event.defaultPrevented).toBe(false);
    }
    expect(screen.getByRole('button', { name: 'Vibey' }).hasAttribute('aria-keyshortcuts')).toBe(false);
  });

  it('uses the displayed order on Desktop, guards keyboard owners, and leaves Web alone', () => {
    Object.defineProperty(navigator, 'platform', { configurable: true, value: 'MacIntel' });
    const authorize = vi.fn(() => ({ runNavigation: (navigate: () => void) => navigate() }));
    const Path = () => <output data-testid="path">{useLocation().pathname}</output>;
    const Strip = ({ ordered = bots }: { ordered?: Bot[] }) => (
      <UnsavedChangesContext.Provider value={{ setRegistration: () => {}, authorizeRouteAction: authorize }}>
        <BotsContext.Provider value={state({ bots: ordered })}>
          <MemoryRouter>
            <BotStrip unreadBySession={{}} />
            <Path />
            <textarea aria-label="composer" />
          </MemoryRouter>
        </BotsContext.Provider>
      </UnsavedChangesContext.Provider>
    );
    const view = render(<Strip />);
    const input = screen.getByRole('textbox');
    input.focus();
    fireEvent.keyDown(input, { code: 'Digit2', metaKey: true });
    expect(screen.getByTestId('path').textContent).toBe('/');
    expect(screen.getByRole('button', { name: 'Vibey' }).title).toBe('');

    Object.defineProperty(window, '__AVIBE_DESKTOP_SHELL__', { configurable: true, value: true });
    view.rerender(<Strip />);
    // No browser tooltip in the Mac app either: the card and the held ⌘ tell the shortcut.
    expect(screen.getByRole('button', { name: 'Vibey' }).title).toBe('');
    expect(screen.getByRole('button', { name: 'Vibey' }).getAttribute('aria-keyshortcuts')).toBe('Meta+1');
    fireEvent.keyDown(input, { code: 'Digit2', metaKey: true });
    expect(screen.getByTestId('path').textContent).toBe('/chat/ses_cso');
    expect(authorize).toHaveBeenCalledTimes(1);
    fireEvent.keyDown(input, { code: 'Digit2', metaKey: true });
    fireEvent.keyDown(input, { code: 'Digit9', metaKey: true });
    expect(authorize).toHaveBeenCalledTimes(1);
    view.rerender(<Strip ordered={[...bots].reverse()} />);
    fireEvent.keyDown(input, { code: 'Digit2', metaKey: true });
    expect(screen.getByTestId('path').textContent).toBe('/chat/ses_main');

    for (const attributes of [
      { 'data-window-id': 'terminal' },
      { 'role': 'dialog', 'aria-modal': 'true' },
      { 'data-shortcut-capture': 'active' },
    ]) {
      const owner = document.createElement('div');
      for (const [name, value] of Object.entries(attributes)) owner.setAttribute(name, value);
      const field = document.createElement('input');
      owner.appendChild(field);
      document.body.appendChild(owner);
      field.focus();
      fireEvent.keyDown(field, { code: 'Digit1', metaKey: true });
      expect(screen.getByTestId('path').textContent).toBe('/chat/ses_main');
      owner.remove();
    }
    input.focus();
    fireEvent.keyDown(input, { code: 'Digit1', altKey: true });
    expect(screen.getByTestId('path').textContent).toBe('/chat/ses_main');
    fireEvent.keyDown(input, { code: 'Digit1', metaKey: true });
    expect(screen.getByTestId('path').textContent).toBe('/chat/ses_cso');
  });

  it('shows the first nine numbers only while the Desktop modifier hold is active', () => {
    vi.useFakeTimers();
    Object.defineProperty(navigator, 'platform', { configurable: true, value: 'MacIntel' });
    Object.defineProperty(window, '__AVIBE_DESKTOP_SHELL__', { configurable: true, value: true });
    renderStrip(state({ bots: Array.from({ length: 10 }, (_, n) => bot(`bot${n}`, `Bot ${n}`)) }));
    fireEvent.keyDown(window, { code: 'MetaLeft', metaKey: true });
    act(() => vi.advanceTimersByTime(149));
    expect(document.querySelectorAll('[data-bot-shortcut-number]')).toHaveLength(0);
    act(() => vi.advanceTimersByTime(1));
    expect(document.querySelectorAll('[data-bot-shortcut-number]')).toHaveLength(9);
    fireEvent.keyDown(window, { code: 'KeyA', metaKey: true });
    expect(document.querySelectorAll('[data-bot-shortcut-number]')).toHaveLength(0);
    fireEvent.keyUp(window, { code: 'MetaLeft' });
  });

  // ui/design: agents/bots-redesign/remove-bot: the strip removes a Bot through the
  // same confirmation as the Agents page, which says its conversation and memory stay.
  it('asks before removing a Bot from its menu, and removes it only on confirmation', async () => {
    api.removeBot.mockResolvedValue(undefined);
    const value = state();
    render(
      <UnsavedChangesContext.Provider value={{ setRegistration: () => {}, authorizeRouteAction: () => null }}>
        <BotsContext.Provider value={value}>
          <MemoryRouter>
            <BotStrip unreadBySession={{}} />
          </MemoryRouter>
        </BotsContext.Provider>
      </UnsavedChangesContext.Provider>,
    );

    fireEvent.contextMenu(screen.getByRole('button', { name: 'Security lead' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: 'bots.menu.remove' }));

    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByText('bots.removeConfirm.title:{"name":"Security lead"}')).toBeTruthy();
    expect(api.removeBot).not.toHaveBeenCalled();

    const confirm = within(dialog).getByRole<HTMLButtonElement>('button', { name: 'bots.menu.remove' });
    await waitFor(() => expect(confirm.disabled).toBe(false));
    fireEvent.click(confirm);
    await waitFor(() => expect(api.removeBot).toHaveBeenCalledWith('cso'));
    expect(showToast).toHaveBeenCalledWith('bots.removed:{"name":"Security lead"}', 'success');
    expect(value.afterWrite).toHaveBeenCalled();
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
  });

  it('keeps the returned chat open when removing a from_chat Bot from the strip', async () => {
    api.removeBot.mockResolvedValue(undefined);
    const promoted: Bot = {
      ...bot('designer', 'Designer'),
      session_id: 'sesabc1234567',
      from_chat: { title: 'Mobile interaction design', project_name: 'avibe' },
    };
    const all = [bot('main', '', true), promoted];
    const value = state({
      bots: all,
      botForSession: (sessionId) => all.find((each) => each.session_id === sessionId),
    });
    const LocationEcho = () => <span data-testid="loc">{useLocation().pathname}</span>;
    render(
      <UnsavedChangesContext.Provider value={{ setRegistration: () => {}, authorizeRouteAction: () => null }}>
        <BotsContext.Provider value={value}>
          <MemoryRouter initialEntries={['/chat/sesabc1234567']}>
            <LocationEcho />
            <BotStrip unreadBySession={{}} />
          </MemoryRouter>
        </BotsContext.Provider>
      </UnsavedChangesContext.Provider>,
    );

    fireEvent.contextMenu(screen.getByRole('button', { name: 'Designer' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: 'bots.menu.remove' }));

    const dialog = await screen.findByRole('dialog');
    const confirm = within(dialog).getByRole<HTMLButtonElement>('button', { name: 'bots.menu.remove' });
    await waitFor(() => expect(confirm.disabled).toBe(false));
    fireEvent.click(confirm);

    await waitFor(() => expect(api.removeBot).toHaveBeenCalledWith('designer'));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(screen.getByTestId('loc').textContent).toBe('/chat/sesabc1234567');
  });

  // docs/plans/bots.md D12; ui/design: sidebar/bots/at-limit. The strip's room goes to the
  // Bots: with every place taken there is no Add at all, not a disabled one.
  it('offers Add while a place is free and drops it once every place is taken', () => {
    const free = state();
    const view = renderStrip(free);
    fireEvent.click(screen.getByRole('button', { name: 'bots.addLabel' }));
    expect(free.openProfile).toHaveBeenCalledWith({ kind: 'create' });

    view.rerender(
      <UnsavedChangesContext.Provider value={{ setRegistration: () => {}, authorizeRouteAction: () => null }}>
        <BotsContext.Provider value={state({ limit: { count: 8, max: 8 }, atLimit: true })}>
          <MemoryRouter>
            <BotStrip unreadBySession={{}} />
          </MemoryRouter>
        </BotsContext.Provider>
      </UnsavedChangesContext.Provider>,
    );
    expect(screen.queryByRole('button', { name: 'bots.addLabel' })).toBeNull();
    expect(screen.queryByText('bots.add')).toBeNull();
    expect(screen.getByRole('button', { name: 'Security lead' })).toBeTruthy();
  });

  // The hover card says what the lists say: the words of the message its time is of, also when the
  // reader wrote it, and not the Bot's older reply.
  it('shows the last message of the chat in the hover card, whoever wrote it', async () => {
    api.listInbox.mockResolvedValue({ sessions: [{
      session_id: 'ses_cso',
      preview_text: 'Found 2 issues',
      summary: { text: 'Fix both today', speaker: { kind: 'you' } },
      last_activity_at: new Date().toISOString(),
    }] });
    vi.useFakeTimers();
    renderStrip(state());
    fireEvent.mouseEnter(document.querySelector('[data-bot-handle="cso"]')!);
    await act(async () => { await vi.advanceTimersByTimeAsync(5_000); });

    expect(screen.getByText(/^topics\.summary\.you.*Fix both today/)).toBeTruthy();
    expect(screen.queryByText(/Found 2 issues/)).toBeNull();
    expect(api.listInbox).toHaveBeenCalledWith(expect.objectContaining({ onlySession: 'ses_cso', limit: 1 }));
  });

  it('opens the card after five seconds on one avatar in the sidebar, and begins anew on the next', () => {
    vi.useFakeTimers();
    api.listInbox.mockReturnValue(new Promise(() => {}));
    renderStrip(state());
    const slot = (handle: string) => document.querySelector(`[data-bot-handle="${handle}"]`)!;
    fireEvent.mouseEnter(slot('cso'));
    act(() => vi.advanceTimersByTime(4_900));
    expect(screen.queryByRole('dialog')).toBeNull();
    fireEvent.mouseLeave(slot('cso'));
    fireEvent.mouseEnter(slot('main'));
    act(() => vi.advanceTimersByTime(4_900));
    expect(screen.queryByRole('dialog')).toBeNull();
    act(() => vi.advanceTimersByTime(100));
    expect(screen.getByRole('dialog').textContent).toContain('"handle":"main"');
  });

  it('gives up a waiting card on a right-click on the name, and when the Bot moves under the pointer', () => {
    vi.useFakeTimers();
    api.listInbox.mockReturnValue(new Promise(() => {}));
    const tree = (ordered: Bot[]) => (
      <UnsavedChangesContext.Provider value={{ setRegistration: () => {}, authorizeRouteAction: () => null }}>
        <BotsContext.Provider value={state({ bots: ordered, canManage: false })}>
          <MemoryRouter><BotStrip unreadBySession={{}} /></MemoryRouter>
        </BotsContext.Provider>
      </UnsavedChangesContext.Provider>
    );
    const three = [...bots, bot('pm', 'Product')];
    const view = render(tree(three));
    const pm = document.querySelector<HTMLElement>('[data-bot-handle="pm"]')!;
    fireEvent.mouseEnter(pm);
    act(() => vi.advanceTimersByTime(2_000));
    fireEvent.pointerDown(within(pm).getByText('Product'), { button: 2 });
    act(() => vi.advanceTimersByTime(6_000));
    expect(screen.queryByRole('dialog')).toBeNull();

    fireEvent.mouseLeave(pm);
    fireEvent.mouseEnter(pm);
    act(() => vi.advanceTimersByTime(2_000));
    view.rerender(tree([three[0], three[2]]));
    act(() => vi.advanceTimersByTime(6_000));
    expect(screen.queryByRole('dialog')).toBeNull();
    // It is not shut out: the next visit opens it.
    fireEvent.mouseLeave(pm);
    fireEvent.mouseEnter(pm);
    act(() => vi.advanceTimersByTime(5_000));
    expect(screen.getByRole('dialog')).toBeTruthy();
  });

  it("keeps the phone page's card and tooltips as they are", () => {
    vi.useFakeTimers();
    api.listInbox.mockReturnValue(new Promise(() => {}));
    renderStrip(state(), 'page');
    expect(screen.getByRole('button', { name: 'Security lead' }).title).toBe('Security lead');
    fireEvent.mouseEnter(document.querySelector('[data-bot-handle="cso"]')!);
    act(() => vi.advanceTimersByTime(350));
    expect(screen.getByRole('dialog')).toBeTruthy();
  });

  it('repeats a name in the browser tooltip only where the slot cuts it off', () => {
    renderStrip(state());
    const slot = document.querySelector('[data-bot-handle="cso"]')!;
    const button = screen.getByRole('button', { name: 'Security lead' });
    const label = within(slot as HTMLElement).getByText('Security lead');
    fireEvent.mouseEnter(slot);
    expect([button.title, label.title]).toEqual(['', '']);
    fireEvent.mouseLeave(slot);
    Object.defineProperty(label, 'scrollWidth', { configurable: true, value: 70 });
    Object.defineProperty(label, 'clientWidth', { configurable: true, value: 50 });
    fireEvent.mouseEnter(slot);
    expect([button.title, label.title]).toEqual(['Security lead', 'Security lead']);
  });

  it('slides an avatar from its old row to its new one', () => {
    const at = (element: HTMLElement) => Array.from(element.parentElement!.children).indexOf(element);
    vi.spyOn(HTMLElement.prototype, 'offsetLeft', 'get').mockImplementation(function (this: HTMLElement) { return (at(this) % 4) * 54; });
    vi.spyOn(HTMLElement.prototype, 'offsetTop', 'get').mockImplementation(function (this: HTMLElement) { return Math.floor(at(this) / 4) * 66; });
    const moved: Record<string, string> = {};
    const animate = function (this: HTMLElement, frames: Keyframe[]) { moved[this.dataset.botHandle!] = String(frames[0].transform); };
    Object.defineProperty(HTMLElement.prototype, 'animate', { configurable: true, value: animate });
    try {
      const six = ['main', 'a', 'b', 'c', 'd', 'e'].map((handle) => bot(handle, handle));
      const tree = (ordered: Bot[]) => (
        <UnsavedChangesContext.Provider value={{ setRegistration: () => {}, authorizeRouteAction: () => null }}>
          <BotsContext.Provider value={state({ bots: ordered })}>
            <MemoryRouter><BotStrip unreadBySession={{}} /></MemoryRouter>
          </BotsContext.Provider>
        </UnsavedChangesContext.Provider>
      );
      const view = render(tree(six));
      view.rerender(tree([six[0], six[4], six[1], six[2], six[3], six[5]]));
      expect(moved).toEqual({
        a: 'translate(-54px, 0px)', b: 'translate(-54px, 0px)', c: 'translate(162px, -66px)', d: 'translate(-54px, 66px)',
      });
    } finally {
      Reflect.deleteProperty(HTMLElement.prototype, 'animate');
    }
  });

  it('leaves the Bot in place when the confirmation is cancelled', async () => {
    render(
      <UnsavedChangesContext.Provider value={{ setRegistration: () => {}, authorizeRouteAction: () => null }}>
        <BotsContext.Provider value={state()}>
          <MemoryRouter>
            <BotStrip unreadBySession={{}} />
          </MemoryRouter>
        </BotsContext.Provider>
      </UnsavedChangesContext.Provider>,
    );

    fireEvent.contextMenu(screen.getByRole('button', { name: 'Security lead' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: 'bots.menu.remove' }));
    const dialog = await screen.findByRole('dialog');
    fireEvent.click(within(dialog).getByRole('button', { name: 'common.cancel' }));

    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(api.removeBot).not.toHaveBeenCalled();
  });

  it.each([
    { label: 'reads only', canManage: false, expectsManagement: false },
    { label: 'reads and chats', canManage: false, expectsManagement: false },
    { label: 'owner', canManage: true, expectsManagement: true },
  ])('$label: opens a Bot on click and shows Add / context menu only when canManage=$expectsManagement', async ({ canManage, expectsManagement }) => {
    const authorize = vi.fn(() => ({ runNavigation: (navigate: () => void) => navigate() }));
    const Path = () => <output data-testid="path">{useLocation().pathname}</output>;
    const value = state({ canManage, limit: canManage ? { count: 1, max: 5 } : null });
    render(
      <UnsavedChangesContext.Provider value={{ setRegistration: () => {}, authorizeRouteAction: authorize }}>
        <BotsContext.Provider value={value}>
          <MemoryRouter initialEntries={['/projects']}>
            <BotStrip unreadBySession={{ ses_cso: 2 }} />
            <Path />
          </MemoryRouter>
        </BotsContext.Provider>
      </UnsavedChangesContext.Provider>,
    );

    const csoButton = screen.getByRole('button', { name: 'bots.slotLabelUnread:{"name":"Security lead","count":2}' });
    expect(screen.getByRole('button', { name: 'Vibey' })).toBeTruthy();
    if (expectsManagement) {
      expect(screen.getByRole('button', { name: 'bots.addLabel' })).toBeTruthy();
    } else {
      expect(screen.queryByRole('button', { name: 'bots.addLabel' })).toBeNull();
      expect(screen.queryByText('bots.add')).toBeNull();
    }

    fireEvent.contextMenu(csoButton);
    if (expectsManagement) {
      expect(await screen.findByRole('menuitem', { name: 'bots.menu.editProfile' })).toBeTruthy();
      expect(screen.getByRole('menuitem', { name: 'bots.menu.remove' })).toBeTruthy();
    } else {
      expect(screen.queryByRole('menu')).toBeNull();
      expect(screen.queryByRole('menuitem', { name: 'bots.menu.editProfile' })).toBeNull();
      expect(screen.queryByRole('menuitem', { name: 'bots.menu.remove' })).toBeNull();
    }

    fireEvent.click(csoButton);
    expect(screen.getByTestId('path').textContent).toBe('/chat/ses_cso');
  });

  it('hides the strip for a non-owner when the readable roster is empty', () => {
    const { container } = renderStrip(state({ canManage: false, bots: [], mainBot: null, limit: null }));
    expect(container.firstChild).toBeNull();
  });

  it('attaches ResizeObserver and touchmove listener once a non-owner roster arrives asynchronously', () => {
    const observed: Element[] = [];
    vi.stubGlobal('ResizeObserver', class {
      observe(target: Element) { observed.push(target); }
      unobserve() {}
      disconnect() {}
    });
    const addListener = vi.spyOn(HTMLElement.prototype, 'addEventListener');
    const view = renderStrip(state({ canManage: false, bots: [], mainBot: null, limit: null }));
    expect(observed).toHaveLength(0);

    view.rerender(
      <UnsavedChangesContext.Provider value={{ setRegistration: () => {}, authorizeRouteAction: () => null }}>
        <BotsContext.Provider value={state({ canManage: false, bots, mainBot: bots[0], limit: null })}>
          <MemoryRouter>
            <BotStrip unreadBySession={{}} />
          </MemoryRouter>
        </BotsContext.Provider>
      </UnsavedChangesContext.Provider>,
    );
    expect(observed.some((el) => el.hasAttribute('data-bot-strip-row'))).toBe(true);
    expect(addListener.mock.calls.some(([type, , opts]) => type === 'touchmove' && typeof opts === 'object' && opts?.passive === false)).toBe(true);
  });

  // ui/design: home/main-bot-unavailable/strip-invalid, home/main-bot-unavailable/strip-archived
  it('disables the main Bot slot in main_session_invalid while other Bots remain openable by click and shortcut', () => {
    Object.defineProperty(navigator, 'platform', { configurable: true, value: 'MacIntel' });
    Object.defineProperty(window, '__AVIBE_DESKTOP_SHELL__', { configurable: true, value: true });
    const authorize = vi.fn(() => ({ runNavigation: (navigate: () => void) => navigate() }));
    const Path = () => <output data-testid="path">{useLocation().pathname}</output>;
    render(
      <UnsavedChangesContext.Provider value={{ setRegistration: () => {}, authorizeRouteAction: authorize }}>
        <BotsContext.Provider value={state({ mainBotUnavailable: 'main_session_invalid', statusBySession: { ses_main: 'running', ses_cso: 'running' } })}>
          <MemoryRouter initialEntries={['/']}>
            <BotStrip unreadBySession={{ ses_main: 4, ses_cso: 2 }} />
            <Path />
          </MemoryRouter>
        </BotsContext.Provider>
      </UnsavedChangesContext.Provider>,
    );

    const mainButton = screen.getByRole('button', { name: 'Vibey' }) as HTMLButtonElement;
    expect(mainButton.disabled).toBe(true);
    expect(mainButton.title).toBe('workbench.home.mainBotUnavailable');
    const describedBy = mainButton.getAttribute('aria-describedby');
    expect(describedBy).toBeTruthy();
    expect(document.getElementById(describedBy!)?.textContent).toBe('workbench.home.mainBotUnavailable');
    expect(mainButton.hasAttribute('aria-keyshortcuts')).toBe(false);
    fireEvent.click(mainButton);
    fireEvent.contextMenu(mainButton);
    fireEvent.mouseEnter(document.querySelector('[data-bot-handle="main"]')!);
    fireEvent.keyDown(window, { code: 'Digit1', metaKey: true });
    expect(screen.getByTestId('path').textContent).toBe('/');
    expect(screen.queryByRole('menu')).toBeNull();
    expect(api.listInbox).not.toHaveBeenCalled();

    const csoButton = screen.getByRole('button', { name: 'bots.slotLabelUnread:{"name":"Security lead","count":2}' });
    fireEvent.click(csoButton);
    expect(screen.getByTestId('path').textContent).toBe('/chat/ses_cso');
  });

  it('keeps other Bots and Add usable when the main Bot is absent in main_session_archived', () => {
    const authorize = vi.fn(() => ({ runNavigation: (navigate: () => void) => navigate() }));
    const Path = () => <output data-testid="path">{useLocation().pathname}</output>;
    const value = state({ bots: [bots[1]], mainBot: null, mainBotUnavailable: 'main_session_archived' });
    render(
      <UnsavedChangesContext.Provider value={{ setRegistration: () => {}, authorizeRouteAction: authorize }}>
        <BotsContext.Provider value={value}>
          <MemoryRouter initialEntries={['/']}>
            <BotStrip unreadBySession={{ ses_cso: 2 }} />
            <Path />
          </MemoryRouter>
        </BotsContext.Provider>
      </UnsavedChangesContext.Provider>,
    );

    expect(screen.queryByRole('button', { name: 'Vibey' })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'bots.slotLabelUnread:{"name":"Security lead","count":2}' }));
    expect(screen.getByTestId('path').textContent).toBe('/chat/ses_cso');
    fireEvent.click(screen.getByRole('button', { name: 'bots.addLabel' }));
    expect(value.openProfile).toHaveBeenCalledWith({ kind: 'create' });
  });

  it('renders PressRing with CSS animation and zero per-frame re-renders across BotHoldProvider and BotStrip during pressing', async () => {
    vi.useFakeTimers();
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url;
      if (url.includes('/api/asr/status')) {
        return new Response(JSON.stringify({ available: true, consent: 'granted' }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      return new Response(JSON.stringify({}), { status: 200, headers: { 'Content-Type': 'application/json' } });
    });
    api.listSessionMessages.mockResolvedValue({
      messages: [
        { author: 'user', type: 'user', text: 'hello', content: {} },
        { author: 'agent', type: 'result', text: 'hi there', content: {} },
      ],
      next_after_id: null,
    });
    let consumerRenders = 0;
    const StripWithCounter = () => {
      useBotHold();
      useEffect(() => {
        consumerRenders += 1;
      });
      return <BotStrip unreadBySession={{}} />;
    };
    try {
      const { container } = render(
        <UnsavedChangesContext.Provider value={{ setRegistration: () => {}, authorizeRouteAction: () => null }}>
          <InstanceAuthorizationContext.Provider
            value={{ remote: false, instanceKind: null, instanceRole: null, capabilities: capabilitiesFor('owner') }}
          >
            <BotsContext.Provider value={state()}>
              <MemoryRouter>
                <BotHoldProvider>
                  <StripWithCounter />
                </BotHoldProvider>
              </MemoryRouter>
            </BotsContext.Provider>
          </InstanceAuthorizationContext.Provider>
        </UnsavedChangesContext.Provider>,
      );
      await act(async () => {
        await Promise.resolve();
        await Promise.resolve();
      });

      const csoButton = container.querySelector<HTMLButtonElement>('[data-bot-hold-anchor="cso"]')!;
      expect(csoButton).toBeTruthy();

      fireEvent.pointerDown(csoButton, { button: 0, pointerId: 1, pointerType: 'mouse', clientX: 20, clientY: 20 });
      await act(async () => { vi.advanceTimersByTime(50); });
      expect(container.querySelector('.voice-press-ring-fill')).toBeNull();
      expect(api.listSessionMessages).not.toHaveBeenCalled();

      // At ringDelayMs (100 ms): CSS-animated PressRing mounts and context prefetch starts once.
      await act(async () => { vi.advanceTimersByTime(50); });
      const ringCircle = container.querySelector<SVGCircleElement>('.voice-press-ring-fill');
      expect(ringCircle).not.toBeNull();
      expect(ringCircle!.style.getPropertyValue('--voice-press-ring-duration')).toBe('250ms');
      expect(api.listSessionMessages).toHaveBeenCalledTimes(1);
      expect(api.listSessionMessages).toHaveBeenCalledWith('ses_cso', expect.objectContaining({ tail: true, cache: false }));

      // Throughout the remaining 240 ms of the 250 ms ring fill: zero BotStrip re-renders.
      const rendersAtRingStart = consumerRenders;
      for (let frame = 0; frame < 15; frame += 1) {
        await act(async () => { vi.advanceTimersByTime(16); });
      }
      expect(consumerRenders).toBe(rendersAtRingStart);

      fireEvent.pointerUp(window, { pointerId: 1, clientX: 20, clientY: 20 });
    } finally {
      fetchSpy.mockRestore();
      vi.useRealTimers();
    }
  });

  it('renders the locked breathing halo as a sibling outside BotAvatar overflow-hidden, and omits it when interrupted', () => {
    const renderWithHeld = (held: HeldBot) => render(
      <UnsavedChangesContext.Provider value={{ setRegistration: () => {}, authorizeRouteAction: () => null }}>
        <BotsContext.Provider value={state()}>
          <BotHoldContext.Provider value={{ held }}>
            <MemoryRouter>
              <BotStrip unreadBySession={{}} />
            </MemoryRouter>
          </BotHoldContext.Provider>
        </BotsContext.Provider>
      </UnsavedChangesContext.Provider>,
    );

    const lockedView = renderWithHeld({ handle: 'cso', phase: 'locked', progress: 1, pointer: 'mouse' });
    const csoButton = lockedView.container.querySelector<HTMLButtonElement>('[data-bot-hold-anchor="cso"]')!;
    expect(csoButton.className).toContain('isolate');

    const avatar = csoButton.querySelector<HTMLElement>('.bot-avatar')!;
    expect(avatar.className).toContain('overflow-hidden');
    expect(avatar.className).toContain('shadow-glow-sm-mint');
    expect(avatar.className).not.toContain('voice-avatar-breathe');

    const halo = csoButton.querySelector<HTMLElement>('.voice-avatar-breathe-halo');
    expect(halo).not.toBeNull();
    expect(halo!.parentElement).toBe(csoButton);
    expect(avatar.contains(halo)).toBe(false);
    expect(halo!.closest('.overflow-hidden')).toBeNull();

    lockedView.unmount();

    const interruptedView = renderWithHeld({ handle: 'cso', phase: 'interrupted', progress: 1, pointer: 'mouse' });
    const interruptedButton = interruptedView.container.querySelector<HTMLButtonElement>('[data-bot-hold-anchor="cso"]')!;
    expect(interruptedButton.querySelector('.voice-avatar-breathe-halo')).toBeNull();
  });

  it('skips BotStrip re-renders on unchanged parent updates and isolates BotSlots from unrelated session & sibling Bot churn', () => {
    const stableAuthorize = () => null;
    const stableOpenProfile = vi.fn();
    const stableHoldOrder = () => () => undefined;
    const stableAfterWrite = vi.fn().mockResolvedValue(undefined);
    const stableSetHideDetails = vi.fn().mockResolvedValue(true);
    const stableCloseProfile = vi.fn();
    const stableBotForSession = (sessionId: string | null | undefined) => bots.find((each) => each.session_id === sessionId);
    const stableBotForAgent = (name: string | null | undefined) => bots.find((each) => each.agent_name === name);
    const stableBotForHandle = (handle: string | null | undefined) => bots.find((each) => each.handle === handle);
    const stableDisplayName = vi.fn((each: Bot) => each.display_name || 'Vibey');

    const makeStableBotsState = (statusBySession: BotsState['statusBySession']): BotsState => ({
      enabled: true,
      canManage: true,
      bots,
      loaded: true,
      listed: true,
      mainBot: bots[0],
      limit: { count: 1, max: 5 },
      atLimit: false,
      statusBySession,
      botForSession: stableBotForSession,
      botForAgent: stableBotForAgent,
      botForHandle: stableBotForHandle,
      displayName: stableDisplayName,
      afterWrite: stableAfterWrite,
      holdOrder: stableHoldOrder,
      setHideDetails: stableSetHideDetails,
      openProfile: stableOpenProfile,
      profileRequest: null,
      closeProfile: stableCloseProfile,
    });

    const unsavedValue = { setRegistration: () => {}, authorizeRouteAction: stableAuthorize };

    const SidebarLikeParent = ({
      unreadBySession,
      parentTick,
    }: {
      unreadBySession: Record<string, number>;
      parentTick: number;
    }) => (
      <div data-parent-tick={parentTick}>
        <BotStrip unreadBySession={unreadBySession} />
      </div>
    );

    const Harness = ({
      botsState,
      unreadBySession,
      parentTick,
    }: {
      botsState: BotsState;
      unreadBySession: Record<string, number>;
      parentTick: number;
    }) => (
      <UnsavedChangesContext.Provider value={unsavedValue}>
        <BotsContext.Provider value={botsState}>
          <MemoryRouter>
            <SidebarLikeParent unreadBySession={unreadBySession} parentTick={parentTick} />
          </MemoryRouter>
        </BotsContext.Provider>
      </UnsavedChangesContext.Provider>
    );

    const initialBotsState = makeStableBotsState({ ses_main: 'idle', ses_cso: 'idle' });
    const initialUnread = { ses_main: 0, ses_cso: 0 };
    const { rerender } = render(
      <Harness botsState={initialBotsState} unreadBySession={initialUnread} parentTick={0} />,
    );

    const stripDisplayNameCallsAfterMount = stableDisplayName.mock.calls.length;
    const mainAfterMount = avatarSlotRenderCounts.get('Vibey') ?? 0;
    const csoAfterMount = avatarSlotRenderCounts.get('Security lead') ?? 0;
    expect(stripDisplayNameCallsAfterMount).toBeGreaterThan(0);
    expect(mainAfterMount).toBeGreaterThan(0);
    expect(csoAfterMount).toBeGreaterThan(0);

    // 1. Parent re-renders with the SAME unreadBySession reference (e.g. sidebar project expand):
    //    BotStrip itself does ZERO renders (displayName not called), and ZERO BotSlots re-render.
    rerender(<Harness botsState={initialBotsState} unreadBySession={initialUnread} parentTick={1} />);
    expect(stableDisplayName.mock.calls.length).toBe(stripDisplayNameCallsAfterMount);
    expect(avatarSlotRenderCounts.get('Vibey')).toBe(mainAfterMount);
    expect(avatarSlotRenderCounts.get('Security lead')).toBe(csoAfterMount);

    // 2. Unread updates ONLY for an unrelated ordinary session (ses_unrelated):
    //    BotStrip re-renders once to read the new map, passes identical props -> ZERO BotSlots re-render!
    rerender(
      <Harness
        botsState={initialBotsState}
        unreadBySession={{ ses_main: 0, ses_cso: 0, ses_unrelated: 3 }}
        parentTick={2}
      />,
    );
    expect(stableDisplayName.mock.calls.length).toBeGreaterThan(stripDisplayNameCallsAfterMount);
    expect(avatarSlotRenderCounts.get('Vibey')).toBe(mainAfterMount);
    expect(avatarSlotRenderCounts.get('Security lead')).toBe(csoAfterMount);

    // 3. Unread updates ONLY for Bot A (ses_main: 0 -> 2):
    //    ONLY Bot A's slot re-renders (+1); sibling Bot B (Security lead) does ZERO re-renders!
    const unreadMainUpdated = { ses_main: 2, ses_cso: 0, ses_unrelated: 3 };
    rerender(
      <Harness botsState={initialBotsState} unreadBySession={unreadMainUpdated} parentTick={3} />,
    );
    expect(avatarSlotRenderCounts.get('Vibey')).toBe(mainAfterMount + 1);
    expect(avatarSlotRenderCounts.get('Security lead')).toBe(csoAfterMount);
    expect(screen.getByRole('button', { name: 'bots.slotLabelUnread:{"name":"Vibey","count":2}' })).toBeTruthy();

    // 4. statusBySession flips ONLY for Bot A (ses_main: idle -> running):
    //    ONLY Bot A's slot re-renders (+1); sibling Bot B does ZERO re-renders!
    const runningMainState = makeStableBotsState({ ses_main: 'running', ses_cso: 'idle' });
    rerender(
      <Harness botsState={runningMainState} unreadBySession={unreadMainUpdated} parentTick={4} />,
    );
    expect(avatarSlotRenderCounts.get('Vibey')).toBe(mainAfterMount + 2);
    expect(avatarSlotRenderCounts.get('Security lead')).toBe(csoAfterMount);
  });
});
