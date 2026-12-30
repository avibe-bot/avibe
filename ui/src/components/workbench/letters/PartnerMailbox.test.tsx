/* @vitest-environment jsdom */

import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import i18next from 'i18next';
import { I18nextProvider, initReactI18next } from 'react-i18next';

import { ApiContext } from '@/context/apiContextInstance';
import type { ApiContextType } from '@/context/ApiContext';
import { BotsContext, type BotsState } from '@/context/BotsContext';
import { InstanceAuthorizationContext } from '@/context/InstanceAuthorizationContext';
import en from '@/i18n/en.json';
import zh from '@/i18n/zh.json';
import {
  createFakePartnerMailboxServer,
  MAILBOX_SCENE_FIXTURES,
} from '@/lib/__fixtures__/partnerMailboxServer';
import type { WorkbenchEventHandlers } from '@/lib/apiClient/types';
import type { Bot } from '@/lib/bots';
import { RouteSurfaceActiveContext } from '@/lib/routeSurfaceActivity';
import {
  DENIED_INSTANCE_CAPABILITIES,
  OWNER_INSTANCE_CAPABILITIES,
  type InstanceCapabilities,
} from '@/lib/sessionInfo';

const mockIsMobile = vi.hoisted(() => ({ value: false }));
vi.mock('@/lib/useIsMobile', () => ({
  useIsMobile: () => mockIsMobile.value,
}));

const apiFetchMock = vi.hoisted(() => vi.fn<(path: string, init?: RequestInit) => Promise<Response>>());
vi.mock('@/lib/apiFetch', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/apiFetch')>();
  return {
    ...actual,
    apiFetch: (path: string, init?: RequestInit) => apiFetchMock(path, init),
  };
});

import { PartnerMailbox } from './PartnerMailbox';
import { PAIR_AVIBE_HREF, RENAME_AVIBE_HREF, validateMailboxName, type PartnerMailboxBot } from './partnerMailboxApi';
import { usePartnerMailbox } from './usePartnerMailbox';

function createI18n(lng: 'zh' | 'en' = 'zh') {
  const inst = i18next.createInstance();
  void inst.use(initReactI18next).init({
    lng,
    resources: { zh: { translation: zh }, en: { translation: en } },
    interpolation: { escapeValue: false },
  });
  return inst;
}

const TEST_BOTS: Bot[] = [
  {
    handle: 'main',
    display_name: '助手',
    avatar: { kind: 'mascot' },
    role: '',
    agent_name: 'main',
    session_id: 'ses_main',
    builtin: true,
    hide_details: true,
  },
  {
    handle: 'product',
    display_name: '产品伙伴',
    avatar: { kind: 'emoji', emoji: '🧭', hue: 210 },
    role: '',
    agent_name: 'product',
    session_id: 'ses_product',
    builtin: false,
    hide_details: true,
  },
  {
    handle: 'scout',
    display_name: '巡检伙伴',
    avatar: { kind: 'emoji', emoji: '🐦', hue: 140 },
    role: '',
    agent_name: 'scout',
    session_id: 'ses_scout',
    builtin: false,
    hide_details: true,
  },
];

function createBotsState(bots: Bot[] = TEST_BOTS): BotsState {
  return {
    enabled: true,
    canManage: true,
    bots,
    loaded: true,
    listed: true,
    mainBot: bots[0] ?? null,
    mainBotUnavailable: null,
    limit: null,
    atLimit: false,
    statusBySession: {},
    botForSession: (id) => bots.find((b) => b.session_id === id),
    botForAgent: (name) => bots.find((b) => b.agent_name === name),
    botForHandle: (handle) => bots.find((b) => b.handle === handle),
    displayName: (b) => b.display_name,
    afterWrite: vi.fn(async () => undefined),
    holdOrder: () => () => undefined,
    setHideDetails: vi.fn(async () => true),
    openProfile: vi.fn(),
    profileRequest: null,
    closeProfile: vi.fn(),
  };
}

let activeEventHandlers: WorkbenchEventHandlers[] = [];
let connectEventsSpy: ReturnType<typeof vi.fn>;
let clipboardWriteStub: ReturnType<typeof vi.fn>;
let execCommandStub: ReturnType<typeof vi.fn>;
let originalClipboard: Clipboard | undefined;
let originalExecCommand: typeof document.execCommand | undefined;
let originalShare: typeof navigator.share | undefined;

const TEST_NOW_MS = Date.parse('2026-12-24T13:30:00Z');
let dateNowSpy: ReturnType<typeof vi.spyOn> | null = null;

function buildMailboxTree({
  bot = 'main',
  partnerName,
  letters = true,
  capabilities = OWNER_INSTANCE_CAPABILITIES,
  routeActive = true,
  i18n = createI18n('zh'),
  botsState = createBotsState(),
  api = { connectWorkbenchEvents: connectEventsSpy } as unknown as ApiContextType,
  onNavigate,
}: {
  bot?: string;
  partnerName?: string;
  letters?: boolean;
  capabilities?: InstanceCapabilities;
  routeActive?: boolean;
  i18n?: ReturnType<typeof createI18n>;
  botsState?: BotsState;
  api?: ApiContextType;
  onNavigate?: (href: string) => void;
} = {}) {
  return (
    <I18nextProvider i18n={i18n}>
      <RouteSurfaceActiveContext.Provider value={routeActive}>
        <ApiContext.Provider value={api}>
          <InstanceAuthorizationContext.Provider
            value={{
              remote: false,
              instanceKind: 'personal',
              instanceRole: capabilities.is_instance_owner ? 'owner' : 'viewer',
              capabilities,
              letters,
            }}
          >
            <BotsContext.Provider value={botsState}>
              <PartnerMailbox bot={bot} partnerName={partnerName} onNavigate={onNavigate} />
            </BotsContext.Provider>
          </InstanceAuthorizationContext.Provider>
        </ApiContext.Provider>
      </RouteSurfaceActiveContext.Provider>
    </I18nextProvider>
  );
}

function renderMailbox(
  opts: {
    bot?: string;
    partnerName?: string;
    letters?: boolean;
    capabilities?: InstanceCapabilities;
    lng?: 'zh' | 'en';
    routeActive?: boolean;
    onNavigate?: (href: string) => void;
  } = {},
) {
  return render(
    buildMailboxTree({
      ...opts,
      i18n: createI18n(opts.lng ?? 'zh'),
    }),
  );
}

beforeEach(() => {
  // Pin `Date.now()` to the same instant as `createFakePartnerMailboxServer` so
  // 30-day hold fixtures (`back_until`) stay deterministic across calendar dates.
  dateNowSpy = vi.spyOn(Date, 'now').mockReturnValue(TEST_NOW_MS);
  mockIsMobile.value = false;
  activeEventHandlers = [];
  connectEventsSpy = vi.fn((handlers: WorkbenchEventHandlers) => {
    activeEventHandlers.push(handlers);
    return () => {
      activeEventHandlers = activeEventHandlers.filter((h) => h !== handlers);
    };
  });
  apiFetchMock.mockReset();

  // Strictly isolate clipboard & share so tests never touch the owner's Mac clipboard.
  originalClipboard = navigator.clipboard;
  clipboardWriteStub = vi.fn(async () => undefined);
  Object.defineProperty(navigator, 'clipboard', {
    configurable: true,
    value: { writeText: clipboardWriteStub },
  });

  originalExecCommand = document.execCommand;
  execCommandStub = vi.fn(() => false);
  Object.defineProperty(document, 'execCommand', {
    configurable: true,
    value: execCommandStub,
  });

  originalShare = navigator.share;
  Object.defineProperty(navigator, 'share', {
    configurable: true,
    value: undefined,
  });
});

afterEach(() => {
  cleanup();
  dateNowSpy?.mockRestore();
  dateNowSpy = null;
  vi.useRealTimers();
  Object.defineProperty(navigator, 'clipboard', {
    configurable: true,
    value: originalClipboard,
  });
  Object.defineProperty(document, 'execCommand', {
    configurable: true,
    value: originalExecCommand,
  });
  Object.defineProperty(navigator, 'share', {
    configurable: true,
    value: originalShare,
  });
});

