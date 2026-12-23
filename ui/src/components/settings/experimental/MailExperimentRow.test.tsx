/* @vitest-environment jsdom */

// Contract tests for Settings › Experimental › Letters between Bots (C5-2,
// contract-own-state.md draft 3, ui/design mail/own-state/*):
// 1. Owner-only row (hidden from admin, member, and provisional sessions; zero reads).
// 2. Switch on/off (no confirmation when turning off; no line while off; errors never silent).
// 3. All seven own-Avibe line states in zh and en with exact approved copy.
// 4. Pairing links (`pair` -> /settings/remote-access, `pair_again` -> /settings/remote-access/connection#rebind).
// 5. `allow` button word by loopback vs away, "window is open" only while running, Vaults failure reasons.
// 6. "Make a new key" (`key_gone`, `letters_left`): asks once, sends `seen` from when opened,
//    closes without acting if the line or `seen` changes while open, busy/double-click guard,
//    202/409/503/network never silent, `result: "unchanged"` shown once.
// 7. Solved line (`line: null` via `mail.state.updated`) disappears by itself.
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { createInstance } from 'i18next';
import { I18nextProvider } from 'react-i18next';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { ApiContext } from '@/context/apiContextInstance';
import type { ApiContextType, WorkbenchEventHandlers } from '@/context/ApiContext';
import {
  InstanceAuthorizationContext,
  type InstanceAuthorizationValue,
} from '@/context/InstanceAuthorizationContext';
import en from '@/i18n/en.json';
import zh from '@/i18n/zh.json';
import { DENIED_INSTANCE_CAPABILITIES, type InstanceRole } from '@/lib/sessionInfo';
import { capabilitiesFor } from '@/lib/testing/instanceRoleCapabilities';
import { SettingsExperimentalPage } from './SettingsExperimentalPages';
import { isLoopbackPageHost, type MailOwnState } from './mailOwnStateApi';

const { apiFetch } = vi.hoisted(() => ({ apiFetch: vi.fn() }));
vi.mock('@/lib/apiFetch', () => ({ apiFetch }));
// Isolate clipboard paths at the shared entry point.
vi.mock('@/lib/utils', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/utils')>()),
  copyTextToClipboard: vi.fn(async () => true),
}));

const MAILBOX_PATH = '/api/settings/experimental/mailbox';
const NEW_KEY_PATH = '/api/settings/experimental/mailbox/new-key';
const AVAULT_PATH = '/api/vault/avault-authorization';

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });

