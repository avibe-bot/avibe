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
import type { WorkbenchEventHandlers } from '@/lib/apiClient/types';
import type { Bot } from '@/lib/bots';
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
vi.mock('@/lib/apiFetch', () => ({
  apiFetch: (path: string, init?: RequestInit) => apiFetchMock(path, init),
}));

import { PartnerMailbox } from './PartnerMailbox';
import { PAIR_AVIBE_HREF, RENAME_AVIBE_HREF } from './partnerMailboxApi';
import { createFakePartnerMailboxServer, MAILBOX_SCENE_FIXTURES } from './partnerMailboxFixtures';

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

function renderMailbox({
  bot = 'main',
  partnerName,
  letters = true,
  capabilities = OWNER_INSTANCE_CAPABILITIES,
  lng = 'zh',
  onNavigate,
}: {
  bot?: string;
  partnerName?: string;
  letters?: boolean;
  capabilities?: InstanceCapabilities;
  lng?: 'zh' | 'en';
  onNavigate?: (href: string) => void;
} = {}) {
  const api = {
    connectWorkbenchEvents: connectEventsSpy,
  } as unknown as ApiContextType;

  return render(
    <I18nextProvider i18n={createI18n(lng)}>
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
          <BotsContext.Provider value={createBotsState()}>
            <PartnerMailbox bot={bot} partnerName={partnerName} onNavigate={onNavigate} />
          </BotsContext.Provider>
        </InstanceAuthorizationContext.Provider>
      </ApiContext.Provider>
    </I18nextProvider>,
  );
}