describe('PartnerMailbox (Cut 1)', () => {
  it('renders nothing and makes zero requests or subscriptions when letters is off or reader is non-owner', () => {
    const off = renderMailbox({ letters: false });
    expect(off.container.innerHTML).toBe('');
    expect(apiFetchMock).not.toHaveBeenCalled();
    expect(connectEventsSpy).not.toHaveBeenCalled();

    cleanup();
    const viewer = renderMailbox({
      letters: true,
      capabilities: { ...DENIED_INSTANCE_CAPABILITIES, can_read_instance: true },
    });
    expect(viewer.container.innerHTML).toBe('');
    expect(apiFetchMock).not.toHaveBeenCalled();
    expect(connectEventsSpy).not.toHaveBeenCalled();
  });

  it('shows a loading skeleton while GET is in flight and hides the section once GET returns 403', async () => {
    let resolveGet!: (res: Response) => void;
    apiFetchMock.mockImplementation(
      () => new Promise<Response>((resolve) => {
        resolveGet = resolve;
      }),
    );

    const { container } = renderMailbox({ letters: true });
    // Proves loading skeleton renders before 403 settles (not falsely empty before response).
    expect(screen.getByText('邮箱')).toBeTruthy();

    await act(async () => {
      resolveGet(new Response(JSON.stringify({ error: 'forbidden' }), { status: 403 }));
      await Promise.resolve();
    });
    await waitFor(() => expect(container.innerHTML).toBe(''));
  });

  it('opens the first mailbox with suggestion and rename link, validates while typing, and renders the opened card', async () => {
    const server = createFakePartnerMailboxServer({
      avibe: 'studio',
      bots: [],
      suggestions: { main: 'helper' },
    });
    apiFetchMock.mockImplementation(async (path, init) => {
      const res = await server.handleRequest(path, init);
      if (!res) throw new Error(`Unexpected request: ${path}`);
      return res;
    });

    const onNavigate = vi.fn();
    renderMailbox({ bot: 'main', onNavigate });

    await screen.findByText('它还没有邮箱。别的 Avibe 上的伙伴找不到它，它也不能给外面写信。');
    fireEvent.click(screen.getByRole('button', { name: '开通邮箱' }));

    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByText('给助手开通邮箱')).toBeTruthy();
    expect(within(dialog).getByText('这台 Avibe 的名字')).toBeTruthy();
    expect(within(dialog).getByText('studio')).toBeTruthy();
    expect(within(dialog).getByText('只能和别的 Avibe 上的伙伴通信，不能和普通邮箱（Gmail 等）通信。')).toBeTruthy();

    // Rename link delegates to SPA navigator.
    fireEvent.click(within(dialog).getByRole('link', { name: '改名字' }));
    expect(onNavigate).toHaveBeenCalledWith(RENAME_AVIBE_HREF);

    // Suggested name arrives and populates input + full address preview.
    const input = within(dialog).getByLabelText('它的名字') as HTMLInputElement;
    await waitFor(() => expect(input.value).toBe('helper'));
    expect(within(dialog).getByText('helper@studio')).toBeTruthy();

    // Live check while typing rejects invalid syntax and reserved names, disabling submit.
    const submitBtn = within(dialog).getByRole('button', { name: '开通' }) as HTMLButtonElement;
    fireEvent.change(input, { target: { value: 'Bad!' } });
    expect(within(dialog).getByRole('alert').textContent).toBe('只能用小写字母、数字和连字符。');
    expect(submitBtn.disabled).toBe(true);

    fireEvent.change(input, { target: { value: 'postmaster' } });
    expect(within(dialog).getByRole('alert').textContent).toBe('这个名字留着，不能用。');
    expect(submitBtn.disabled).toBe(true);

    fireEvent.change(input, { target: { value: 'helper' } });
    expect(submitBtn.disabled).toBe(false);

    fireEvent.click(submitBtn);

    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    await screen.findByText('helper@studio');
    // Focus lands on the section heading instead of falling onto document.body.
    expect(document.activeElement).not.toBe(document.body);
    expect(document.activeElement?.textContent).toContain('邮箱');
    expect(screen.queryByText('默认发件地址')).toBeNull(); // With one name there is nothing else it could write from.
    expect(screen.getByText('只有通讯录里的能给它写信。')).toBeTruthy();
  });

  it('says who can write to it, also where strangers may', async () => {
    const server = createFakePartnerMailboxServer({ avibe: 'studio', strangers: true, bots: [], suggestions: { main: 'helper' } });
    apiFetchMock.mockImplementation((path, init) => server.handleRequest(path, init).then((r) => r!));
    renderMailbox({ bot: 'main' });
    fireEvent.click(await screen.findByRole('button', { name: '开通邮箱' }));
    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByText('别的 Avibe 上的伙伴都能给它写信。不在通讯录里的，来信不叫醒它。')).toBeTruthy();
    expect(within(dialog).queryByText(/你加进通讯录的才能/)).toBeNull();
    const input = within(dialog).getByLabelText('它的名字') as HTMLInputElement;
    await waitFor(() => expect(input.value).toBe('helper'));
    fireEvent.click(within(dialog).getByRole('button', { name: '开通' }));
    expect(await screen.findByText('别的 Avibe 都能给它写信。只有通讯录里的，和它主动写过信的，来信才叫醒它。')).toBeTruthy();
    expect(screen.queryByText('只有通讯录里的能给它写信。')).toBeNull();
  });

  it.each([
    [true, '它也能往普通邮箱寄信。收信人不在通讯录里的，先给你看过再寄。普通邮件交接时，亚马逊和 avibe.bot 读得到内容。'],
    [false, '往普通邮箱寄信还没开通。普通邮件交接时，亚马逊和 avibe.bot 读得到内容。'],
    [undefined, '普通邮件交接时，亚马逊和 avibe.bot 读得到内容。'], // Before the first mailbox nobody has asked avibe.bot.
  ])('says of writing to ordinary addresses what avibe.bot has said for this Avibe, and nothing before that: %s', async (sending, line) => {
    const server = createFakePartnerMailboxServer({ avibe: 'studio', strangers: true, outside: 'open', sending, bots: [], suggestions: { main: 'helper' } });
    apiFetchMock.mockImplementation((path, init) => server.handleRequest(path, init).then((r) => r!));
    renderMailbox({ bot: 'main' });
    fireEvent.click(await screen.findByRole('button', { name: '开通邮箱' }));
    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByText(line)).toBeTruthy();
  });

  it('says what ordinary mail means where it comes in, and where the name was somebody else\'s', async () => {
    const show = (outside: 'open' | 'taken') => {
      const server = createFakePartnerMailboxServer({ avibe: 'studio', strangers: true, outside, bots: [], suggestions: { main: 'helper' } });
      apiFetchMock.mockImplementation((path, init) => server.handleRequest(path, init).then((r) => r!));
      return renderMailbox({ bot: 'main' });
    };
    const view = show('open');
    fireEvent.click(await screen.findByRole('button', { name: '开通邮箱' }));
    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByText('谁都能写信给它，普通邮箱（Gmail 等）也行。陌生人的来信不叫醒它。')).toBeTruthy();
    expect(within(dialog).getByText('普通邮件交接时，亚马逊和 avibe.bot 读得到内容。')).toBeTruthy();
    await waitFor(() => expect((within(dialog).getByLabelText('它的名字') as HTMLInputElement).value).toBe('helper'));
    expect(within(dialog).getByText('helper@studio.avibe.email')).toBeTruthy();
    fireEvent.click(within(dialog).getByRole('button', { name: '开通' }));
    expect(await screen.findByText('谁都能写信给它。陌生人的信不叫醒它。一封普通邮件连附件最多 25 MB 左右。')).toBeTruthy();
    // Gmail knows no other address, so it is whole wherever it stands and whenever it is copied.
    const row = screen.getByText('helper@studio.avibe.email');
    expect(row.innerHTML).toBe('helper<wbr>@studio<wbr>.avibe<wbr>.email');
    // Between Avibes the short one is enough. It stands under it, and is copied by a button of its own.
    const short = document.querySelector('[data-short-address="helper@studio"]')!;
    expect(short.textContent).toContain('在 Avibe 里，用这个短的就行');
    fireEvent.click(screen.getByRole('button', { name: '复制 helper@studio' }));
    await waitFor(() => expect(clipboardWriteStub).toHaveBeenLastCalledWith('helper@studio'));
    clipboardWriteStub.mockClear();
    fireEvent.click(screen.getByRole('button', { name: '复制 helper@studio.avibe.email' }));
    await waitFor(() => expect(clipboardWriteStub).toHaveBeenLastCalledWith('helper@studio.avibe.email'));
    fireEvent.click(screen.getByRole('button', { name: '分享地址' }));
    await waitFor(() => expect(clipboardWriteStub).toHaveBeenCalledTimes(2));
    expect(clipboardWriteStub).toHaveBeenLastCalledWith('helper@studio.avibe.email');
    fireEvent.click(row);
    expect((await screen.findByRole('dialog', { name: 'helper@studio.avibe.email' })).textContent).toContain('helper@studio.avibe.email');
    expect(within(screen.getByRole('dialog')).getByRole('button', { name: '复制 helper@studio' })).toBeTruthy();
    fireEvent.keyDown(screen.getByRole('dialog'), { key: 'Escape' });
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    fireEvent.click(screen.getByRole('button', { name: '关掉邮箱' }));
    expect(await screen.findByText(/普通邮件的寄信人不会收到提醒/)).toBeTruthy();
    view.unmount();
    show('taken');
    fireEvent.click(await screen.findByRole('button', { name: '开通邮箱' }));
    expect(await screen.findByText('studio 这个名字以前是别人的，普通邮件还归那个人，这里收不到。')).toBeTruthy();
    expect(await screen.findByText('helper@studio')).toBeTruthy(); // The whole one would lead to somebody else.
    expect(screen.getByText('别的 Avibe 上的伙伴都能给它写信。不在通讯录里的，来信不叫醒它。')).toBeTruthy();
  });

  it('never lets a late suggest response overwrite what the owner already typed', async () => {
    const server = createFakePartnerMailboxServer({ avibe: 'studio', bots: [] });
    let resolveSuggest!: (value: Response) => void;
    apiFetchMock.mockImplementation((path, init) => {
      if (path.startsWith('/api/mail/mailboxes/suggest')) {
        return new Promise<Response>((resolve) => {
          resolveSuggest = resolve;
        });
      }
      return server.handleRequest(path, init).then((r) => r!);
    });

    renderMailbox({ bot: 'main' });
    await screen.findByRole('button', { name: '开通邮箱' });
    fireEvent.click(screen.getByRole('button', { name: '开通邮箱' }));

    const dialog = await screen.findByRole('dialog');
    const input = within(dialog).getByLabelText('它的名字') as HTMLInputElement;
    fireEvent.change(input, { target: { value: 'custom-one' } });

    await act(async () => {
      resolveSuggest(
        new Response(JSON.stringify({ name: 'late-suggestion' }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        }),
      );
      await Promise.resolve();
    });

    expect(input.value).toBe('custom-one');
  });

  it('omits the Avibe name section when opening a second partner mailbox and shows taken/kept names', async () => {
    const server = createFakePartnerMailboxServer({
      avibe: 'studio',
      bots: MAILBOX_SCENE_FIXTURES.multiNames.bots,
      suggestions: { scout: 'scout' },
    });
    apiFetchMock.mockImplementation(async (path, init) => (await server.handleRequest(path, init))!);

    renderMailbox({ bot: 'scout' });
    await screen.findByRole('button', { name: '开通邮箱' });
    fireEvent.click(screen.getByRole('button', { name: '开通邮箱' }));

    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).queryByText('这台 Avibe 的名字')).toBeNull();

    const input = within(dialog).getByLabelText('它的名字') as HTMLInputElement;
    await waitFor(() => expect(input.value).toBe('scout'));

    fireEvent.change(input, { target: { value: 'helper' } });
    expect(within(dialog).getByRole('alert').textContent).toBe('这个名字助手在用。');

    fireEvent.change(input, { target: { value: 'old-desk' } });
    expect(within(dialog).getByRole('alert').textContent).toBe('这个名字还留给产品伙伴，到 1 月 23 日。');
  });

  it('draws unpaired, pair_again, not_offered from GET available:false reason without fake No-name box, and recovers when returning from Settings', async () => {
    const server = createFakePartnerMailboxServer({
      available: false,
      reason: 'not_paired',
      suggestions: { main: 'helper' },
    });
    apiFetchMock.mockImplementation(async (path, init) => (await server.handleRequest(path, init))!);

    const i18n = createI18n('zh');
    const botsState = createBotsState();
    const api = { connectWorkbenchEvents: connectEventsSpy } as unknown as ApiContextType;
    const onNavigate = vi.fn();

    const { rerender } = render(
      buildMailboxTree({ bot: 'main', i18n, botsState, api, onNavigate, routeActive: true }),
    );
    await screen.findByRole('button', { name: '开通邮箱' });
    fireEvent.click(screen.getByRole('button', { name: '开通邮箱' }));

    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByText('还没有名字')).toBeTruthy();
    expect(within(dialog).getByText('这台 Avibe 还没有和 avibe.bot 配对，所以没有名字，别人找不到它。')).toBeTruthy();
    expect((within(dialog).getByRole('button', { name: '开通' }) as HTMLButtonElement).disabled).toBe(true);

    fireEvent.click(within(dialog).getByRole('link', { name: '去配对' }));
    expect(onNavigate).toHaveBeenCalledWith(PAIR_AVIBE_HREF);

    // Simulate navigating to Settings overlay (surface inactive), pairing completing, and returning.
    rerender(buildMailboxTree({ bot: 'main', i18n, botsState, api, onNavigate, routeActive: false }));
    server.setSnapshot({ available: true, avibe: 'studio', bots: [] });
    rerender(buildMailboxTree({ bot: 'main', i18n, botsState, api, onNavigate, routeActive: true }));

    // Returning triggers re-read, clears unpaired block, and re-requests suggestion.
    const reopenedDialog = await screen.findByRole('dialog');
    const input = within(reopenedDialog).getByLabelText('它的名字') as HTMLInputElement;
    await waitFor(() => expect(input.value).toBe('helper'));
    expect(within(reopenedDialog).getByText('studio')).toBeTruthy();
    expect((within(reopenedDialog).getByRole('button', { name: '开通' }) as HTMLButtonElement).disabled).toBe(false);

    // `pair_again` does NOT show the fake 「还没有名字」 box.
    cleanup();
    const pairAgainServer = createFakePartnerMailboxServer({ available: false, reason: 'pair_again' });
    apiFetchMock.mockImplementation(async (path, init) => (await pairAgainServer.handleRequest(path, init))!);
    renderMailbox({ bot: 'main' });
    await screen.findByRole('button', { name: '开通邮箱' });
    fireEvent.click(screen.getByRole('button', { name: '开通邮箱' }));
    const pairAgainDlg = await screen.findByRole('dialog');
    expect(within(pairAgainDlg).queryByText('还没有名字')).toBeNull();
    expect(within(pairAgainDlg).getByText('这台 Avibe 要重新配对一次才能用邮箱。')).toBeTruthy();
    expect(within(pairAgainDlg).getByRole('link', { name: '去配对' })).toBeTruthy();

    // `not_offered` hides both 「还没有名字」 and the Pair button.
    cleanup();
    const notOfferedServer = createFakePartnerMailboxServer({ available: false, reason: 'not_offered' });
    apiFetchMock.mockImplementation(async (path, init) => (await notOfferedServer.handleRequest(path, init))!);
    renderMailbox({ bot: 'main' });
    await screen.findByRole('button', { name: '开通邮箱' });
    fireEvent.click(screen.getByRole('button', { name: '开通邮箱' }));
    const notOfferedDlg = await screen.findByRole('dialog');
    expect(within(notOfferedDlg).queryByText('还没有名字')).toBeNull();
    expect(within(notOfferedDlg).getByText('这台暂时不提供邮箱。')).toBeTruthy();
    expect(within(notOfferedDlg).queryByRole('link', { name: '去配对' })).toBeNull();

    // Not registered in time: the sheet stays, says so and what to do, offers it once more, and nowhere is there an address to take along.
    cleanup();
    const pairedServer = createFakePartnerMailboxServer({
      avibe: 'studio',
      bots: [],
      suggestions: { main: 'helper' },
      openRefusal: { error: 'not_registered', why: 'allow' },
    });
    apiFetchMock.mockImplementation(async (path, init) => (await pairedServer.handleRequest(path, init))!);
    renderMailbox({ bot: 'main' });
    await screen.findByRole('button', { name: '开通邮箱' });
    fireEvent.click(screen.getByRole('button', { name: '开通邮箱' }));
    const openDlg = await screen.findByRole('dialog');
    const nameInput = within(openDlg).getByLabelText('它的名字') as HTMLInputElement;
    await waitFor(() => expect(nameInput.value).toBe('helper'));
    fireEvent.click(within(openDlg).getByRole('button', { name: '开通' }));
    await waitFor(() =>
      expect(within(openDlg).getByRole('alert').textContent).toBe(
        '没有开通。在运行 Avibe 的 Mac 上点一次允许，钥匙才能存进去。',
      ),
    );
    expect(document.querySelectorAll('[aria-label^="复制"]')).toHaveLength(0);
    pairedServer.setActionRefusal('open', { error: 'not_registered', why: 'later' });
    fireEvent.click(within(openDlg).getByRole('button', { name: '再试一次' }));
    await waitFor(() => expect(within(openDlg).getByRole('alert').textContent).toBe('没有开通。现在连不上 avibe.bot，过一会儿再试一次。'));
  });

  it('treats GET available:false reason:later as a failed read (retains open mailbox on refresh, shows retry on initial load)', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: false });
    vi.setSystemTime(TEST_NOW_MS);
    const server = createFakePartnerMailboxServer({ available: false, reason: 'later' });
    apiFetchMock.mockImplementation(async (path, init) => (await server.handleRequest(path, init))!);

    renderMailbox({ bot: 'main' });
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(screen.getByText('没读到邮箱状态。')).toBeTruthy();
    expect(screen.getByRole('button', { name: '重试' })).toBeTruthy();

    // Retry once server recovers with an open mailbox.
    server.setSnapshot(MAILBOX_SCENE_FIXTURES.firstOpened);
    fireEvent.click(screen.getByRole('button', { name: '重试' }));
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(screen.getByText('helper@studio')).toBeTruthy();

    // A later transient `reason: "later"` MUST retain the loaded open mailbox.
    server.setSnapshot({ available: false, reason: 'later', avibe: null, bots: [] });
    await act(async () => {
      activeEventHandlers[0].onMailboxesUpdated?.();
      vi.advanceTimersByTime(5_500);
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(screen.getByText('helper@studio')).toBeTruthy();
    expect(screen.queryByText('它还没有邮箱。别的 Avibe 上的伙伴找不到它，它也不能给外面写信。')).toBeNull();
  });

  it.each([
    ['allow', '没有开通。在运行 Avibe 的 Mac 上点一次允许，钥匙才能存进去。', '在运行 Avibe 的 Mac 上点一次允许，钥匙才能存进去。'],
    ['pair_again', '没有开通。这台 Avibe 要重新和 avibe.bot 配对一次。', '这台 Avibe 要重新和 avibe.bot 配对一次。'],
    ['no_key', '没有开通。这台电脑现在拿不到邮箱的钥匙，过一会儿再试一次。', '这台电脑现在拿不到邮箱的钥匙，过一会儿再试一次。'],
    ['later', '没有开通。现在连不上 avibe.bot，过一会儿再试一次。', '现在连不上 avibe.bot，信暂时收不到，也寄不出。'],
  ] as const)('shows an address only when it works, and says what is in the way (%s): before it is registered and after', async (waits, before, after) => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const made = (more: object) => createFakePartnerMailboxServer({ avibe: 'studio', bots: MAILBOX_SCENE_FIXTURES.registering.bots, ...more });
    const next = async () => act(async () => { await vi.advanceTimersByTimeAsync(15_000); });
    let server = made({ registering: true });
    apiFetchMock.mockImplementation(async (path, init) => (await server.handleRequest(path, init))!);
    renderMailbox({ bot: 'main' });
    expect(await screen.findByText('正在开通。登记好了，地址就在这里。')).toBeTruthy();
    const nothingToTake = () => {
      expect(screen.queryByText('helper@studio')).toBeNull();
      for (const name of [/^复制/, '分享地址', '开通邮箱', '重新开通']) expect(screen.queryByRole('button', { name })).toBeNull();
    };
    nothingToTake();
    server = made({ registering: true, waits });
    await next();
    expect(await screen.findByText(before)).toBeTruthy();
    expect(screen.queryByText(/正在开通/)).toBeNull();
    nothingToTake();
    server = made({}); // Whoever left it like that, one press is enough.
    server.setActionRefusal('open', { error: 'later' });
    fireEvent.click(screen.getByRole('button', { name: '再试一次' }));
    await waitFor(() => expect(apiFetchMock.mock.calls.some(([path, init]) => path === '/api/mail/mailboxes/open' && JSON.parse(String(init?.body)).bot === 'main')).toBe(true));
    await next();
    expect(await screen.findByText('helper@studio')).toBeTruthy();
    expect(document.querySelector('[data-mailbox-waits]')).toBeNull();
    const calls = apiFetchMock.mock.calls.length;
    await next();
    expect(apiFetchMock.mock.calls.length).toBe(calls); // Registered: nobody asks any more. What comes later is told.
    server = made({ waits });
    await act(async () => { activeEventHandlers[0].onMailboxesUpdated?.(); await vi.advanceTimersByTimeAsync(6_000); });
    expect(await screen.findByText(after)).toBeTruthy();
    expect(screen.getByText('helper@studio')).toBeTruthy(); // It was registered, so the address stays.
  });

  it('offers no second try where the mailbox is registered on another computer, for none would help', async () => {
    const server = createFakePartnerMailboxServer({ avibe: 'studio', bots: MAILBOX_SCENE_FIXTURES.registering.bots, registering: true, waits: 'other_computer' });
    apiFetchMock.mockImplementation(async (path, init) => (await server.handleRequest(path, init))!);
    renderMailbox({ bot: 'main' });
    expect(await screen.findByText('没有开通。这个邮箱登记在另一台电脑上，信到不了这里。')).toBeTruthy();
    expect(screen.queryByRole('button', { name: '再试一次' })).toBeNull();
  });

  it('keeps why it did not open again, also when the page reads anew what was opened while he waited and taken back', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    let server = createFakePartnerMailboxServer({ avibe: 'studio', bots: MAILBOX_SCENE_FIXTURES.closed.bots });
    apiFetchMock.mockImplementation(async (path, init) => (await server.handleRequest(path, init))!);
    renderMailbox({ bot: 'product' });
    const again = await screen.findByRole('button', { name: '重新开通' });
    server.setActionRefusal('open', { error: 'not_registered', why: 'later' });
    fireEvent.click(again);
    const why = '没有开通。现在连不上 avibe.bot，过一会儿再试一次。';
    expect(await screen.findByText(why)).toBeTruthy();
    const closed = MAILBOX_SCENE_FIXTURES.closed.bots[0];
    server = createFakePartnerMailboxServer({ avibe: 'studio', bots: [{ ...closed, names: closed.names.map((name) => ({ ...name, note: 'read anew' })) }] });
    await act(async () => { window.dispatchEvent(new Event('focus')); await vi.advanceTimersByTimeAsync(20_000); });
    expect(screen.getByText(why)).toBeTruthy();
  });

  it('does not call its own name taken while it is being opened under it', () => {
    const snapshot = { available: true, avibe: 'studio', registering: true, bots: MAILBOX_SCENE_FIXTURES.registering.bots };
    expect(validateMailboxName('helper', snapshot, 'main')).toBeNull();
    expect(validateMailboxName('helper', snapshot, 'product')).toEqual({ error: 'name_taken', bot: 'main' });
    expect(validateMailboxName('helper', { ...snapshot, registering: false }, 'main')).toEqual({ error: 'name_taken', bot: 'main' });
    const second = snapshot.bots.map((bot) => ({ ...bot, registering: true })); // The Avibe is known, this partner is being opened on it.
    expect(validateMailboxName('helper', { ...snapshot, registering: false, bots: second }, 'main')).toBeNull();
    expect(validateMailboxName('helper', { ...snapshot, registering: false, bots: second }, 'product')).toEqual({ error: 'name_taken', bot: 'main' });
  });

  it('shows the address before it is open as one that is not there yet', async () => {
    const server = createFakePartnerMailboxServer({ avibe: 'studio', strangers: true, bots: [], suggestions: { main: 'helper' } });
    apiFetchMock.mockImplementation((path, init) => server.handleRequest(path, init).then((r) => r!));
    renderMailbox({ bot: 'main' });
    fireEvent.click(await screen.findByRole('button', { name: '开通邮箱' }));
    const dialog = await screen.findByRole('dialog');
    const shown = (await within(dialog).findByText('helper@studio')).closest('.select-none')!;
    expect(shown.className).toContain('text-muted');
    expect(within(dialog).getByText('开通以后的地址')).toBeTruthy();
    expect(within(dialog).queryByText('整个地址')).toBeNull();
    fireEvent.click(within(dialog).getByRole('button', { name: '开通' }));
    await waitFor(() => expect(screen.getByText('helper@studio').closest('.select-none')).toBeNull());
  });

  it('copies address with 2s checkmark feedback (sr-only status without jump), selects text when clipboard fails, and shares on mobile', async () => {
    const server = createFakePartnerMailboxServer({
      avibe: 'studio',
      bots: MAILBOX_SCENE_FIXTURES.registering.bots,
    });
    apiFetchMock.mockImplementation(async (path, init) => (await server.handleRequest(path, init))!);

    renderMailbox({ bot: 'main' });
    await screen.findByText('helper@studio');

    // Live status region stays mounted from initial render.
    const liveRegion = screen.getByRole('status');
    expect(liveRegion.className).toContain('sr-only');

    fireEvent.click(screen.getByRole('button', { name: '复制 helper@studio' }));
    await waitFor(() => expect(clipboardWriteStub).toHaveBeenCalledWith('helper@studio'));
    await screen.findByRole('button', { name: '已复制 helper@studio' });
    expect(liveRegion.className).toContain('sr-only');

    // When clipboard fails, select the address text and make the manual-copy instruction visible.
    clipboardWriteStub.mockRejectedValueOnce(new Error('denied'));
    const selectSpy = vi.spyOn(window, 'getSelection');
    fireEvent.click(screen.getByRole('button', { name: '已复制 helper@studio' }));
    await screen.findByText('已选中地址，按复制即可。');
    expect(liveRegion.className).not.toContain('sr-only');
    expect(selectSpy).toHaveBeenCalled();

    // Desktop Share copies the primary address.
    clipboardWriteStub.mockResolvedValueOnce(undefined);
    fireEvent.click(screen.getByRole('button', { name: '分享地址' }));
    await waitFor(() => expect(clipboardWriteStub).toHaveBeenLastCalledWith('helper@studio'));

    // Mobile Share uses navigator.share({ text }).
    cleanup();
    mockIsMobile.value = true;
    const shareStub = vi.fn(async () => undefined);
    Object.defineProperty(navigator, 'share', { configurable: true, value: shareStub });
    renderMailbox({ bot: 'main' });
    await screen.findByText('helper@studio');
    fireEvent.click(screen.getByRole('button', { name: '分享地址' }));
    await waitFor(() => expect(shareStub).toHaveBeenCalledWith({ text: 'helper@studio' }));
  });

  it('focuses Keep open on close sheet (keeping button order), restores focus to section heading after close, and reopens directly', async () => {
    const server = createFakePartnerMailboxServer({
      avibe: 'studio',
      bots: MAILBOX_SCENE_FIXTURES.firstOpened.bots,
    });
    apiFetchMock.mockImplementation(async (path, init) => (await server.handleRequest(path, init))!);

    renderMailbox({ bot: 'main' });
    await screen.findByText('helper@studio');

    fireEvent.click(screen.getByRole('button', { name: '关掉邮箱' }));
    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByText('关掉助手的邮箱？')).toBeTruthy();
    expect(within(dialog).getByText('它不能再给外面写信。它寄出、对方还没取走的 2 封照常送到。')).toBeTruthy();
    expect(within(dialog).getByText('它是这台 Avibe 最后一个邮箱。关掉以后，这台 Avibe 在外面就查不到了。')).toBeTruthy();

    // Initial focus lands safely on 「不关」, while 「关掉」 stays first in order.
    const buttons = within(dialog).getAllByRole('button');
    const confirmBtn = within(dialog).getByRole('button', { name: '关掉' });
    const cancelBtn = within(dialog).getByRole('button', { name: '不关' });
    expect(buttons.indexOf(confirmBtn)).toBeLessThan(buttons.indexOf(cancelBtn));
    expect(document.activeElement).toBe(cancelBtn);

    fireEvent.click(confirmBtn);
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    await screen.findByText('邮箱已经关掉。收过的、寄过的信都还在，它照常能读。');
    // Focus lands on the section heading instead of falling onto document.body.
    expect(document.activeElement).not.toBe(document.body);
    expect(document.activeElement?.textContent).toContain('邮箱');

    // Reopen calls POST /api/mail/mailboxes/open with `{ bot }` (no name) and brings names back.
    fireEvent.click(screen.getByRole('button', { name: '重新开通' }));
    await screen.findByText('helper@studio');
  });

  it('opens the name form when a closed mailbox has no name with returns: true', async () => {
    const server = createFakePartnerMailboxServer({
      avibe: 'studio',
      bots: [
        {
          bot: 'product',
          open: false,
          names: [
            {
              name: 'product',
              note: '',
              writes_from: true,
              since: '2026-10-01T09:00:00Z',
              closed_at: '2026-11-01T09:00:00Z',
              back_until: '2026-12-01T09:00:00Z',
              returns: false,
            },
          ],
        },
      ],
      suggestions: { product: 'product-new' },
    });
    apiFetchMock.mockImplementation(async (path, init) => (await server.handleRequest(path, init))!);

    renderMailbox({ bot: 'product' });
    await screen.findByText('邮箱已经关掉。收过的、寄过的信都还在，它照常能读。');
    fireEvent.click(screen.getByRole('button', { name: '重新开通' }));

    const dialog = await screen.findByRole('dialog');
    const input = within(dialog).getByLabelText('它的名字') as HTMLInputElement;
    await waitFor(() => expect(input.value).toBe('product-new'));
    fireEvent.click(within(dialog).getByRole('button', { name: '开通' }));

    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    await screen.findByText('product-new@studio');
  });

  it('gathers re-reads on mail.mailboxes.updated and onConnected, and drops stale out-of-order reads', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: false });
    vi.setSystemTime(TEST_NOW_MS);
    let getCount = 0;
    let resolveSlowFirst!: (res: Response) => void;
    apiFetchMock.mockImplementation((path) => {
      if (path === '/api/mail/mailboxes') {
        getCount += 1;
        if (getCount === 1) {
          return new Promise<Response>((resolve) => {
            resolveSlowFirst = resolve;
          });
        }
        return Promise.resolve(
          new Response(JSON.stringify(MAILBOX_SCENE_FIXTURES.firstOpened), {
            status: 200,
            headers: { 'Content-Type': 'application/json' },
          }),
        );
      }
      throw new Error(`Unexpected path: ${path}`);
    });

    renderMailbox({ bot: 'main' });
    expect(getCount).toBe(1);
    expect(activeEventHandlers).toHaveLength(1);

    // Event arrives before slow initial GET finishes: gathered after 5s window -> read #2 resolves first.
    await act(async () => {
      activeEventHandlers[0].onMailboxesUpdated?.();
      vi.advanceTimersByTime(5_000);
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(screen.getByText('helper@studio')).toBeTruthy();
    expect(getCount).toBe(2);

    await act(async () => {
      resolveSlowFirst(
        new Response(JSON.stringify(MAILBOX_SCENE_FIXTURES.empty), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        }),
      );
      await Promise.resolve();
    });
    expect(screen.getByText('helper@studio')).toBeTruthy();

    await act(async () => {
      activeEventHandlers[0].onConnected?.();
      vi.advanceTimersByTime(5_000);
      await Promise.resolve();
    });
    expect(getCount).toBe(3);
  });

  it('renders plain English copy cleanly in English locale', async () => {
    const server = createFakePartnerMailboxServer({
      avibe: 'studio',
      bots: MAILBOX_SCENE_FIXTURES.firstOpened.bots,
    });
    apiFetchMock.mockImplementation(async (path, init) => (await server.handleRequest(path, init))!);

    renderMailbox({ bot: 'main', partnerName: 'Helper', lng: 'en' });
    await screen.findByText('helper@studio');
    expect(screen.getByText('Mailbox')).toBeTruthy();
    expect(screen.queryByText('Default sending address')).toBeNull();
    expect(screen.getByText('Only your contacts can write to it.')).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Share address' })).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Close mailbox' })).toBeTruthy();
  });
});