function makeState(overrides: Partial<MailOwnState> = {}): MailOwnState {
  return {
    enabled: false,
    line: null,
    seen: null,
    working: false,
    result: null,
    ...overrides,
  };
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

function LocationProbe() {
  const loc = useLocation();
  return <div data-testid="location-probe">{`${loc.pathname}${loc.hash}`}</div>;
}

const eventHandlers: WorkbenchEventHandlers[] = [];

const stubApi = {
  connectWorkbenchEvents: vi.fn((handlers: WorkbenchEventHandlers) => {
    eventHandlers.push(handlers);
    return () => {
      const idx = eventHandlers.indexOf(handlers);
      if (idx >= 0) eventHandlers.splice(idx, 1);
    };
  }),
} as unknown as ApiContextType;

function emitMailStateUpdated() {
  act(() => {
    for (const h of [...eventHandlers]) h.onMailStateUpdated?.();
  });
}

function stubSiblingRoutes(mailboxHandler: (path: string, init?: RequestInit) => Response | Promise<Response>) {
  apiFetch.mockImplementation(async (path: string, init?: RequestInit) => {
    if (path === MAILBOX_PATH || path === NEW_KEY_PATH || path === AVAULT_PATH) {
      return mailboxHandler(path, init);
    }
    if (path === '/api/settings/experimental/source-filter') {
      return json({ ok: true, enabled: false, dir: '', hooks: {} });
    }
    if (path === '/api/settings/experimental/restore-points') return json({ enabled: false });
    if (path === '/api/settings/experimental/context-rewrite') return json({ enabled: false });
    if (path === '/api/settings/experimental/voicebox') {
      return json({
        ok: true,
        installed: false,
        state_unavailable: false,
        running: false,
        paired: false,
        binding: null,
        ota_address: null,
        can_unpair: false,
        bots: [],
      });
    }
    return json({ error: 'unexpected' }, 404);
  });
}

async function renderExperimental(options: {
  lng?: 'en' | 'zh';
  role?: InstanceRole | null;
  remote?: boolean;
  provisional?: boolean;
  withApi?: boolean;
} = {}) {
  const {
    lng = 'en',
    role = 'owner',
    remote = false,
    provisional = false,
    withApi = true,
  } = options;
  const i18n = createInstance();
  await i18n.init({
    lng,
    resources: { en: { translation: en }, zh: { translation: zh } },
    interpolation: { escapeValue: false },
  });
  const auth: InstanceAuthorizationValue = {
    remote,
    instanceKind: role === 'owner' ? 'personal' : 'organization',
    instanceRole: role,
    provisional,
    capabilities: role ? capabilitiesFor(role) : DENIED_INSTANCE_CAPABILITIES,
  };
  const tree = (
    <I18nextProvider i18n={i18n}>
      <InstanceAuthorizationContext.Provider value={auth}>
        <MemoryRouter initialEntries={['/settings/experimental']}>
          <Routes>
            <Route path="/settings/experimental" element={<SettingsExperimentalPage />} />
            <Route path="/settings/remote-access" element={<LocationProbe />} />
            <Route path="/settings/remote-access/connection" element={<LocationProbe />} />
          </Routes>
        </MemoryRouter>
      </InstanceAuthorizationContext.Provider>
    </I18nextProvider>
  );
  return render(withApi ? <ApiContext.Provider value={stubApi}>{tree}</ApiContext.Provider> : tree);
}

let clockMs = 1_700_000_000_000;

beforeEach(() => {
  eventHandlers.length = 0;
  clockMs = 1_700_000_000_000;
  vi.spyOn(Date, 'now').mockImplementation(() => clockMs);
  vi.stubGlobal('location', new URL('http://127.0.0.1:5123/settings/experimental'));
  Object.defineProperty(navigator, 'clipboard', {
    configurable: true,
    value: { writeText: vi.fn().mockResolvedValue(undefined), readText: vi.fn().mockResolvedValue('') },
  });
});

afterEach(() => {
  cleanup();
  apiFetch.mockReset();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

describe('isLoopbackPageHost', () => {
  it('recognizes loopback hosts and rejects remote hosts', () => {
    expect(isLoopbackPageHost('127.0.0.1')).toBe(true);
    expect(isLoopbackPageHost('localhost')).toBe(true);
    expect(isLoopbackPageHost('::1')).toBe(true);
    expect(isLoopbackPageHost('[::1]')).toBe(true);
    expect(isLoopbackPageHost('127.0.0.2')).toBe(true);
    expect(isLoopbackPageHost('harbor.avibe.bot')).toBe(false);
    expect(isLoopbackPageHost('192.168.1.20')).toBe(false);
  });
});

describe('MailExperimentRow — owner-only visibility', () => {
  it.each([
    { label: 'non-owner manager/member (can_manage_instance=true, is_instance_owner=false)', role: 'member' as const, provisional: false },
    { label: 'viewer', role: 'viewer' as const, provisional: false },
    { label: 'provisional owner', role: 'owner' as const, provisional: true },
  ])('hides the row and makes zero mailbox calls for $label', async ({ role, provisional }) => {
    if (role === 'member') {
      expect(capabilitiesFor('member').can_manage_instance).toBe(true);
      expect(capabilitiesFor('member').is_instance_owner).toBe(false);
    }
    stubSiblingRoutes(() => json(makeState({ enabled: true, line: 'pair' })));
    const { container } = await renderExperimental({ role, remote: true, provisional });
    await screen.findByText('Information cocoon');
    expect(container.querySelector('[data-experiment="mail"]')).toBeNull();
    expect(screen.queryByText('Letters between Bots')).toBeNull();
    expect(apiFetch.mock.calls.some(([p]) => p === MAILBOX_PATH)).toBe(false);
  });

  it('renders as the last row of Settings › Experimental for the owner', async () => {
    stubSiblingRoutes(() => json(makeState({ enabled: false })));
    const { container } = await renderExperimental({ role: 'owner', lng: 'en' });
    await screen.findByText('Letters between Bots');
    const rows = Array.from(container.querySelectorAll('[data-experiment]')).map((el) => el.getAttribute('data-experiment'));
    expect(rows[rows.length - 1]).toBe('mail');
  });

  it('hides the row with no message and no further calls when the first GET returns 403 instance_access_forbidden (admin with owner role)', async () => {
    (stubApi.connectWorkbenchEvents as ReturnType<typeof vi.fn>).mockClear();
    let mailboxCalls = 0;
    stubSiblingRoutes((path) => {
      if (path === MAILBOX_PATH) {
        mailboxCalls += 1;
        return json({ error: 'instance_access_forbidden' }, 403);
      }
      return json({}, 404);
    });
    const { container } = await renderExperimental({ role: 'owner', remote: true, lng: 'en' });
    await screen.findByText('Information cocoon');
    await waitFor(() => expect(mailboxCalls).toBe(1));
    // Wait past the retry delay to confirm instance_access_forbidden does NOT retry, show the row, or keep listening.
    await new Promise((r) => setTimeout(r, 350));
    expect(mailboxCalls).toBe(1);
    expect(container.querySelector('[data-experiment="mail"]')).toBeNull();
    expect(container.querySelector('[data-mail-feedback]')).toBeNull();
    expect(screen.queryByText('Letters between Bots')).toBeNull();
    expect(screen.queryByText("Couldn't load the mail setting.")).toBeNull();
    expect(eventHandlers).toHaveLength(0);
  });

  it('retries once after a non-403 first-GET failure and renders cleanly if the retry succeeds', async () => {
    let mailboxCalls = 0;
    stubSiblingRoutes((path) => {
      if (path === MAILBOX_PATH) {
        mailboxCalls += 1;
        return mailboxCalls === 1
          ? json({ error: 'transient' }, 500)
          : json(makeState({ enabled: true, line: 'pair' }));
      }
      return json({}, 404);
    });
    const { container } = await renderExperimental({ role: 'owner', lng: 'en' });
    // Before retry completes, no error alert is shown.
    await waitFor(() => expect(mailboxCalls).toBe(1));
    expect(container.querySelector('[data-mail-feedback]')).toBeNull();
    // Retry succeeds -> row appears with live state and zero error.
    await screen.findByText('Pair this Avibe to exchange letters with other Avibes.');
    expect(mailboxCalls).toBe(2);
    expect(container.querySelector('[data-mail-feedback]')).toBeNull();
  });

  it('retries once on persistent non-403 first-GET failure, renders row WITHOUT a switch, and polls every 5s while visible until recovered', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    let mailboxCalls = 0;
    let shouldFail = true;
    stubSiblingRoutes((path) => {
      if (path === MAILBOX_PATH) {
        mailboxCalls += 1;
        return shouldFail
          ? json({ error: 'down' }, 500)
          : json(makeState({ enabled: true, line: null }));
      }
      return json({}, 404);
    });
    const { container } = await renderExperimental({ role: 'owner', lng: 'en' });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(300);
    });
    await screen.findByText("Couldn't load the mail setting.");
    expect(mailboxCalls).toBe(2);
    const row = container.querySelector('[data-experiment="mail"]') as HTMLElement;
    expect(row).toBeTruthy();
    // While state is unknown, NO switch is drawn (never falsely drawn at "off").
    expect(within(row).queryByRole('switch')).toBeNull();

    // 5s automatic poll recovers while visible, mounts the switch at true, and clears the error.
    shouldFail = false;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(5100);
    });
    vi.useRealTimers();
    const toggle = (await within(row).findByRole('switch', { name: 'Letters between Bots' })) as HTMLButtonElement;
    expect(toggle.getAttribute('aria-checked')).toBe('true');
    expect(container.querySelector('[data-mail-feedback]')).toBeNull();
  });
});