beforeEach(() => {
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
  it('renders nothing and makes zero requests or event subscriptions when letters flag is false/missing', () => {
    const { container } = renderMailbox({ letters: false });
    expect(container.innerHTML).toBe('');
    expect(apiFetchMock).not.toHaveBeenCalled();
    expect(connectEventsSpy).not.toHaveBeenCalled();
  });

  it('renders nothing when GET /api/mail/mailboxes returns 403', async () => {
    apiFetchMock.mockResolvedValue(new Response(JSON.stringify({ error: 'forbidden' }), { status: 403 }));
    const { container } = renderMailbox({ letters: true });
    await waitFor(() => expect(apiFetchMock).toHaveBeenCalledTimes(1));
    expect(container.innerHTML).toBe('');
  });

  it('shows empty state for owner vs viewer, opens the first mailbox with suggestion and rename link, and renders the opened card', async () => {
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
    expect(screen.getByText('写信用这个')).toBeTruthy();
    expect(screen.getByText('只有好友能给它写信。')).toBeTruthy();

    // Viewer sees the empty line without open button.
    cleanup();
    const emptyServer = createFakePartnerMailboxServer({ avibe: 'studio', bots: [] });
    apiFetchMock.mockImplementation(async (path, init) => (await emptyServer.handleRequest(path, init))!);
    renderMailbox({
      bot: 'main',
      capabilities: { ...DENIED_INSTANCE_CAPABILITIES, can_read_instance: true },
    });
    await screen.findByText('只有所有者能开通。');
    expect(screen.queryByRole('button', { name: '开通邮箱' })).toBeNull();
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

  it('shows unpaired, pair_again, not_offered, and macOS allow states in Open sheet', async () => {
    const server = createFakePartnerMailboxServer({ avibe: null, bots: [] });
    apiFetchMock.mockImplementation(async (path, init) => (await server.handleRequest(path, init))!);

    const onNavigate = vi.fn();
    renderMailbox({ bot: 'main', onNavigate });
    await screen.findByRole('button', { name: '开通邮箱' });
    fireEvent.click(screen.getByRole('button', { name: '开通邮箱' }));

    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByText('还没有名字')).toBeTruthy();
    expect(within(dialog).getByText('这台 Avibe 还没有和 avibe.bot 配对，所以没有名字，别人找不到它。')).toBeTruthy();
    expect((within(dialog).getByRole('button', { name: '开通' }) as HTMLButtonElement).disabled).toBe(true);

    fireEvent.click(within(dialog).getByRole('link', { name: '去配对' }));
    expect(onNavigate).toHaveBeenCalledWith(PAIR_AVIBE_HREF);

    // Server refusal `allow` keeps the dialog open with macOS keychain guidance.
    cleanup();
    const pairedServer = createFakePartnerMailboxServer({
      avibe: 'studio',
      bots: [],
      suggestions: { main: 'helper' },
      openRefusal: { error: 'allow' },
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
      expect(within(openDlg).getByRole('alert').textContent).toContain('钥匙串'),
    );

    // Server refusal `not_offered` hides the Pair button.
    pairedServer.setOpenRefusal({ error: 'not_offered' });
    fireEvent.change(nameInput, { target: { value: 'helper2' } });
    fireEvent.click(within(openDlg).getByRole('button', { name: '开通' }));
    await waitFor(() =>
      expect(within(openDlg).getByText('这台暂时不提供邮箱。')).toBeTruthy(),
    );
    expect(within(openDlg).queryByRole('link', { name: '去配对' })).toBeNull();
  });

  it('copies address with 2s checkmark feedback, selects text when clipboard fails, and shares on mobile', async () => {
    const server = createFakePartnerMailboxServer({
      avibe: 'studio',
      registering: true,
      bots: MAILBOX_SCENE_FIXTURES.registering.bots,
    });
    apiFetchMock.mockImplementation(async (path, init) => (await server.handleRequest(path, init))!);

    renderMailbox({ bot: 'main' });
    await screen.findByText('helper@studio');
    expect(screen.getByText('正在登记')).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: '复制 helper@studio' }));
    await waitFor(() => expect(clipboardWriteStub).toHaveBeenCalledWith('helper@studio'));
    await screen.findByRole('button', { name: '已复制 helper@studio' });

    // When clipboard fails, select the address text so the user can copy manually.
    clipboardWriteStub.mockRejectedValueOnce(new Error('denied'));
    const selectSpy = vi.spyOn(window, 'getSelection');
    fireEvent.click(screen.getByRole('button', { name: '已复制 helper@studio' }));
    await screen.findByText('已选中地址，按复制即可。');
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

  it('closes the last mailbox with warning + sent_open count, transitions to closed state, and reopens it', async () => {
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

    fireEvent.click(within(dialog).getByRole('button', { name: '关掉' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    await screen.findByText('邮箱已经关掉。收过的、寄过的信都还在，它照常能读。');

    // Reopen calls POST /api/mail/mailboxes/open with `{ bot }` (no name) and brings names back.
    fireEvent.click(screen.getByRole('button', { name: '重新开通' }));
    await screen.findByText('helper@studio');
  });

  it('re-reads on mail.mailboxes.updated and onConnected, and drops stale out-of-order reads', async () => {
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

    // Event arrives before slow initial GET finishes: triggers read #2 which resolves first.
    await act(async () => {
      activeEventHandlers[0].onMailboxesUpdated?.();
    });
    await screen.findByText('helper@studio');
    expect(getCount).toBe(2);

    // Stale read #1 resolves later with empty bots: must NOT overwrite the newer open mailbox.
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

    // Stream reconnect (`onConnected`) also triggers a catch-up re-read.
    await act(async () => {
      activeEventHandlers[0].onConnected?.();
    });
    await waitFor(() => expect(getCount).toBe(3));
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
    expect(screen.getByText('Writes from this')).toBeTruthy();
    expect(screen.getByText('Only friends can write to it.')).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Share address' })).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Close mailbox' })).toBeTruthy();
  });
});

describe('PartnerMailbox (Cut 2: multiple names, notes, writes-from, remove & restore)', () => {
  it('adds a second name with note via AddNameSheet without changing writes_from', async () => {
    const server = createFakePartnerMailboxServer({
      avibe: 'studio',
      bots: MAILBOX_SCENE_FIXTURES.firstOpened.bots,
    });
    apiFetchMock.mockImplementation(async (path, init) => (await server.handleRequest(path, init))!);

    renderMailbox({ bot: 'main' });
    await screen.findByText('helper@studio');

    fireEvent.click(screen.getByRole('button', { name: '加一个名字' }));
    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByText('给助手加一个名字')).toBeTruthy();

    const nameInput = within(dialog).getByLabelText('名字') as HTMLInputElement;
    const noteInput = within(dialog).getByLabelText('备注（可以不写）') as HTMLInputElement;
    const addBtn = within(dialog).getByRole('button', { name: '加上' }) as HTMLButtonElement;

    // Duplicate of own active name is flagged while typing.
    fireEvent.change(nameInput, { target: { value: 'helper' } });
    expect(within(dialog).getByRole('alert').textContent).toBe('这个名字助手在用。');
    expect(addBtn.disabled).toBe(true);

    fireEvent.change(nameInput, { target: { value: 'zhaopin' } });
    fireEvent.change(noteInput, { target: { value: '招聘页上用' } });
    expect(within(dialog).getByText('zhaopin@studio')).toBeTruthy();
    expect(addBtn.disabled).toBe(false);

    fireEvent.click(addBtn);
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    await screen.findByText('zhaopin@studio');
    expect(screen.getByText('招聘页上用')).toBeTruthy();
    // Original name still holds writes_from.
    expect(server.getSnapshot().bots[0].names.find((n) => n.name === 'helper')?.writes_from).toBe(true);
    expect(server.getSnapshot().bots[0].names.find((n) => n.name === 'zhaopin')?.writes_from).toBe(false);
  });

  it('edits note inline without late SSE updates overwriting the draft, switches writes_from, and enforces one-active-switch guard', async () => {
    const server = createFakePartnerMailboxServer({
      avibe: 'studio',
      bots: MAILBOX_SCENE_FIXTURES.multiNames.bots,
    });
    apiFetchMock.mockImplementation(async (path, init) => (await server.handleRequest(path, init))!);

    renderMailbox({ bot: 'product' });
    await screen.findByText('hiring@studio');

    fireEvent.click(screen.getByRole('button', { name: '管理地址 hiring@studio' }));
    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByText('hiring@studio')).toBeTruthy();
    expect(within(dialog).getByText('3 位好友写过这个地址')).toBeTruthy();
    expect(within(dialog).getByText('名字不能改。要换：加一个新的，再删掉旧的。')).toBeTruthy();

    // Start editing note, then simulate another device updating the server + firing SSE.
    fireEvent.click(within(dialog).getByRole('button', { name: '编辑备注' }));
    const noteInput = within(dialog).getByLabelText('备注') as HTMLInputElement;
    fireEvent.change(noteInput, { target: { value: '正在改的新备注' } });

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
      await Promise.resolve();
    });
    // The late background update must NOT overwrite what the owner is typing.
    expect(noteInput.value).toBe('正在改的新备注');

    fireEvent.click(within(dialog).getByRole('button', { name: '保存' }));
    await waitFor(() => expect(within(dialog).queryByRole('button', { name: '保存' })).toBeNull());
    expect(within(dialog).getByText('正在改的新备注')).toBeTruthy();

    // Toggle writes_from ON for `hiring`: switches primary to `hiring`.
    const writesSwitch = within(dialog).getByRole('switch', { name: '写信用这个' });
    expect(writesSwitch.getAttribute('aria-checked')).toBe('false');
    fireEvent.click(writesSwitch);
    await waitFor(() => expect(writesSwitch.getAttribute('aria-checked')).toBe('true'));

    // Trying to toggle writes_from OFF on the active primary shows the inline guard.
    fireEvent.click(writesSwitch);
    expect(within(dialog).getByText('总有一个开着：要先打开别的，才能关掉这个。')).toBeTruthy();
    expect(writesSwitch.getAttribute('aria-checked')).toBe('true');

    // Trying to delete while writes_from is ON asks to switch first.
    fireEvent.click(within(dialog).getByRole('button', { name: '删掉这个名字' }));
    expect(
      within(dialog).getByText('这是现在写信用的名字。请先在别的名字上打开「写信用这个」，再删掉它。'),
    ).toBeTruthy();
  });

  it('removes a non-primary name with waiting-count confirmation and restores a removed name via Bring back', async () => {
    const server = createFakePartnerMailboxServer({
      avibe: 'studio',
      bots: MAILBOX_SCENE_FIXTURES.multiNames.bots,
    });
    apiFetchMock.mockImplementation(async (path, init) => (await server.handleRequest(path, init))!);

    renderMailbox({ bot: 'product' });
    await screen.findByText('hiring@studio');
    // Pre-existing removed name row is shown with strikethrough + Restore button.
    expect(screen.getByText('old-desk@studio')).toBeTruthy();
    expect(screen.getByText('已删掉 · 30 天内只有它能拿回来')).toBeTruthy();

    // Remove `hiring` (waiting: 2).
    fireEvent.click(screen.getByRole('button', { name: '管理地址 hiring@studio' }));
    const dialog = await screen.findByRole('dialog');
    fireEvent.click(within(dialog).getByRole('button', { name: '删掉这个名字' }));
    expect(within(dialog).getByText('删掉 hiring@studio？')).toBeTruthy();
    expect(within(dialog).getByText(/还在路上的 2 封也会退回/)).toBeTruthy();

    fireEvent.click(within(dialog).getByRole('button', { name: '删掉' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());

    // Now both `hiring` and `old-desk` have Restore buttons; click Restore on `old-desk`.
    const restoreButtons = await screen.findAllByRole('button', { name: '拿回来' });
    expect(restoreButtons.length).toBe(2);
    fireEvent.click(restoreButtons[1]);
    await waitFor(() =>
      expect(screen.getByRole('button', { name: '管理地址 old-desk@studio' })).toBeTruthy(),
    );
  });

  it('hides delete action when only one active name exists and omits Who writes here when used is absent', async () => {
    const server = createFakePartnerMailboxServer({
      avibe: 'studio',
      bots: MAILBOX_SCENE_FIXTURES.registering.bots,
    });
    apiFetchMock.mockImplementation(async (path, init) => (await server.handleRequest(path, init))!);

    renderMailbox({ bot: 'main' });
    await screen.findByText('helper@studio');
    fireEvent.click(screen.getByRole('button', { name: '管理地址 helper@studio' }));

    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).queryByText('谁在用')).toBeNull();
    expect(within(dialog).queryByRole('button', { name: '删掉这个名字' })).toBeNull();
  });

  it('hides owner-only actions (add name, restore, manage, close) for non-owner viewers on an open mailbox', async () => {
    const server = createFakePartnerMailboxServer({
      avibe: 'studio',
      bots: MAILBOX_SCENE_FIXTURES.multiNames.bots,
    });
    apiFetchMock.mockImplementation(async (path, init) => (await server.handleRequest(path, init))!);

    renderMailbox({
      bot: 'product',
      capabilities: { ...DENIED_INSTANCE_CAPABILITIES, can_read_instance: true },
    });
    await screen.findByText('product@studio');
    expect(screen.getByRole('button', { name: '复制 product@studio' })).toBeTruthy();
    expect(screen.getByRole('button', { name: '分享地址' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: '加一个名字' })).toBeNull();
    expect(screen.queryByRole('button', { name: '拿回来' })).toBeNull();
    expect(screen.queryByRole('button', { name: '关掉邮箱' })).toBeNull();
    expect(screen.queryByRole('button', { name: '管理地址 product@studio' })).toBeNull();
  });
});