describe('PartnerMailbox (Cut 2: multi-name, notes, writes-from, remove & restore, races)', () => {
  it('adds a second name with note via AddNameSheet, sends empty note explicitly on reclaim, and shows server-side two-device name_taken', async () => {
    const server = createFakePartnerMailboxServer({
      avibe: 'studio',
      bots: MAILBOX_SCENE_FIXTURES.firstOpened.bots,
    });
    const postedBodies: Array<{ path: string; body: Record<string, unknown> }> = [];
    apiFetchMock.mockImplementation(async (path, init) => {
      if (init?.method === 'POST' && typeof init.body === 'string') {
        postedBodies.push({ path, body: JSON.parse(init.body) as Record<string, unknown> });
      }
      return (await server.handleRequest(path, init))!;
    });

    renderMailbox({ bot: 'main' });
    await screen.findByText('helper@studio');

    // Simulate another device taking `raced-name` on the server WITHOUT updating this page yet.
    const current = server.getSnapshot();
    server.setSnapshot({
      ...current,
      bots: [
        ...current.bots,
        {
          bot: 'product',
          open: true,
          names: [
            {
              name: 'raced-name',
              note: '',
              writes_from: true,
              since: '2026-12-24T13:29:00Z',
              closed_at: null,
              back_until: null,
              returns: false,
            },
          ],
        },
      ],
    });

    fireEvent.click(screen.getByRole('button', { name: '加一个名字' }));
    const dialog = await screen.findByRole('dialog');
    const nameInput = within(dialog).getByLabelText('名字') as HTMLInputElement;
    const noteInput = within(dialog).getByLabelText('备注（可以不写）') as HTMLInputElement;
    const addBtn = within(dialog).getByRole('button', { name: '加上' }) as HTMLButtonElement;

    // Local check passes (page does not know `raced-name`), server answers 409 name_taken.
    fireEvent.change(nameInput, { target: { value: 'raced-name' } });
    expect(addBtn.disabled).toBe(false);
    fireEvent.click(addBtn);
    await waitFor(() =>
      expect(within(dialog).getByRole('alert').textContent).toBe('这个名字产品伙伴在用。'),
    );

    // Add a fresh name with an empty note: POST explicitly sends `note: ""`.
    fireEvent.change(nameInput, { target: { value: 'zhaopin' } });
    fireEvent.change(noteInput, { target: { value: '' } });
    fireEvent.click(addBtn);

    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    await screen.findByText('zhaopin@studio');
    const lastAdd = postedBodies.filter((p) => p.path === '/api/mail/mailboxes/add').at(-1);
    expect(lastAdd?.body).toEqual({ bot: 'main', name: 'zhaopin', note: '' });
  });

  it('preserves note edits against late SSE, handles Escape & IME Escape without closing sheet, disables input while saving, and enforces one-active-switch guard', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: false });
    vi.setSystemTime(TEST_NOW_MS);
    const server = createFakePartnerMailboxServer({
      avibe: 'studio',
      bots: MAILBOX_SCENE_FIXTURES.multiNames.bots,
    });
    apiFetchMock.mockImplementation(async (path, init) => (await server.handleRequest(path, init))!);

    renderMailbox({ bot: 'product' });
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(screen.getByText('hiring@studio')).toBeTruthy();

    // Click address row using its natural accessible text (address + note).
    fireEvent.click(screen.getByRole('button', { name: /^hiring@studio/ }));
    const dialog = screen.getByRole('dialog');
    expect(within(dialog).getByText('3 位联系人写过这个地址')).toBeTruthy();
    expect(within(dialog).getByText('名字不能改。要换：加一个新的，再删掉旧的。')).toBeTruthy();

    // Open note edit by natural text (备注 + note value).
    fireEvent.click(within(dialog).getByRole('button', { name: /备注/ }));
    const noteInput = within(dialog).getByLabelText('备注') as HTMLInputElement;
    fireEvent.change(noteInput, { target: { value: '正在改的新备注' } });

    // Escape while IME composing does NOT cancel note edit or close sheet.
    fireEvent.keyDown(noteInput, { key: 'Escape', isComposing: true, keyCode: 229 });
    expect(within(dialog).getByLabelText('备注')).toBeTruthy();
    expect(screen.getByRole('dialog')).toBeTruthy();

    // Ordinary Escape cancels note edit WITHOUT closing the dialog.
    fireEvent.keyDown(noteInput, { key: 'Escape' });
    expect(within(dialog).queryByLabelText('备注')).toBeNull();
    expect(screen.getByRole('dialog')).toBeTruthy();

    // Re-enter edit, simulate background SSE update: late update MUST NOT overwrite draft.
    fireEvent.click(within(dialog).getByRole('button', { name: /备注/ }));
    const noteInput2 = within(dialog).getByLabelText('备注') as HTMLInputElement;
    fireEvent.change(noteInput2, { target: { value: '本地正在写的备注' } });

    server.setSnapshot({
      ...server.getSnapshot(),
      bots: server.getSnapshot().bots.map((b) =>
        b.bot !== 'product'
          ? b
          : {
              ...b,
              names: b.names.map((n) => (n.name === 'hiring' ? { ...n, note: '另一台设备的备注' } : n)),
            },
      ),
    });
    await act(async () => {
      activeEventHandlers[0].onMailboxesUpdated?.();
      vi.advanceTimersByTime(5_500);
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(noteInput2.value).toBe('本地正在写的备注');

    fireEvent.click(within(dialog).getByRole('button', { name: '保存' }));
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(within(dialog).queryByRole('button', { name: '保存' })).toBeNull();
    expect(within(dialog).getByText('本地正在写的备注')).toBeTruthy();

    // Toggle writes_from ON for `hiring`: switches primary to `hiring`.
    const writesSwitch = within(dialog).getByRole('switch', { name: '默认发件地址' });
    fireEvent.click(writesSwitch);
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(writesSwitch.getAttribute('aria-checked')).toBe('true');

    // Toggling writes_from OFF when >1 active names shows the switch-another-first hint.
    fireEvent.click(writesSwitch);
    expect(within(dialog).getByText('总要有一个默认发件地址：先把别的设成默认，这个就自动不是了。')).toBeTruthy();

    // Trying to delete while writes_from is ON asks to switch first.
    fireEvent.click(within(dialog).getByRole('button', { name: '删掉这个名字' }));
    expect(
      within(dialog).getByText('这是现在的默认发件地址。先把别的设成默认，再删掉它。'),
    ).toBeTruthy();
  });

  it('sends both POSTs in order when toggling writes_from and saving a note on the same name (P1)', async () => {
    const server = createFakePartnerMailboxServer({
      avibe: 'studio',
      bots: MAILBOX_SCENE_FIXTURES.multiNames.bots,
    });
    const changePayloads: Record<string, unknown>[] = [];
    apiFetchMock.mockImplementation(async (path, init) => {
      if (path === '/api/mail/mailboxes/change' && typeof init?.body === 'string') {
        changePayloads.push(JSON.parse(init.body) as Record<string, unknown>);
      }
      return (await server.handleRequest(path, init))!;
    });

    renderMailbox({ bot: 'product' });
    await screen.findByText('hiring@studio');

    fireEvent.click(screen.getByRole('button', { name: /^hiring@studio/ }));
    const dialog = await screen.findByRole('dialog');

    // Hold the writes_from POST, then edit and save the note while writes_from is still in flight.
    const heldSwitch = server.pauseNext('change');
    fireEvent.click(within(dialog).getByRole('switch', { name: '默认发件地址' }));
    await heldSwitch.entered;

    fireEvent.click(within(dialog).getByRole('button', { name: /备注/ }));
    const noteInput = within(dialog).getByLabelText('备注') as HTMLInputElement;
    fireEvent.change(noteInput, { target: { value: '同时改的备注' } });
    fireEvent.click(within(dialog).getByRole('button', { name: '保存' }));

    // Release the first POST; the queued note save must run second and BOTH must hold!
    await act(async () => {
      heldSwitch.release();
      await Promise.resolve();
    });

    await waitFor(() => expect(within(dialog).queryByRole('button', { name: '保存' })).toBeNull());
    expect(changePayloads).toEqual([
      { bot: 'product', name: 'hiring', writes_from: true },
      { bot: 'product', name: 'hiring', note: '同时改的备注' },
    ]);
    const finalHiring = server.getSnapshot().bots.find((b) => b.bot === 'product')?.names.find((n) => n.name === 'hiring');
    expect(finalHiring?.writes_from).toBe(true);
    expect(finalHiring?.note).toBe('同时改的备注');
  });

  it('focuses Keep on inline delete confirm, disables all Bring back buttons during restore, and omits note on restore', async () => {
    const server = createFakePartnerMailboxServer({
      avibe: 'studio',
      bots: MAILBOX_SCENE_FIXTURES.multiNames.bots,
    });
    let resolveRestore: ((res: Response) => void) | null = null;
    const restoreBodies: Record<string, unknown>[] = [];
    apiFetchMock.mockImplementation((path, init) => {
      if (path === '/api/mail/mailboxes/add' && typeof init?.body === 'string') {
        const parsed = JSON.parse(init.body) as Record<string, unknown>;
        restoreBodies.push(parsed);
        return new Promise<Response>((resolve) => {
          resolveRestore = resolve;
        });
      }
      return server.handleRequest(path, init).then((r) => r!);
    });

    renderMailbox({ bot: 'product' });
    await screen.findByText('hiring@studio');

    // Remove `hiring` first; inline delete confirmation focuses 「不删」.
    fireEvent.click(screen.getByRole('button', { name: /^hiring@studio/ }));
    const dialog = await screen.findByRole('dialog');
    fireEvent.click(within(dialog).getByRole('button', { name: '删掉这个名字' }));
    const keepBtn = within(dialog).getByRole('button', { name: '不删' });
    expect(document.activeElement).toBe(keepBtn);

    fireEvent.click(within(dialog).getByRole('button', { name: '删掉' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());

    // Now two removed names (`hiring` and `old-desk`) have Bring back buttons; clicking one disables BOTH.
    const restoreButtons = (await screen.findAllByRole('button', { name: '拿回来' })) as HTMLButtonElement[];
    expect(restoreButtons).toHaveLength(2);
    fireEvent.click(restoreButtons[0]);
    expect(restoreButtons[0].disabled).toBe(true);
    expect(restoreButtons[1].disabled).toBe(true);
    expect(restoreBodies[0]).toEqual({ bot: 'product', name: 'hiring' });
    expect('note' in restoreBodies[0]).toBe(false);

    const restoredBot = await server.client.addName({ bot: 'product', name: 'hiring' });
    await act(async () => {
      resolveRestore!(
        new Response(JSON.stringify(restoredBot), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        }),
      );
      await Promise.resolve();
    });
    await waitFor(() =>
      expect(screen.getAllByRole('button', { name: '拿回来' })).toHaveLength(1),
    );
  });

  it('clears stale close and name-detail sheets when their ground changes in another window (P1-1)', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: false });
    vi.setSystemTime(TEST_NOW_MS);
    const server = createFakePartnerMailboxServer({
      avibe: 'studio',
      bots: MAILBOX_SCENE_FIXTURES.multiNames.bots,
    });
    apiFetchMock.mockImplementation(async (path, init) => (await server.handleRequest(path, init))!);

    renderMailbox({ bot: 'product' });
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(screen.getByText('hiring@studio')).toBeTruthy();

    // 1. Open Close sheet, close mailbox in another window, then tap 「重新开通」: Close sheet must NOT reopen.
    fireEvent.click(screen.getByRole('button', { name: '关掉邮箱' }));
    expect(screen.getByRole('dialog')).toBeTruthy();

    await server.client.closeMailbox({ bot: 'product' });
    await act(async () => {
      activeEventHandlers[0].onMailboxesUpdated?.();
      vi.advanceTimersByTime(5_500);
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(screen.queryByRole('dialog')).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: '重新开通' }));
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(screen.getByText('product@studio')).toBeTruthy();
    expect(screen.queryByRole('dialog')).toBeNull();

    // 2. Open `hiring` detail sheet, remove `hiring` in another window, then tap 「拿回来」: sheet must NOT reopen.
    fireEvent.click(screen.getByRole('button', { name: /^hiring@studio/ }));
    expect(screen.getByRole('dialog')).toBeTruthy();

    await server.client.closeMailbox({ bot: 'product', name: 'hiring' });
    await act(async () => {
      activeEventHandlers[0].onMailboxesUpdated?.();
      vi.advanceTimersByTime(5_500);
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(screen.queryByRole('dialog')).toBeNull();

    const bringBackBtns = screen.getAllByRole('button', { name: '拿回来' });
    fireEvent.click(bringBackBtns[0]);
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(screen.getByRole('button', { name: /^hiring@studio/ })).toBeTruthy();
    expect(screen.queryByRole('dialog')).toBeNull();
  });

  it('keeps restoreError visible after a re-read returning unchanged entry content and clears it once entry changes (P2-A)', async () => {
    const server = createFakePartnerMailboxServer({
      avibe: 'studio',
      bots: MAILBOX_SCENE_FIXTURES.multiNames.bots,
    });
    let getCount = 0;
    apiFetchMock.mockImplementation(async (path, init) => {
      if (path === '/api/mail/mailboxes') getCount += 1;
      return (await server.handleRequest(path, init))!;
    });

    renderMailbox({ bot: 'product' });
    await screen.findByText('old-desk@studio');
    const getsBeforeRestore = getCount;

    // `unknown` refusal triggers a follow-up GET returning the exact same entry content.
    server.setActionRefusal('add', { error: 'unknown' });
    fireEvent.click(screen.getByRole('button', { name: '拿回来' }));

    await waitFor(() => expect(getCount).toBeGreaterThan(getsBeforeRestore));
    // Red error line MUST remain standing even though GET returned a fresh object reference.
    expect(screen.getByText('没有拿回来，再试一次。')).toBeTruthy();

    // Once the entry genuinely changes (e.g. another window restores the name), the line clears.
    server.setActionRefusal('add', null);
    await server.client.addName({ bot: 'product', name: 'old-desk' });
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: '拿回来' }));
      await Promise.resolve();
    });
    await waitFor(() => expect(screen.queryByText('没有拿回来，再试一次。')).toBeNull());
  });

  it('does not let a late POST answer from a closed AddNameSheet close a newly opened AddNameSheet (P2-1)', async () => {
    const server = createFakePartnerMailboxServer({
      avibe: 'studio',
      bots: MAILBOX_SCENE_FIXTURES.firstOpened.bots,
    });
    let resolveFirstAdd!: (res: Response) => void;
    apiFetchMock.mockImplementation((path, init) => {
      if (path === '/api/mail/mailboxes/add') {
        return new Promise<Response>((resolve) => {
          resolveFirstAdd = resolve;
        });
      }
      return server.handleRequest(path, init).then((r) => r!);
    });

    renderMailbox({ bot: 'main' });
    await screen.findByText('helper@studio');

    fireEvent.click(screen.getByRole('button', { name: '加一个名字' }));
    const firstDialog = await screen.findByRole('dialog');
    fireEvent.change(within(firstDialog).getByLabelText('名字'), { target: { value: 'first-one' } });
    fireEvent.click(within(firstDialog).getByRole('button', { name: '加上' }));

    // Close the first sheet while the POST is still in flight, then open a new sheet and type a second name.
    fireEvent.click(within(firstDialog).getByRole('button', { name: '关闭' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());

    fireEvent.click(screen.getByRole('button', { name: '加一个名字' }));
    const secondDialog = await screen.findByRole('dialog');
    const secondInput = within(secondDialog).getByLabelText('名字') as HTMLInputElement;
    fireEvent.change(secondInput, { target: { value: 'second-one' } });

    const addedBot = await server.client.addName({ bot: 'main', name: 'first-one', note: '' });
    await act(async () => {
      resolveFirstAdd(
        new Response(JSON.stringify(addedBot), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        }),
      );
      await Promise.resolve();
    });

    // The newly opened sheet MUST stay open with `second-one` intact.
    expect(screen.getByRole('dialog')).toBeTruthy();
    expect(secondInput.value).toBe('second-one');
  });

  it('refetches on 409 changed and 403 POST without hiding the section, and surfaces failures for add/change/remove/close/reopen/restore', async () => {
    const server = createFakePartnerMailboxServer({
      avibe: 'studio',
      bots: MAILBOX_SCENE_FIXTURES.multiNames.bots,
    });
    let getCount = 0;
    apiFetchMock.mockImplementation(async (path, init) => {
      if (path === '/api/mail/mailboxes') getCount += 1;
      return (await server.handleRequest(path, init))!;
    });

    renderMailbox({ bot: 'product' });
    await screen.findByText('hiring@studio');
    const baseGets = getCount;

    // 403 on POST add shows inline error + re-reads GET (does NOT vanish the section).
    server.setActionRefusal('add', { error: 'forbidden' });
    fireEvent.click(screen.getByRole('button', { name: '加一个名字' }));
    const addDlg = await screen.findByRole('dialog');
    fireEvent.change(within(addDlg).getByLabelText('名字'), { target: { value: 'press' } });
    fireEvent.click(within(addDlg).getByRole('button', { name: '加上' }));
    await waitFor(() => expect(within(addDlg).getByRole('alert').textContent).toBe('没有加上，再试一次。'));
    await waitFor(() => expect(getCount).toBeGreaterThan(baseGets));
    fireEvent.click(within(addDlg).getByRole('button', { name: '关闭' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());

    // Failed restore (`later`) clears after a fresh entry update from another device.
    server.setActionRefusal('add', { error: 'later' });
    fireEvent.click(screen.getByRole('button', { name: '拿回来' }));
    await screen.findByText('没有拿回来，再试一次。');
    server.setActionRefusal('add', null);

    // 409 `changed` on changeName shows 「这条记录刚刚变了。」 and re-reads GET.
    const getsBeforeChange = getCount;
    server.setActionRefusal('change', { error: 'changed' });
    fireEvent.click(screen.getByRole('button', { name: /^hiring@studio/ }));
    const detailDlg = await screen.findByRole('dialog');
    fireEvent.click(within(detailDlg).getByRole('switch', { name: '默认发件地址' }));
    await waitFor(() => expect(within(detailDlg).getByRole('alert').textContent).toBe('这条记录刚刚变了。'));
    await waitFor(() => expect(getCount).toBeGreaterThan(getsBeforeChange));

    // Failed remove (`later`) shows inline delete error.
    server.setActionRefusal('close', { error: 'later' });
    fireEvent.click(within(detailDlg).getByRole('button', { name: '删掉这个名字' }));
    fireEvent.click(within(detailDlg).getByRole('button', { name: '删掉' }));
    await waitFor(() => expect(within(detailDlg).getByRole('alert').textContent).toBe('没有删掉，再试一次。'));
    fireEvent.click(within(detailDlg).getByRole('button', { name: '关闭' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());

    // Failed close mailbox shows inline close error.
    fireEvent.click(screen.getByRole('button', { name: '关掉邮箱' }));
    const closeDlg = await screen.findByRole('dialog');
    fireEvent.click(within(closeDlg).getByRole('button', { name: '关掉' }));
    await waitFor(() => expect(within(closeDlg).getByRole('alert').textContent).toBe('没有关上，再试一次。'));
    server.setActionRefusal('close', null);
    fireEvent.click(within(closeDlg).getByRole('button', { name: '关掉' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());

    // Failed reopen shows inline reopen error.
    server.setActionRefusal('open', { error: 'later' });
    fireEvent.click(await screen.findByRole('button', { name: '重新开通' }));
    await screen.findByText('没有重新开通，再试一次。');
  });

  it('shows single-name writes_from message, hides delete action when only one name exists, and omits Who writes here when used is absent', async () => {
    const server = createFakePartnerMailboxServer({
      avibe: 'studio',
      bots: MAILBOX_SCENE_FIXTURES.registering.bots,
    });
    apiFetchMock.mockImplementation(async (path, init) => (await server.handleRequest(path, init))!);

    renderMailbox({ bot: 'main' });
    await screen.findByText('helper@studio');
    fireEvent.click(screen.getByRole('button', { name: /^helper@studio/ }));

    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).queryByText('谁在用')).toBeNull();
    expect(within(dialog).queryByRole('button', { name: '删掉这个名字' })).toBeNull();

    // Toggling off the only name's switch shows the single-name explanation.
    fireEvent.click(within(dialog).getByRole('switch', { name: '默认发件地址' }));
    expect(within(dialog).getByText('它只有这一个地址，寄信就用它。')).toBeTruthy();
  });

  it('retains existing mailbox on an unreadable 200 GET body and suppresses follow-up reads if letters flips false during a pending mutation', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: false });
    vi.setSystemTime(TEST_NOW_MS);
    const server = createFakePartnerMailboxServer({
      avibe: 'studio',
      bots: MAILBOX_SCENE_FIXTURES.firstOpened.bots,
    });
    let getCount = 0;
    let returnCorruptNextGet = false;
    let resolvePendingClose: ((res: Response) => void) | null = null;

    apiFetchMock.mockImplementation((path, init) => {
      if (path === '/api/mail/mailboxes') {
        getCount += 1;
        if (returnCorruptNextGet) {
          returnCorruptNextGet = false;
          return Promise.resolve(new Response('truncated-not-json', { status: 200 }));
        }
        return server.handleRequest(path, init).then((r) => r!);
      }
      if (path === '/api/mail/mailboxes/close') {
        return new Promise<Response>((resolve) => {
          resolvePendingClose = resolve;
        });
      }
      return server.handleRequest(path, init).then((r) => r!);
    });

    const api = { connectWorkbenchEvents: connectEventsSpy } as unknown as ApiContextType;
    const i18n = createI18n('zh');
    const botsState = createBotsState();

    const { rerender, container } = render(
      buildMailboxTree({ bot: 'main', letters: true, i18n, botsState, api }),
    );
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(screen.getByText('helper@studio')).toBeTruthy();
    expect(getCount).toBe(1);

    // Corrupt 200 body on refresh must NOT wipe the loaded mailbox into empty state.
    returnCorruptNextGet = true;
    await act(async () => {
      activeEventHandlers[0].onMailboxesUpdated?.();
      vi.advanceTimersByTime(5_500);
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(getCount).toBe(2);
    expect(screen.getByText('helper@studio')).toBeTruthy();

    // Start a mutation, then flip `letters` off before it settles.
    fireEvent.click(screen.getByRole('button', { name: '关掉邮箱' }));
    const dialog = screen.getByRole('dialog');
    fireEvent.click(within(dialog).getByRole('button', { name: '关掉' }));
    expect(resolvePendingClose).not.toBeNull();

    rerender(buildMailboxTree({ bot: 'main', letters: false, i18n, botsState, api }));
    expect(container.innerHTML).toBe('');

    const countBeforeSettle = getCount;
    await act(async () => {
      resolvePendingClose!(
        new Response(
          JSON.stringify({ bot: 'main', open: false, names: MAILBOX_SCENE_FIXTURES.closed.bots[0].names }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        ),
      );
      await Promise.resolve();
    });
    // Zero follow-up GETs after `letters` turned false.
    expect(getCount).toBe(countBeforeSettle);
    expect(container.innerHTML).toBe('');
  });

  it('serializes writes_from switches across two names per partner (P2-7) and finishes queued POSTs after unmount (P1)', async () => {
    const server = createFakePartnerMailboxServer({
      avibe: 'studio',
      bots: MAILBOX_SCENE_FIXTURES.multiNames.bots,
    });
    const changePayloads: Record<string, unknown>[] = [];
    apiFetchMock.mockImplementation(async (path, init) => {
      if (path === '/api/mail/mailboxes/change' && typeof init?.body === 'string') {
        changePayloads.push(JSON.parse(init.body) as Record<string, unknown>);
      }
      return (await server.handleRequest(path, init))!;
    });

    // Capture hook actions through a small harness using the same context tree.
    let hookState: ReturnType<typeof usePartnerMailbox> | null = null;
    function Probe({ bot }: { bot: string }) {
      hookState = usePartnerMailbox(bot);
      return null;
    }
    const api = { connectWorkbenchEvents: connectEventsSpy } as unknown as ApiContextType;
    const { unmount } = render(
      <InstanceAuthorizationContext.Provider
        value={{
          remote: false,
          instanceKind: 'personal',
          instanceRole: 'owner',
          capabilities: OWNER_INSTANCE_CAPABILITIES,
          letters: true,
        }}
      >
        <ApiContext.Provider value={api}>
          <RouteSurfaceActiveContext.Provider value={true}>
            <Probe bot="product" />
          </RouteSurfaceActiveContext.Provider>
        </ApiContext.Provider>
      </InstanceAuthorizationContext.Provider>,
    );
    await waitFor(() => expect(hookState?.entry?.bot).toBe('product'));

    // Tap writes_from on `hiring` (slow), then writes_from on `product`, then leave the page!
    const heldFirst = server.pauseNext('change');
    let firstPromise!: ReturnType<ReturnType<typeof usePartnerMailbox>['changeName']>;
    let secondPromise!: ReturnType<ReturnType<typeof usePartnerMailbox>['changeName']>;
    act(() => {
      firstPromise = hookState!.changeName({ name: 'hiring', writes_from: true });
      secondPromise = hookState!.changeName({ name: 'product', writes_from: true });
    });
    await heldFirst.entered;
    // Only the first POST went out so far (`bot:product` queue holds the second).
    expect(changePayloads).toEqual([{ bot: 'product', name: 'hiring', writes_from: true }]);

    // Leave the page while the first is still running -> queued second POST MUST still go out in order!
    unmount();
    await act(async () => {
      heldFirst.release();
      const [r1, r2] = await Promise.all([firstPromise, secondPromise]);
      expect(r1.ok).toBe(true);
      expect(r2.ok).toBe(true);
    });

    expect(changePayloads).toEqual([
      { bot: 'product', name: 'hiring', writes_from: true },
      { bot: 'product', name: 'product', writes_from: true },
    ]);
    const finalNames = server.getSnapshot().bots.find((b) => b.bot === 'product')?.names ?? [];
    expect(finalNames.find((n) => n.name === 'product')?.writes_from).toBe(true);
    expect(finalNames.find((n) => n.name === 'hiring')?.writes_from).toBe(false);
  });

  it('handles MUST 1 (second press after applied 502 says 「这条记录刚刚变了。」, never false failure), MUST 2 (partner-wide hidden switch across sheet close/reopen, other name, and mid-flight GET before 502), and SHOULD 3 (clears uncertain sentence on read, auto-closes AddNameSheet and note editor)', async () => {
    // Helper: wire a fake server where a flagged POST ACTUALLY APPLIES on the fake server
    // before answering 502 HTML (or 200 broken body), and GET /api/mail/mailboxes can be held.
    function setupRaceHarness(bots: PartnerMailboxBot[]) {
      const server = createFakePartnerMailboxServer({ avibe: 'studio', bots });
      let getCount = 0;
      let holdGets = false;
      const heldGets: Array<() => void> = [];
      let onGetEntered: (() => void) | null = null;
      let nextPost502AfterApply = false;
      let nextPost502NoApply = false;
      let pauseNextPost = false;
      let onPostPaused: (() => void) | null = null;
      let releasePausedPost: (() => void) | null = null;

      apiFetchMock.mockImplementation(async (path, init) => {
        const method = (init?.method ?? 'GET').toUpperCase();
        if (method === 'GET' && path === '/api/mail/mailboxes') {
          getCount += 1;
          if (holdGets) {
            onGetEntered?.();
            onGetEntered = null;
            await new Promise<void>((resolve) => {
              heldGets.push(resolve);
            });
          }
          return (await server.handleRequest(path, init))!;
        }
        if (method === 'POST') {
          if (pauseNextPost) {
            pauseNextPost = false;
            onPostPaused?.();
            onPostPaused = null;
            await new Promise<void>((resolve) => {
              releasePausedPost = resolve;
            });
          }
          if (nextPost502AfterApply) {
            nextPost502AfterApply = false;
            // Apply on the fake server first, then lose the answer (502 HTML)!
            await server.handleRequest(path, init);
            return new Response('<html>502 Bad Gateway</html>', { status: 502 });
          }
          if (nextPost502NoApply) {
            nextPost502NoApply = false;
            return new Response('<html>502 Bad Gateway</html>', { status: 502 });
          }
        }
        return (await server.handleRequest(path, init))!;
      });

      const releaseAllGets = async () => {
        holdGets = false;
        const list = heldGets.splice(0, heldGets.length);
        await act(async () => {
          for (const resolve of list) resolve();
          await Promise.resolve();
          await Promise.resolve();
          await Promise.resolve();
        });
      };

      const waitNextGet = () =>
        new Promise<void>((resolve) => {
          onGetEntered = resolve;
        });

      const waitPostPaused = () =>
        new Promise<void>((resolve) => {
          onPostPaused = resolve;
        });

      return {
        server,
        getCount: () => getCount,
        setHoldGets: (v: boolean) => { holdGets = v; },
        arm502AfterApply: () => { nextPost502AfterApply = true; },
        arm502NoApply: () => { nextPost502NoApply = true; },
        armPauseNextPost: () => { pauseNextPost = true; },
        releasePausedPost: () => { releasePausedPost?.(); releasePausedPost = null; },
        waitNextGet,
        waitPostPaused,
        releaseAllGets,
      };
    }

    // --- MUST 2 (a) & (b): partner-wide hidden switch across close/reopen, other name, and mid-flight GET before 502 ---
    const hSwitch = setupRaceHarness(MAILBOX_SCENE_FIXTURES.multiNames.bots);
    renderMailbox({ bot: 'product' });
    await screen.findByText('hiring@studio');

    // (b) Trigger writes_from switch (slow POST); while POST is out, a background GET lands
    // and replaces `entry` (E0 -> E1); THEN the POST returns 502 while the post-502 GET is held!
    fireEvent.click(screen.getByRole('button', { name: /^hiring@studio/ }));
    let detailDlg = await screen.findByRole('dialog');
    const postPaused = hSwitch.waitPostPaused();
    hSwitch.armPauseNextPost();
    hSwitch.arm502NoApply();
    fireEvent.click(within(detailDlg).getByRole('switch', { name: '默认发件地址' }));
    await postPaused;

    // Background GET lands BEFORE the 502 (bump Date.now past the 5 s gatherer window so SSE triggers immediately)!
    const getsBeforeBg = hSwitch.getCount();
    dateNowSpy?.mockReturnValue(TEST_NOW_MS + 10_000);
    await act(async () => {
      for (const listener of activeEventHandlers) listener.onMailboxesUpdated?.();
      await Promise.resolve();
      await Promise.resolve();
      await Promise.resolve();
    });
    await waitFor(() => expect(hSwitch.getCount()).toBeGreaterThan(getsBeforeBg));

    // Now hold the post-502 GET and let the 502 arrive: switch MUST STILL be hidden (anchored on E1, not E0)!
    hSwitch.setHoldGets(true);
    const post502ReadEntered = hSwitch.waitNextGet();
    hSwitch.releasePausedPost();
    await post502ReadEntered;
    await waitFor(() =>
      expect(within(detailDlg).getByRole('alert').textContent).toBe('没有收到回应，不知道有没有生效。'),
    );
    expect(within(detailDlg).queryByRole('switch', { name: '默认发件地址' })).toBeNull();

    // (a) Close sheet and reopen the SAME name while the read is held -> switch STILL hidden!
    fireEvent.click(within(detailDlg).getByRole('button', { name: '关闭' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    fireEvent.click(screen.getByRole('button', { name: /^hiring@studio/ }));
    detailDlg = await screen.findByRole('dialog');
    expect(within(detailDlg).queryByRole('switch', { name: '默认发件地址' })).toBeNull();

    // (a) Close and open the OTHER name (`product@studio`) while the read is held -> switch STILL hidden!
    fireEvent.click(within(detailDlg).getByRole('button', { name: '关闭' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    fireEvent.click(screen.getByRole('button', { name: /^product@studio/ }));
    detailDlg = await screen.findByRole('dialog');
    expect(within(detailDlg).queryByRole('switch', { name: '默认发件地址' })).toBeNull();

    // Release the held read -> switch reappears across the partner!
    await hSwitch.releaseAllGets();
    expect(await within(detailDlg).findByRole('switch', { name: '默认发件地址' })).toBeTruthy();

    // --- SHOULD 3: uncertain sentence clears when read answers; note editor & AddNameSheet auto-close when confirmed ---
    // Note editor: apply on server + 502 + hold GET -> shows uncertain -> release GET -> note editor closes & shows new note!
    fireEvent.click(within(detailDlg).getByRole('button', { name: /备注/ }));
    const noteInput = within(detailDlg).getByLabelText('备注');
    fireEvent.change(noteInput, { target: { value: 'Updated via 502' } });
    hSwitch.setHoldGets(true);
    const noteReadEntered = hSwitch.waitNextGet();
    hSwitch.arm502AfterApply();
    fireEvent.click(within(detailDlg).getByRole('button', { name: '保存' }));
    await noteReadEntered;
    await waitFor(() =>
      expect(within(detailDlg).getByRole('alert').textContent).toBe('没有收到回应，不知道有没有生效。'),
    );
    await hSwitch.releaseAllGets();
    await waitFor(() => expect(within(detailDlg).queryByLabelText('备注')).toBeNull());
    expect(within(detailDlg).getByText('Updated via 502')).toBeTruthy();
    expect(within(detailDlg).queryByRole('alert')).toBeNull();
    fireEvent.click(within(detailDlg).getByRole('button', { name: '关闭' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());

    // AddNameSheet (Codex P2): editing the note while a post-502 read is pending invalidates auto-close
    // so the newly edited note is NOT silently discarded when GET confirms the name!
    fireEvent.click(screen.getByRole('button', { name: '加一个名字' }));
    let addDlg = await screen.findByRole('dialog');
    fireEvent.change(within(addDlg).getByLabelText('名字'), { target: { value: 'support' } });
    hSwitch.setHoldGets(true);
    const addNoteEditRead = hSwitch.waitNextGet();
    hSwitch.arm502AfterApply();
    fireEvent.click(within(addDlg).getByRole('button', { name: '加上' }));
    await addNoteEditRead;
    fireEvent.change(within(addDlg).getByLabelText('备注（可以不写）'), { target: { value: 'Unsaved draft' } });
    await hSwitch.releaseAllGets();
    expect(within(addDlg).getByDisplayValue('Unsaved draft')).toBeTruthy();
    fireEvent.click(within(addDlg).getByRole('button', { name: '关闭' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    await screen.findByText('support@studio');

    // AddNameSheet (SHOULD 3): apply on server + 502 + hold GET (no further edit) -> shows uncertain -> release GET -> closes automatically!
    fireEvent.click(screen.getByRole('button', { name: '加一个名字' }));
    addDlg = await screen.findByRole('dialog');
    fireEvent.change(within(addDlg).getByLabelText('名字'), { target: { value: 'press' } });
    hSwitch.setHoldGets(true);
    const addReadEntered = hSwitch.waitNextGet();
    hSwitch.arm502AfterApply();
    fireEvent.click(within(addDlg).getByRole('button', { name: '加上' }));
    await addReadEntered;
    await waitFor(() =>
      expect(within(addDlg).getByRole('alert').textContent).toBe('没有收到回应，不知道有没有生效。'),
    );
    await hSwitch.releaseAllGets();
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    await screen.findByText('press@studio');

    // --- MUST 1: First press applied on fake server + 502, read held, SECOND press across all five flows ---
    // (1) Restore name (`拿回来`): first press applies + 502, read held, second press -> server answers name_taken (same bot) -> 「这条记录刚刚变了。」 (NOT 「没有拿回来…」)
    hSwitch.setHoldGets(true);
    const restoreRead = hSwitch.waitNextGet();
    hSwitch.arm502AfterApply();
    fireEvent.click(screen.getByRole('button', { name: '拿回来' }));
    await restoreRead;
    await screen.findByText('没有收到回应，不知道有没有生效。');
    fireEvent.click(screen.getByRole('button', { name: '拿回来' }));
    await screen.findByText('这条记录刚刚变了。');
    expect(screen.queryByText(/没有拿回来/)).toBeNull();
    await hSwitch.releaseAllGets();
    await screen.findByText('old-desk@studio');
    expect(screen.queryByRole('button', { name: '拿回来' })).toBeNull();

    // (2) Delete name (`删掉`): first press applies + 502, read held, second press -> 409 changed -> 「这条记录刚刚变了。」 (NOT 「没有删掉…」), release read -> closes sheet!
    fireEvent.click(screen.getByRole('button', { name: /^hiring@studio/ }));
    detailDlg = await screen.findByRole('dialog');
    fireEvent.click(within(detailDlg).getByRole('button', { name: '删掉这个名字' }));
    hSwitch.setHoldGets(true);
    const delRead = hSwitch.waitNextGet();
    hSwitch.arm502AfterApply();
    fireEvent.click(within(detailDlg).getByRole('button', { name: '删掉' }));
    await delRead;
    await waitFor(() =>
      expect(within(detailDlg).getByRole('alert').textContent).toBe('没有收到回应，不知道有没有生效。'),
    );
    fireEvent.click(within(detailDlg).getByRole('button', { name: '删掉' }));
    await waitFor(() =>
      expect(within(detailDlg).getByRole('alert').textContent).toBe('这条记录刚刚变了。'),
    );
    expect(within(detailDlg).queryByText(/没有删掉/)).toBeNull();
    await hSwitch.releaseAllGets();
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());

    // (3) Close mailbox (`关掉`): first press applies + 502, read held, second press -> 409 changed -> 「这条记录刚刚变了。」 (NOT 「没有关上…」), release read -> closes sheet!
    fireEvent.click(screen.getByRole('button', { name: '关掉邮箱' }));
    const closeDlg = await screen.findByRole('dialog');
    hSwitch.setHoldGets(true);
    const closeRead = hSwitch.waitNextGet();
    hSwitch.arm502AfterApply();
    fireEvent.click(within(closeDlg).getByRole('button', { name: '关掉' }));
    await closeRead;
    await waitFor(() =>
      expect(within(closeDlg).getByRole('alert').textContent).toBe('没有收到回应，不知道有没有生效。'),
    );
    fireEvent.click(within(closeDlg).getByRole('button', { name: '关掉' }));
    await waitFor(() =>
      expect(within(closeDlg).getByRole('alert').textContent).toBe('这条记录刚刚变了。'),
    );
    expect(within(closeDlg).queryByText(/没有关上/)).toBeNull();
    await hSwitch.releaseAllGets();
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());

    // (4) Reopen mailbox (`重新开通`): first press applies + 502, read held, second press -> 409 changed -> 「这条记录刚刚变了。」 (NOT 「没有重新开通…」), release read -> shows open card!
    hSwitch.setHoldGets(true);
    const reopenRead = hSwitch.waitNextGet();
    hSwitch.arm502AfterApply();
    fireEvent.click(await screen.findByRole('button', { name: '重新开通' }));
    await reopenRead;
    await screen.findByText('没有收到回应，不知道有没有生效。');
    fireEvent.click(screen.getByRole('button', { name: '重新开通' }));
    await screen.findByText('这条记录刚刚变了。');
    expect(screen.queryByText(/没有重新开通/)).toBeNull();
    await hSwitch.releaseAllGets();
    await screen.findByText('product@studio');

    // (5) Open first mailbox (`开通`): first press applies + 502, read held, second press -> 409 changed -> 「这条记录刚刚变了。」 (NOT 「没有开通…」), release read -> closes sheet!
    // Also verify SHOULD 3: when open did NOT apply + 502, releasing GET clears 「不知道有没有生效」!
    cleanup();
    const hOpen = setupRaceHarness([]);
    renderMailbox({ bot: 'main' });
    fireEvent.click(await screen.findByRole('button', { name: '开通邮箱' }));
    const openDlg = await screen.findByRole('dialog');
    fireEvent.change(within(openDlg).getByLabelText('它的名字'), { target: { value: 'helper' } });

    // SHOULD 3 + reader follow-up: 502 without apply -> shows uncertain while read is held ->
    // read answers confirming it is still undone -> swaps to action's own 「没有开通，再试一次。」!
    hOpen.setHoldGets(true);
    const noApplyRead = hOpen.waitNextGet();
    hOpen.arm502NoApply();
    fireEvent.click(within(openDlg).getByRole('button', { name: '开通' }));
    await noApplyRead;
    await waitFor(() =>
      expect(within(openDlg).getByRole('alert').textContent).toBe('没有收到回应，不知道有没有生效。'),
    );
    await hOpen.releaseAllGets();
    await waitFor(() =>
      expect(within(openDlg).getByRole('alert').textContent).toBe('没有开通，再试一次。'),
    );

    // MUST 1: 502 AFTER apply -> read held -> second press -> 「这条记录刚刚变了。」 (NOT 「没有开通…」) -> release read -> closes sheet!
    hOpen.setHoldGets(true);
    const openRead = hOpen.waitNextGet();
    hOpen.arm502AfterApply();
    fireEvent.click(within(openDlg).getByRole('button', { name: '开通' }));
    await openRead;
    await waitFor(() =>
      expect(within(openDlg).getByRole('alert').textContent).toBe('没有收到回应，不知道有没有生效。'),
    );
    fireEvent.click(within(openDlg).getByRole('button', { name: '开通' }));
    await waitFor(() =>
      expect(within(openDlg).getByRole('alert').textContent).toBe('这条记录刚刚变了。'),
    );
    expect(within(openDlg).queryByText(/没有开通/)).toBeNull();
    await hOpen.releaseAllGets();
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    await screen.findByText('helper@studio');
  });
});