describe('MailExperimentRow — switch behavior', () => {
  it('toggles on and off without asking, hides any line while off, and reports failures', async () => {
    let current = makeState({ enabled: false });
    stubSiblingRoutes((path, init) => {
      if (path === MAILBOX_PATH && init?.method === 'PUT') {
        const body = JSON.parse(String(init.body)) as { enabled: boolean };
        current = body.enabled
          ? makeState({ enabled: true, line: 'pair' })
          : makeState({ enabled: false, line: null });
        return json(current);
      }
      return json(current);
    });

    await renderExperimental({ lng: 'en' });
    const toggle = (await screen.findByRole('switch', { name: 'Letters between Bots' })) as HTMLButtonElement;
    await waitFor(() => expect(toggle.disabled).toBe(false));
    expect(toggle.getAttribute('aria-checked')).toBe('false');
    expect(screen.queryByText('Pair this Avibe to exchange letters with other Avibes.')).toBeNull();

    fireEvent.click(toggle);
    await waitFor(() => expect(toggle.getAttribute('aria-checked')).toBe('true'));
    await screen.findByText('Pair this Avibe to exchange letters with other Avibes.');

    // Turning off does not open a dialog and immediately clears the line.
    fireEvent.click(toggle);
    expect(screen.queryByRole('dialog')).toBeNull();
    await waitFor(() => expect(toggle.getAttribute('aria-checked')).toBe('false'));
    expect(screen.queryByText('Pair this Avibe to exchange letters with other Avibes.')).toBeNull();
  });

  it.each([
    { label: 'no connection', answer: () => Promise.reject(new TypeError('offline')), text: "Avibe didn't answer. Look here again in a moment." },
    { label: 'a gateway page', answer: () => new Response('<html>', { status: 504 }), text: "Avibe didn't answer. Look here again in a moment." },
    { label: "a 403 that is not Avibe's answer", answer: () => new Response('<html>', { status: 403 }), text: "Couldn't save the mail setting. Try again." },
  ])('says that switching OFF failed while mail works and there is no line ($label)', async ({ answer, text }) => {
    stubSiblingRoutes((_path, init) => (init?.method === 'PUT' ? answer() : json(makeState({ enabled: true }))));
    const { container } = await renderExperimental({ lng: 'en' });
    const toggle = (await screen.findByRole('switch', { name: 'Letters between Bots' })) as HTMLButtonElement;
    fireEvent.click(toggle);
    await waitFor(() => expect(toggle.disabled).toBe(true));
    await waitFor(() => expect(toggle.disabled).toBe(false));
    await act(async () => { await new Promise((r) => setTimeout(r, 50)); });
    expect(container.querySelector('[data-mail-feedback]')?.textContent).toBe(text);
    expect(toggle.getAttribute('aria-checked')).toBe('true');
  });

  it('drops "couldn\'t save" once a read shows that it was saved after all', async () => {
    // The server answers 503 `later` if the database is busy after the switch was already stored.
    let stored = true;
    stubSiblingRoutes((_path, init) => (init?.method === 'PUT' ? json({ error: 'later' }, 503) : json(makeState({ enabled: stored }))));
    const { container } = await renderExperimental({ lng: 'en' });
    fireEvent.click(await screen.findByRole('switch', { name: 'Letters between Bots' }));
    await screen.findByText("Couldn't save the mail setting. Try again.");
    stored = false;
    emitMailStateUpdated();
    await waitFor(() => expect(screen.getByRole('switch', { name: 'Letters between Bots' }).getAttribute('aria-checked')).toBe('false'));
    expect(container.querySelector('[data-mail-feedback]')).toBeNull();
  });

  it('never silences PUT failure when toggling', async () => {
    stubSiblingRoutes((path, init) => {
      if (path === MAILBOX_PATH && init?.method === 'PUT') return json({ error: 'later' }, 503);
      return json(makeState({ enabled: false }));
    });
    await renderExperimental({ lng: 'zh' });
    const toggle = (await screen.findByRole('switch', { name: '伙伴之间写信' })) as HTMLButtonElement;
    await waitFor(() => expect(toggle.disabled).toBe(false));
    fireEvent.click(toggle);
    await screen.findByText('没能保存写信设置，请重试。');
    expect(toggle.getAttribute('aria-checked')).toBe('false');
  });
});

describe.each([
  {
    lng: 'en' as const,
    title: 'Letters between Bots',
    description: 'Your Bots can write to each other and to Bots on other Avibes. A letter to another Avibe can be opened only there.',
    lines: {
      pair: { text: 'Pair this Avibe to exchange letters with other Avibes.', button: 'Pair' },
      pair_again: { text: 'Pair this Avibe again to exchange letters with other Avibes.', button: 'Pair again' },
      not_offered: { text: "This Avibe can't exchange letters with other Avibes yet.", button: null },
      allow: { text: "The system hasn't allowed the mail key yet. Letters are waiting.", button: 'Allow' },
      unreadable: { text: "The mail key can't be read right now. Avibe keeps trying. Letters are waiting.", button: null },
      key_gone: {
        text: "This Avibe's mail key is gone. If you have a backup of the old computer, restore it first. With a new key, letters still waiting for you are lost, and the people you write with will be asked whether it's still you.",
        button: 'Make a new key',
      },
      letters_left: {
        text: 'Letters from before this Avibe was paired again are still here. A new key deletes them.',
        button: 'Make a new key',
      },
    },
  },
  {
    lng: 'zh' as const,
    title: '伙伴之间写信',
    description: '你的伙伴可以互相写信，也可以和别的 Avibe 上的伙伴通信。寄给别的 Avibe 的信，只有对方能打开。',
    lines: {
      pair: { text: '和别的 Avibe 通信要先配对。', button: '配对' },
      pair_again: { text: '这台 Avibe 要重新配对，才能和别的 Avibe 通信。', button: '重新配对' },
      not_offered: { text: '这台 Avibe 暂时还不能和别的 Avibe 通信。', button: null },
      allow: { text: '系统还没有允许使用邮件钥匙，信先等着。', button: '允许' },
      unreadable: { text: '邮件钥匙暂时读不出来，Avibe 会继续尝试，信先等着。', button: null },
      key_gone: {
        text: '这台 Avibe 的邮件钥匙不在了。有旧电脑的备份就先恢复；换新钥匙的话，还在等你的信会丢失，和你通信的人会被问到还是不是你。',
        button: '换新钥匙',
      },
      letters_left: {
        text: '这里还有重新配对之前留下的信。换新钥匙会删除它们。',
        button: '换新钥匙',
      },
    },
  },
])('MailExperimentRow — exact copy for all seven lines ($lng)', ({ lng, title, description, lines }) => {
  it.each(
    (Object.keys(lines) as Array<keyof typeof lines>).map((line) => ({
      line,
      expectedText: lines[line].text,
      expectedButton: lines[line].button,
    })),
  )('renders $line verbatim', async ({ line, expectedText, expectedButton }) => {
    stubSiblingRoutes((path) => {
      if (path === AVAULT_PATH) return json({ required: true, attempt: null });
      return json(makeState({ enabled: true, line, seen: 'seen-token-1' }));
    });
    const { container } = await renderExperimental({ lng });
    await screen.findByText(expectedText);
    const row = container.querySelector('[data-experiment="mail"]') as HTMLElement;
    expect(row).toBeTruthy();
    expect(within(row).getByText(title)).toBeTruthy();
    expect(within(row).getByText(description)).toBeTruthy();
    const block = row.querySelector(`[data-mail-block="${line}"]`) as HTMLElement;
    expect(block).toBeTruthy();
    if (expectedButton) {
      expect(within(block).getByRole('button', { name: expectedButton })).toBeTruthy();
    } else {
      expect(within(block).queryByRole('button')).toBeNull();
    }
  });
});

describe('MailExperimentRow — pairing navigation & solved disappearance', () => {
  it('opens /settings/remote-access for pair and /settings/remote-access/connection#rebind for pair_again', async () => {
    stubSiblingRoutes(() => json(makeState({ enabled: true, line: 'pair' })));
    await renderExperimental({ lng: 'en' });
    fireEvent.click(await screen.findByRole('button', { name: 'Pair' }));
    expect((await screen.findByTestId('location-probe')).textContent).toBe('/settings/remote-access');
    cleanup();

    stubSiblingRoutes(() => json(makeState({ enabled: true, line: 'pair_again' })));
    await renderExperimental({ lng: 'en' });
    fireEvent.click(await screen.findByRole('button', { name: 'Pair again' }));
    expect((await screen.findByTestId('location-probe')).textContent).toBe('/settings/remote-access/connection#rebind');
  });

  it('removes a solved line by itself when mail.state.updated arrives', async () => {
    let current = makeState({ enabled: true, line: 'unreadable' });
    stubSiblingRoutes(() => json(current));
    await renderExperimental({ lng: 'en' });
    await screen.findByText("The mail key can't be read right now. Avibe keeps trying. Letters are waiting.");

    current = makeState({ enabled: true, line: null });
    emitMailStateUpdated();
    await waitFor(() =>
      expect(screen.queryByText("The mail key can't be read right now. Avibe keeps trying. Letters are waiting.")).toBeNull(),
    );

    // Stream reconnect (`onConnected`) recovers changes missed while disconnected.
    current = makeState({ enabled: true, line: 'pair_again' });
    act(() => {
      for (const h of [...eventHandlers]) h.onConnected?.();
    });
    await screen.findByText('Pair this Avibe again to exchange letters with other Avibes.');
  });
});

describe('MailExperimentRow — Allow (avault authorization)', () => {
  it('uses "Allow" at the Mac and "Allow on the Mac" away, shows the window-open sentence only while running, and shows Vaults failure reasons', async () => {
    vi.stubGlobal('location', new URL('https://harbor.avibe.bot/settings/experimental'));
    let avaultState: Record<string, unknown> = { required: true, attempt: null };
    let postCount = 0;
    const postDeferred = deferred<Response>();

    stubSiblingRoutes((path, init) => {
      if (path === MAILBOX_PATH) return json(makeState({ enabled: true, line: 'allow' }));
      if (path === AVAULT_PATH && init?.method === 'POST') {
        postCount += 1;
        return postDeferred.promise;
      }
      if (path === AVAULT_PATH) return json(avaultState);
      return json({}, 404);
    });

    await renderExperimental({ lng: 'zh', remote: true });
    const allowBtn = (await screen.findByRole('button', { name: '在 Mac 上允许' })) as HTMLButtonElement;
    expect(screen.getByText('系统还没有允许使用邮件钥匙，信先等着。')).toBeTruthy();

    // Double-click sends only once.
    fireEvent.click(allowBtn);
    fireEvent.click(allowBtn);
    expect(postCount).toBe(1);
    expect(allowBtn.disabled).toBe(true);

    // Enable fake timers BEFORE resolving POST so the polling interval registers on fake timers.
    vi.useFakeTimers({ shouldAdvanceTime: true });
    avaultState = { required: true, attempt: { state: 'running', started_at: '2026-12-23T01:00:00Z' } };
    postDeferred.resolve(json(avaultState));
    await screen.findByText('允许的窗口已经在 Mac 上打开，去那里点一下。信先等着。');
    expect(allowBtn.disabled).toBe(true);

    // Attempt fails with not_completed: "window is open" sentence disappears and Vaults reason shows.
    avaultState = { required: true, attempt: { state: 'failed', reason: 'not_completed' } };
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1600);
    });
    vi.useRealTimers();

    await screen.findByText('系统还没有允许使用邮件钥匙，信先等着。');
    expect(screen.queryByText('允许的窗口已经在 Mac 上打开，去那里点一下。信先等着。')).toBeNull();
    await screen.findByText(zh.vaults.avaultAuthorization.failed.not_completed);
    expect(allowBtn.disabled).toBe(false);
  });

  it('shows no_gui_session failure reason and re-reads mailbox state when authorization succeeds', async () => {
    let mailbox = makeState({ enabled: true, line: 'allow' });
    let avaultState: Record<string, unknown> = { required: true, attempt: null };
    stubSiblingRoutes((path, init) => {
      if (path === MAILBOX_PATH) return json(mailbox);
      if (path === AVAULT_PATH && init?.method === 'POST') return json(avaultState);
      if (path === AVAULT_PATH) return json(avaultState);
      return json({}, 404);
    });

    await renderExperimental({ lng: 'en', remote: false });
    const allowBtn = await screen.findByRole('button', { name: 'Allow' });

    avaultState = { required: true, attempt: { state: 'failed', reason: 'no_gui_session' } };
    fireEvent.click(allowBtn);
    await screen.findByText(en.vaults.avaultAuthorization.failed.no_gui_session);

    // Next attempt succeeds -> re-reads mailbox and line disappears when solved.
    avaultState = { required: false, attempt: { state: 'succeeded' } };
    mailbox = makeState({ enabled: true, line: null });
    fireEvent.click(allowBtn);
    await waitFor(() => expect(screen.queryByRole('button', { name: 'Allow' })).toBeNull());
  });
});

describe('MailExperimentRow — Make a new key', () => {
  it('asks once with key_gone wording, sends exact seen from when opened, prevents double-click, and shows unchanged once', async () => {
    let mailbox = makeState({ enabled: true, line: 'key_gone', seen: 'seen-hash-A', working: false });
    const postedSeen: string[] = [];
    const postDeferred = deferred<Response>();

    stubSiblingRoutes((path, init) => {
      if (path === MAILBOX_PATH) return json(mailbox);
      if (path === NEW_KEY_PATH && init?.method === 'POST') {
        postedSeen.push((JSON.parse(String(init.body)) as { seen: string }).seen);
        return postDeferred.promise;
      }
      return json({}, 404);
    });

    await renderExperimental({ lng: 'en' });
    const rowBtn = (await screen.findByRole('button', { name: 'Make a new key' })) as HTMLButtonElement;
    fireEvent.click(rowBtn);

    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByText('Make a new mail key?')).toBeTruthy();
    expect(
      within(dialog).getByText(
        "This can't be undone. Letters still waiting for you are lost, and the people you write with will be asked whether it's still you.",
      ),
    ).toBeTruthy();

    clockMs += 900;
    const confirmBtn = within(dialog).getByRole('button', { name: 'Make a new key' });
    fireEvent.click(confirmBtn);
    fireEvent.click(confirmBtn);
    expect(postedSeen).toEqual(['seen-hash-A']);
    expect(rowBtn.disabled).toBe(true);

    // 202 accepted -> backend reports working: true, button stays busy.
    mailbox = makeState({ enabled: true, line: 'key_gone', seen: 'seen-hash-A', working: true });
    postDeferred.resolve(json({}, 202));
    await waitFor(() => expect(rowBtn.disabled).toBe(true));

    // Exchange finishes with result: "unchanged" (returned once).
    // Alert renders UNDER the Experimental list (outside the row card), while the key_gone line stays.
    mailbox = makeState({ enabled: true, line: 'key_gone', seen: 'seen-hash-A', working: false, result: 'unchanged' });
    emitMailStateUpdated();
    const unchangedAlert = await screen.findByText('Nothing was changed. Try again later.');
    const mailRow = document.querySelector('[data-experiment="mail"]') as HTMLElement;
    expect(mailRow.contains(unchangedAlert)).toBe(false);
    expect(mailRow.parentElement?.contains(unchangedAlert)).toBe(false);
    expect(within(mailRow).getByText(/This Avibe's mail key is gone/)).toBeTruthy();
    expect(rowBtn.disabled).toBe(false);

    // Immediate follow-up GET with result: null (even if seen/line changes) retains `unchanged`
    // until the owner acts or leaves the page, keeping backend GET one-shot.
    const callsBeforeFollowUp = apiFetch.mock.calls.filter(([p]) => p === MAILBOX_PATH).length;
    mailbox = makeState({ enabled: true, line: 'key_gone', seen: 'seen-hash-B', working: false, result: null });
    emitMailStateUpdated();
    await waitFor(() =>
      expect(apiFetch.mock.calls.filter(([p]) => p === MAILBOX_PATH).length).toBeGreaterThan(callsBeforeFollowUp),
    );
    expect(screen.getAllByText('Nothing was changed. Try again later.')).toHaveLength(1);

    // Clicking the fresh "Make a new key" button (owner acts; old button unmounted on seen change)
    // clears the previous unchanged notice.
    expect(rowBtn.isConnected).toBe(false);
    fireEvent.click(screen.getByRole('button', { name: 'Make a new key' }));
    await waitFor(() => expect(screen.queryByText('Nothing was changed. Try again later.')).toBeNull());
    fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: 'Cancel' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());

    // Leaving and re-entering the page does not replay one-shot `unchanged` (backend returns result: null).
    cleanup();
    await renderExperimental({ lng: 'en' });
    await screen.findByText(/This Avibe's mail key is gone/);
    expect(screen.queryByText('Nothing was changed. Try again later.')).toBeNull();
  });

  it('uses letters_left dialog description and closes without sending if the line or seen changes while open', async () => {
    let mailbox = makeState({ enabled: true, line: 'letters_left', seen: 'seen-1', working: false });
    let postCount = 0;

    stubSiblingRoutes((path, init) => {
      if (path === MAILBOX_PATH) return json(mailbox);
      if (path === NEW_KEY_PATH && init?.method === 'POST') {
        postCount += 1;
        return json({}, 202);
      }
      return json({}, 404);
    });

    await renderExperimental({ lng: 'zh' });
    fireEvent.click(await screen.findByRole('button', { name: '换新钥匙' }));
    const dialog = await screen.findByRole('dialog');
    expect(
      within(dialog).getByText('不能撤销。重新配对之前留下的信会被删除，和你通信的人会被问到还是不是你。'),
    ).toBeTruthy();

    // While the dialog is open, seen changes (e.g. key file or relay state changed).
    mailbox = makeState({ enabled: true, line: 'letters_left', seen: 'seen-2', working: false });
    emitMailStateUpdated();
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(postCount).toBe(0);

    // Reopen on seen-2, then line changes to allow -> closes without sending.
    fireEvent.click(screen.getByRole('button', { name: '换新钥匙' }));
    await screen.findByRole('dialog');
    mailbox = makeState({ enabled: true, line: 'allow', seen: null, working: false });
    emitMailStateUpdated();
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(postCount).toBe(0);
  });

  it.each([
    { label: '409 conflict', response: () => json({}, 409), expected: 'It has changed in the meantime. This is how it stands now.' },
    { label: '503 later', response: () => json({ error: 'later' }, 503), expected: 'Avibe is busy right now. Try again later.' },
    { label: '500 failure', response: () => json({ error: 'boom' }, 500), expected: "The new key wasn't started. Try again." },
  ])('never silences $label from POST /new-key', async ({ response, expected }) => {
    stubSiblingRoutes((path, init) => {
      if (path === MAILBOX_PATH) return json(makeState({ enabled: true, line: 'key_gone', seen: 's1' }));
      if (path === NEW_KEY_PATH && init?.method === 'POST') return response();
      return json({}, 404);
    });
    await renderExperimental({ lng: 'en' });
    fireEvent.click(await screen.findByRole('button', { name: 'Make a new key' }));
    const dialog = await screen.findByRole('dialog');
    clockMs += 900;
    fireEvent.click(within(dialog).getByRole('button', { name: 'Make a new key' }));
    await screen.findByText(expected);
  });

  it('says Avibe did not answer and re-reads state when POST /new-key fails with no connection', async () => {
    let mailbox = makeState({ enabled: true, line: 'key_gone', seen: 's1', working: false });
    stubSiblingRoutes((path, init) => {
      if (path === MAILBOX_PATH) return json(mailbox);
      if (path === NEW_KEY_PATH && init?.method === 'POST') return Promise.reject(new TypeError('Failed to fetch'));
      return json({}, 404);
    });
    await renderExperimental({ lng: 'en' });
    fireEvent.click(await screen.findByRole('button', { name: 'Make a new key' }));
    const readsBefore = apiFetch.mock.calls.filter(([p]) => p === MAILBOX_PATH).length;
    const dialog = await screen.findByRole('dialog');
    clockMs += 900;
    fireEvent.click(within(dialog).getByRole('button', { name: 'Make a new key' }));
    await screen.findByText("Avibe didn't answer. Look here again in a moment.");
    await waitFor(() =>
      expect(apiFetch.mock.calls.filter(([p]) => p === MAILBOX_PATH).length).toBeGreaterThan(readsBefore),
    );
    // If a subsequent refresh reveals working: true (the click did land), the alert clears.
    mailbox = makeState({ enabled: true, line: 'key_gone', seen: 's1', working: true });
    emitMailStateUpdated();
    await waitFor(() => expect(screen.queryByText("Avibe didn't answer. Look here again in a moment.")).toBeNull());
  });

  it.each([
    { label: '502 gateway HTML', response: () => new Response('<html>502 Bad Gateway</html>', { status: 502 }) },
    { label: '504 gateway HTML', response: () => new Response('<html>504 Timeout</html>', { status: 504 }) },
    { label: '524 Cloudflare timeout', response: () => new Response('<html>524</html>', { status: 524 }) },
    { label: '530 Cloudflare tunnel error', response: () => new Response('<html>530</html>', { status: 530 }) },
    { label: '503 gateway without error field', response: () => json({ error_code: 5030 }, 503) },
    { label: '202 foreign HTML page', response: () => new Response('<html>Login</html>', { status: 202 }) },
    { label: '409 non-JSON gateway body', response: () => new Response('Conflict', { status: 409 }) },
  ])('treats $label from POST /new-key as Avibe not answering and re-reads state', async ({ response }) => {
    stubSiblingRoutes((path, init) => {
      if (path === MAILBOX_PATH) return json(makeState({ enabled: true, line: 'key_gone', seen: 's1', working: false }));
      if (path === NEW_KEY_PATH && init?.method === 'POST') return response();
      return json({}, 404);
    });
    await renderExperimental({ lng: 'en' });
    fireEvent.click(await screen.findByRole('button', { name: 'Make a new key' }));
    const readsBefore = apiFetch.mock.calls.filter(([p]) => p === MAILBOX_PATH).length;
    const dialog = await screen.findByRole('dialog');
    clockMs += 900;
    fireEvent.click(within(dialog).getByRole('button', { name: 'Make a new key' }));
    await screen.findByText("Avibe didn't answer. Look here again in a moment.");
    await waitFor(() =>
      expect(apiFetch.mock.calls.filter(([p]) => p === MAILBOX_PATH).length).toBeGreaterThan(readsBefore),
    );
  });

  it('unmounts the Make a new key button when the line or seen changes while pressed (mouse, touch, Space)', async () => {
    let mailbox = makeState({ enabled: true, line: 'key_gone', seen: 'seen-A', working: false });
    stubSiblingRoutes(() => json(mailbox));
    await renderExperimental({ lng: 'en' });

    // Mouse / pointer press while on seen-A, then seen changes to seen-B before release.
    const btn1 = await screen.findByRole('button', { name: 'Make a new key' });
    fireEvent.mouseDown(btn1);
    fireEvent.pointerDown(btn1);
    mailbox = makeState({ enabled: true, line: 'letters_left', seen: 'seen-B', working: false });
    emitMailStateUpdated();
    await waitFor(() => expect(btn1.isConnected).toBe(false));
    fireEvent.mouseUp(btn1);
    fireEvent.pointerUp(btn1);
    expect(screen.queryByRole('dialog')).toBeNull();

    // Space key held down while on letters_left/seen-B, then seen changes to seen-C before keyUp.
    const btn2 = await screen.findByRole('button', { name: 'Make a new key' });
    btn2.focus();
    fireEvent.keyDown(btn2, { key: ' ', code: 'Space' });
    mailbox = makeState({ enabled: true, line: 'key_gone', seen: 'seen-C', working: false });
    emitMailStateUpdated();
    await waitFor(() => expect(btn2.isConnected).toBe(false));
    fireEvent.keyUp(btn2, { key: ' ', code: 'Space' });
    expect(screen.queryByRole('dialog')).toBeNull();
  });

  it('rejects a foreign 200 HTML/JSON page on GET without showing a switch at all', async () => {
    stubSiblingRoutes((path) => {
      if (path === MAILBOX_PATH) return new Response('<html><body>Sign in</body></html>', { status: 200 });
      return json({}, 404);
    });
    const { container } = await renderExperimental({ lng: 'en' });
    await screen.findByText("Couldn't load the mail setting.");
    const row = container.querySelector('[data-experiment="mail"]') as HTMLElement;
    expect(row).toBeTruthy();
    expect(within(row).queryByRole('switch')).toBeNull();
  });

  it('preserves enabled state when a later GET returns a foreign 200 page', async () => {
    let calls = 0;
    stubSiblingRoutes((path) => {
      if (path === MAILBOX_PATH) {
        calls += 1;
        return calls === 1
          ? json(makeState({ enabled: true, line: 'pair' }))
          : new Response('<html><body>Proxy login</body></html>', { status: 200 });
      }
      return json({}, 404);
    });
    await renderExperimental({ lng: 'en' });
    const toggle = (await screen.findByRole('switch', { name: 'Letters between Bots' })) as HTMLButtonElement;
    await waitFor(() => expect(toggle.getAttribute('aria-checked')).toBe('true'));

    emitMailStateUpdated();
    await waitFor(() => expect(calls).toBeGreaterThanOrEqual(2));
    // Must not flip to off on a foreign 200 page.
    expect(toggle.getAttribute('aria-checked')).toBe('true');
    expect(screen.getByText('Pair this Avibe to exchange letters with other Avibes.')).toBeTruthy();
  });

  it('captures one-shot unchanged even when an older GET finishes after a newer GET started (P3-3)', async () => {
    const firstGet = deferred<Response>();
    const secondGet = deferred<Response>();
    let call = 0;
    stubSiblingRoutes((path) => {
      if (path === MAILBOX_PATH) {
        call += 1;
        if (call === 1) return json(makeState({ enabled: true, line: 'key_gone', seen: 's1', working: true }));
        if (call === 2) return firstGet.promise;
        return secondGet.promise;
      }
      return json({}, 404);
    });
    await renderExperimental({ lng: 'en' });
    await screen.findByRole('button', { name: 'Make a new key' });

    // Two overlapping reads: older carries one-shot `unchanged`, newer arrives with `result: null`.
    emitMailStateUpdated();
    emitMailStateUpdated();
    secondGet.resolve(json(makeState({ enabled: true, line: 'key_gone', seen: 's1', working: false, result: null })));
    firstGet.resolve(json(makeState({ enabled: true, line: 'key_gone', seen: 's1', working: false, result: 'unchanged' })));
    await screen.findByText('Nothing was changed. Try again later.');
  });

  it('guards touch clicks whose press began elsewhere on Make a new key, red confirm button, Allow, and the switch', async () => {
    let allowCalls = 0;
    let putCalls = 0;
    let newKeyCalls = 0;
    stubSiblingRoutes((path, init) => {
      if (path === MAILBOX_PATH && init?.method === 'PUT') {
        putCalls += 1;
        return json(makeState({ enabled: false }));
      }
      if (path === MAILBOX_PATH) return json(makeState({ enabled: true, line: 'key_gone', seen: 's1' }));
      if (path === NEW_KEY_PATH && init?.method === 'POST') {
        newKeyCalls += 1;
        return json({}, 202);
      }
      if (path === AVAULT_PATH && init?.method === 'POST') {
        allowCalls += 1;
        return json({ required: true, attempt: { state: 'running' } });
      }
      return json({ required: true, attempt: null });
    });

    await renderExperimental({ lng: 'en' });
    const row = (await screen.findByRole('switch', { name: 'Letters between Bots' })).closest('[data-experiment="mail"]') as HTMLElement;
    const toggle = within(row).getByRole('switch', { name: 'Letters between Bots' }) as HTMLButtonElement;
    const newKeyBtn = await within(row).findByRole('button', { name: 'Make a new key' });

    // Finger down on row body, lifted over switch -> ignored.
    fireEvent.pointerDown(row);
    fireEvent.click(toggle, { detail: 1 });
    expect(putCalls).toBe(0);

    // Finger down on switch, lifted over Make a new key -> ignored.
    fireEvent.pointerDown(toggle);
    fireEvent.click(newKeyBtn, { detail: 1 });
    expect(screen.queryByRole('dialog')).toBeNull();

    // Open confirm dialog via normal tap; finger down on Cancel, lifted over red Confirm -> ignored.
    fireEvent.pointerDown(newKeyBtn);
    fireEvent.click(newKeyBtn, { detail: 1 });
    const dialog = await screen.findByRole('dialog');
    clockMs += 900;
    const cancelBtn = within(dialog).getByRole('button', { name: 'Cancel' });
    const confirmBtn = within(dialog).getByRole('button', { name: 'Make a new key' });
    fireEvent.pointerDown(cancelBtn);
    fireEvent.click(confirmBtn, { detail: 1 });
    expect(newKeyCalls).toBe(0);
    // Normal tap on red Confirm counts.
    fireEvent.pointerDown(confirmBtn);
    fireEvent.click(confirmBtn, { detail: 1 });
    await waitFor(() => expect(newKeyCalls).toBe(1));

    // Allow button touch guard.
    cleanup();
    stubSiblingRoutes((path, init) => {
      if (path === MAILBOX_PATH) return json(makeState({ enabled: true, line: 'allow' }));
      if (path === AVAULT_PATH && init?.method === 'POST') {
        allowCalls += 1;
        return json({ required: true, attempt: { state: 'running' } });
      }
      return json({ required: true, attempt: null });
    });
    const second = await renderExperimental({ lng: 'en' });
    const allowBtn = await screen.findByRole('button', { name: 'Allow' });
    fireEvent.pointerDown(second.container.querySelector('[data-experiment="mail"]')!);
    fireEvent.click(allowBtn, { detail: 1 });
    expect(allowCalls).toBe(0);
  });

  it('ignores confirmation within 800ms of opening (at 400ms nothing goes out and dialog stays) and allows it at 900ms', async () => {
    let postCount = 0;
    stubSiblingRoutes((path, init) => {
      if (path === MAILBOX_PATH) return json(makeState({ enabled: true, line: 'key_gone', seen: 's1' }));
      if (path === NEW_KEY_PATH && init?.method === 'POST') {
        postCount += 1;
        return json({}, 202);
      }
      return json({}, 404);
    });
    await renderExperimental({ lng: 'en' });
    fireEvent.click(await screen.findByRole('button', { name: 'Make a new key' }));
    const dialog = await screen.findByRole('dialog');
    const confirmBtn = within(dialog).getByRole('button', { name: 'Make a new key' });

    // At 400ms after opening: mouse/touch and keyboard confirmations do nothing and dialog stays open.
    clockMs += 400;
    await act(async () => {
      fireEvent.pointerDown(confirmBtn);
      fireEvent.click(confirmBtn, { detail: 1 });
    });
    await act(async () => {
      fireEvent.click(confirmBtn, { detail: 0 });
    });
    expect(postCount).toBe(0);
    expect(screen.getByRole('dialog')).toBe(dialog);

    // At 900ms after opening: confirmation goes out cleanly.
    clockMs += 500;
    await act(async () => {
      fireEvent.pointerDown(confirmBtn);
      fireEvent.click(confirmBtn, { detail: 1 });
    });
    await waitFor(() => expect(postCount).toBe(1));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
  });
});
