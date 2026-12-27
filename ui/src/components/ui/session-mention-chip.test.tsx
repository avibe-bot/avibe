// @vitest-environment jsdom
import { createRef } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render } from '@testing-library/react';
import { MemoryRouter, useLocation } from 'react-router-dom';
import { I18nextProvider } from 'react-i18next';

import i18n from '@/i18n';
import type { WorkbenchMessage, WorkbenchSession } from '@/context/ApiContext';
import { BotsContext, type BotsState } from '@/context/BotsContext';
import { ToastProvider } from '@/context/ToastProvider';
import { WindowManagerProvider } from '@/context/WindowManagerProvider';
import { Transcript } from '@/components/workbench/ChatPage';
import { clearLiveSessionTitles, setLiveSessionTitle } from '@/lib/liveSessionTitles';
import type { MentionReference } from '@/lib/mentions';
import { AgentMentionChip } from './agent-mention-chip';
import { BotMentionChip } from './bot-mention-chip';
import { Markdown } from './markdown';

const LocationProbe = () => {
  const { pathname, search } = useLocation();
  return <output data-testid="location">{`${pathname}${search}`}</output>;
};

const mainBot = {
  handle: 'main',
  display_name: '奶酪包',
  avatar: { kind: 'mascot' as const },
  role: '',
  agent_name: 'main',
  session_id: 'ses_main',
  builtin: true,
  hide_details: true,
};

const productBot = {
  handle: 'product',
  display_name: '产品伙伴',
  avatar: null,
  role: '',
  agent_name: 'product',
  session_id: 'ses_product',
  builtin: false,
  hide_details: true,
};

const mockBotsState: BotsState = {
  enabled: true,
  canManage: false,
  bots: [mainBot, productBot],
  loaded: true,
  listed: true,
  mainBot,
  limit: null,
  atLimit: false,
  statusBySession: {},
  botForSession: (sessionId) => mockBotsState.bots.find((bot) => bot.session_id === sessionId),
  botForAgent: () => undefined,
  botForHandle: (handle) => mockBotsState.bots.find((bot) => bot.handle === handle),
  displayName: (bot) => bot.display_name || bot.handle,
  afterWrite: async () => undefined,
  holdOrder: () => () => undefined,
  setHideDetails: async () => false,
  openProfile: () => undefined,
  profileRequest: null,
  closeProfile: () => undefined,
};

afterEach(() => {
  cleanup();
  clearLiveSessionTitles();
  vi.unstubAllGlobals();
});

describe('Agent reply Session & Bot mentions in Markdown', () => {
  it('renders resolved bracketed and bare sessions as clickable chips, Bot mentions as Bot chips, and unresolved ids as exact plain text', () => {
    const references: MentionReference[] = [
      { kind: 'session', session_id: 'sesw34zgzgcvp', title: '登录跳转修复', openable: true },
      { kind: 'session', session_id: 'seslongtitle1', title: '一个非常非常长的后台会话标题用于验证芯片内的省略号截断效果', openable: true },
      { kind: 'bot', handle: 'product', display_name: '产品伙伴' },
      { kind: 'agent', name: 'vibey' },
    ];
    const content =
      '好，已经起了一个后台 @<agent:vibey>（[发版检查](#<sesw34zgzgcvp>)），并同步 #<seslongtitle1> 给 @<bot:product>。'
      + '不存在的 #<sesunknown123>、#sesunknown456 和 @<agent:ghost> 保持原样，代码里的 `vibe run #<sesw34zgzgcvp>` 也不动。';

    const { container } = render(
      <I18nextProvider i18n={i18n}>
        <MemoryRouter>
          <BotsContext.Provider value={mockBotsState}>
            <Markdown content={content} references={references} agentMentions />
          </BotsContext.Provider>
        </MemoryRouter>
      </I18nextProvider>,
    );

    const sessionLinks = Array.from(container.querySelectorAll('a[data-session-mention]'));
    expect(sessionLinks).toHaveLength(2);
    expect(sessionLinks[0].getAttribute('href')).toBe('/chat/sesw34zgzgcvp');
    expect(sessionLinks[0].textContent).toBe('#登录跳转修复');
    expect(sessionLinks[0].className).toContain('vr-mention-chip');
    expect(sessionLinks[0].className).toContain('align-middle');
    expect(sessionLinks[0].className).toContain('leading-tight');
    expect(sessionLinks[1].getAttribute('href')).toBe('/chat/seslongtitle1');
    expect(sessionLinks[1].textContent).toBe('#一个非常非常长的后台会话标题用于验证芯片内的省略号截断效果');
    expect(sessionLinks[1].querySelector('span')?.className).toContain('truncate');

    // All three mention chip kinds (Session, Bot, Agent) share the same inline
    // mention class contract so their alignment and height stay in lockstep.
    const mentionChips = Array.from(container.querySelectorAll('.vr-mention-chip'));
    expect(mentionChips).toHaveLength(4);
    for (const chip of mentionChips) {
      expect(chip.className).toContain('align-middle');
      expect(chip.className).toContain('leading-tight');
    }

    // Unresolved bracketed id must stay visible verbatim (never dropped as raw HTML).
    expect(container.textContent).toContain('#<sesunknown123>');
    expect(container.textContent).toContain('#sesunknown456');
    expect(container.querySelector('[data-session-mention="sesunknown123"]')).toBeNull();
    expect(container.querySelector('[data-session-mention="sesunknown456"]')).toBeNull();

    // Mixed inline code span stays literal.
    expect(container.querySelector('code')?.textContent).toBe('vibe run #<sesw34zgzgcvp>');

    // Bot and Agent mentions render as clickable chips matching Session chips;
    // unresolved @<agent:ghost> stays literal.
    const botLink = container.querySelector('a[data-bot-mention="product"]');
    expect(botLink).not.toBeNull();
    expect(botLink?.getAttribute('href')).toBe('/chat/ses_product');
    expect(botLink?.getAttribute('title')).toBe('产品伙伴');
    expect(botLink?.textContent).toContain('@产品伙伴');
    expect(botLink?.className).toContain('hover:bg-mint/20');
    expect(botLink?.className).toContain('focus-visible:ring-2');
    expect(botLink?.className).toContain('focus-visible:ring-ring');
    expect(botLink?.querySelector('.bot-avatar')?.getAttribute('aria-hidden')).toBe('true');

    const agentLink = container.querySelector('a[data-agent-mention="vibey"]');
    expect(agentLink).not.toBeNull();
    expect(agentLink?.getAttribute('href')).toBe('/agents?tab=definitions&agent=vibey');
    expect(agentLink?.getAttribute('title')).toBe('vibey');
    expect(agentLink?.textContent).toBe('@vibey');
    expect(agentLink?.className).toContain('hover:bg-mint/20');
    expect(agentLink?.className).toContain('focus-visible:ring-2');
    expect(agentLink?.className).toContain('focus-visible:ring-ring');

    expect(container.textContent).toContain('@<agent:ghost>');
  });

  it('renders whole-span backticked mentions as chips without code styling, keeps unknown ids like outside code, and leaves mixed spans and fenced blocks as code', () => {
    const references: MentionReference[] = [
      { kind: 'session', session_id: 'sesr9c7x737p6', title: '语音玻璃修复', openable: true },
      { kind: 'bot', handle: 'product', display_name: '产品伙伴' },
      { kind: 'agent', name: 'vibey' },
    ];
    const content = [
      '已派发 `#<sesr9c7x737p6>` 给 `@<agent:vibey>`，抄送 `@<bot:product>`。',
      '未知：`#<sesmissing99>`、`@<bot:missing>`、`@<agent:ghost>`。',
      '混合命令：`vibe agent run --session-id #<sesr9c7x737p6>` 与路径 `/chat/#<sesr9c7x737p6>`。',
      '',
      '```bash',
      '#<sesr9c7x737p6>',
      '`#<sesr9c7x737p6>`',
      '@<bot:product>',
      '@<agent:vibey>',
      '```',
    ].join('\n');

    const { container } = render(
      <I18nextProvider i18n={i18n}>
        <MemoryRouter>
          <BotsContext.Provider value={mockBotsState}>
            <Markdown content={content} references={references} agentMentions />
          </BotsContext.Provider>
        </MemoryRouter>
      </I18nextProvider>,
    );

    const sessionLink = container.querySelector('a[data-session-mention="sesr9c7x737p6"]');
    const botLink = container.querySelector('a[data-bot-mention="product"]');
    const agentLink = container.querySelector('a[data-agent-mention="vibey"]');
    expect(sessionLink?.getAttribute('href')).toBe('/chat/sesr9c7x737p6');
    expect(sessionLink?.textContent).toBe('#语音玻璃修复');
    expect(sessionLink?.closest('code')).toBeNull();
    expect(botLink?.getAttribute('href')).toBe('/chat/ses_product');
    expect(botLink?.textContent).toContain('@产品伙伴');
    expect(botLink?.closest('code')).toBeNull();
    expect(agentLink?.getAttribute('href')).toBe('/agents?tab=definitions&agent=vibey');
    expect(agentLink?.textContent).toBe('@vibey');
    expect(agentLink?.closest('code')).toBeNull();

    // Only the three top-level whole-span chips rendered; nothing inside mixed spans or the fence.
    expect(container.querySelectorAll('.vr-mention-chip')).toHaveLength(3);

    // Unknown ids inside whole-span backticks drop code styling and render as plain text, matching outside code.
    expect(container.textContent).toContain('#<sesmissing99>');
    expect(container.textContent).toContain('@<bot:missing>');
    expect(container.textContent).toContain('@<agent:ghost>');
    const inlineCodes = Array.from(container.querySelectorAll('code'))
      .filter((el) => !el.closest('pre'))
      .map((el) => el.textContent);
    expect(inlineCodes).toEqual([
      'vibe agent run --session-id #<sesr9c7x737p6>',
      '/chat/#<sesr9c7x737p6>',
    ]);

    const fencedCode = container.querySelector('pre code')?.textContent ?? '';
    expect(fencedCode).toContain('#<sesr9c7x737p6>');
    expect(fencedCode).toContain('`#<sesr9c7x737p6>`');
    expect(fencedCode).toContain('@<bot:product>');
    expect(fencedCode).toContain('@<agent:vibey>');

    // Legacy composer messages also unwrap untyped `@<name>` whole-span backticks.
    const legacy = render(
      <I18nextProvider i18n={i18n}>
        <MemoryRouter>
          <Markdown
            content="Ask `@<claude>` and `@<missing>` or run `vibe @<claude>`."
            references={[{ kind: 'agent', name: 'claude', openable: true }]}
          />
        </MemoryRouter>
      </I18nextProvider>,
    );
    const legacyLink = legacy.container.querySelector('a[data-agent-mention="claude"]');
    expect(legacyLink?.getAttribute('href')).toBe('/agents?tab=definitions&agent=claude');
    expect(legacyLink?.closest('code')).toBeNull();
    const legacyUnknown = legacy.container.querySelector('span[data-agent-mention="missing"]');
    expect(legacyUnknown?.textContent).toBe('@missing');
    expect(legacyUnknown?.closest('code')).toBeNull();
    expect(Array.from(legacy.container.querySelectorAll('code')).map((el) => el.textContent)).toEqual([
      'vibe @<claude>',
    ]);
    legacy.unmount();
  });

  it('shows localized untitled label for an existing untitled session and updates live on title change', () => {
    const references: MentionReference[] = [
      { kind: 'session', session_id: 'sesuntitled01', title: null, openable: true },
    ];
    const { container } = render(
      <I18nextProvider i18n={i18n}>
        <MemoryRouter>
          <Markdown content="Opened #<sesuntitled01>." references={references} agentMentions />
        </MemoryRouter>
      </I18nextProvider>,
    );

    const link = container.querySelector('a[data-session-mention="sesuntitled01"]');
    expect(link).not.toBeNull();
    // Never renders the bare id `sesuntitled01`.
    expect(link?.textContent).not.toContain('sesuntitled01');

    act(() => {
      setLiveSessionTitle('sesuntitled01', 'Live Renamed Session');
    });
    expect(link?.textContent).toBe('#Live Renamed Session');
  });

  it('does not let a Session title containing $<SECRET_NAME> or <https://...> inject cards or nested links', () => {
    const references: MentionReference[] = [
      { kind: 'session', session_id: 'sessecret001', title: 'Rotate $<API_KEY> <https://evil.test>', openable: true },
    ];
    const { container } = render(
      <I18nextProvider i18n={i18n}>
        <MemoryRouter>
          <Markdown content="See #<sessecret001>." references={references} agentMentions secretRequests readOnly />
        </MemoryRouter>
      </I18nextProvider>,
    );

    const link = container.querySelector('a[data-session-mention="sessecret001"]');
    expect(link).not.toBeNull();
    expect(link?.textContent).toBe('#Rotate $<API_KEY> <https://evil.test>');
    expect(container.querySelector('a[href="https://evil.test"]')).toBeNull();
    // Must not render any SecretRequestCard button/input for API_KEY.
    expect(container.querySelector('[data-secret-name]')).toBeNull();
    expect(container.querySelectorAll('button')).toHaveLength(0);
  });

  it('keeps Bot Session display name on null SSE title updates and restores server title on clearLiveSessionTitles', () => {
    const references: MentionReference[] = [
      { kind: 'session', session_id: 'ses_product', title: '产品伙伴', openable: true },
      { kind: 'session', session_id: 'sesw34zgzgcvp', title: 'Server Title', openable: true },
    ];
    const { container } = render(
      <I18nextProvider i18n={i18n}>
        <MemoryRouter>
          <Markdown content="Talk to #<ses_product> about #<sesw34zgzgcvp>." references={references} agentMentions />
        </MemoryRouter>
      </I18nextProvider>,
    );

    const botSessionLink = container.querySelector('a[data-session-mention="ses_product"]');
    const regularLink = container.querySelector('a[data-session-mention="sesw34zgzgcvp"]');
    expect(botSessionLink?.textContent).toBe('#产品伙伴');
    expect(regularLink?.textContent).toBe('#Server Title');

    act(() => {
      setLiveSessionTitle('ses_product', null);
      setLiveSessionTitle('sesw34zgzgcvp', 'Stale SSE Title');
    });
    expect(botSessionLink?.textContent).toBe('#产品伙伴');
    expect(regularLink?.textContent).toBe('#Stale SSE Title');

    // Clearing the live overlay (e.g. on SSE stream gap) falls back to the fresh prop title.
    act(() => {
      clearLiveSessionTitles();
    });
    expect(regularLink?.textContent).toBe('#Server Title');
  });

  it('renders nested 4-space bullet mentions as chips and preserves bracketed markers inside outer link labels', () => {
    const references: MentionReference[] = [
      { kind: 'session', session_id: 'sesw34zgzgcvp', title: 'Auth Fix', openable: true },
    ];
    const content =
      '- parent\n'
      + '    - child sees #<sesw34zgzgcvp> and #<sesmissing99>\n\n'
      + 'Read [notes for #<sesw34zgzgcvp>](https://example.com).';
    const { container } = render(
      <I18nextProvider i18n={i18n}>
        <MemoryRouter>
          <Markdown content={content} references={references} agentMentions />
        </MemoryRouter>
      </I18nextProvider>,
    );

    const chip = container.querySelector('a[data-session-mention="sesw34zgzgcvp"]');
    expect(chip?.textContent).toBe('#Auth Fix');
    expect(container.textContent).toContain('#<sesmissing99>');
    const outerLink = container.querySelector('a[href="https://example.com"]');
    expect(outerLink?.textContent).toBe('notes for #<sesw34zgzgcvp>');
  });

  it('renders non-interactive spans for Session, Bot, and Agent chips when interactive={false}', () => {
    const references: MentionReference[] = [
      { kind: 'session', session_id: 'sesw34zgzgcvp', title: 'Auth Fix', openable: true },
      { kind: 'bot', handle: 'product', display_name: '产品伙伴' },
      { kind: 'agent', name: 'vibey', openable: true },
    ];
    const { container } = render(
      <I18nextProvider i18n={i18n}>
        <MemoryRouter>
          <BotsContext.Provider value={mockBotsState}>
            <Markdown
              content="See #<sesw34zgzgcvp>, @<bot:product>, and @<agent:vibey>."
              references={references}
              agentMentions
              interactive={false}
            />
          </BotsContext.Provider>
        </MemoryRouter>
      </I18nextProvider>,
    );

    expect(container.querySelector('a[data-session-mention]')).toBeNull();
    expect(container.querySelector('a[data-bot-mention]')).toBeNull();
    expect(container.querySelector('a[data-agent-mention]')).toBeNull();

    const sessionSpan = container.querySelector('span[data-session-mention="sesw34zgzgcvp"]');
    const botSpan = container.querySelector('span[data-bot-mention="product"]');
    const agentSpan = container.querySelector('span[data-agent-mention="vibey"]');
    expect(sessionSpan?.textContent).toBe('#Auth Fix');
    expect(botSpan?.textContent).toContain('@产品伙伴');
    expect(botSpan?.querySelector('.bot-avatar')).not.toBeNull();
    expect(botSpan?.className).not.toContain('cursor-pointer');
    expect(botSpan?.className).not.toContain('hover:bg-mint/20');
    expect(agentSpan?.textContent).toBe('@vibey');
    expect(agentSpan?.className).not.toContain('cursor-pointer');
    expect(agentSpan?.className).not.toContain('hover:bg-mint/20');
  });

  it('opens a live Bot chip on its Bot conversation route and keeps a missing Bot as a plain chip', () => {
    const references: MentionReference[] = [
      { kind: 'bot', handle: 'main', display_name: '奶酪包' },
      { kind: 'bot', handle: 'gone', display_name: '前任助理' },
    ];
    const { container, getByTestId } = render(
      <I18nextProvider i18n={i18n}>
        <MemoryRouter initialEntries={['/chat/ses_other']}>
          <BotsContext.Provider value={mockBotsState}>
            <LocationProbe />
            <Markdown content="同步给 @<bot:main> 与 @<bot:gone>。" references={references} />
          </BotsContext.Provider>
        </MemoryRouter>
      </I18nextProvider>,
    );

    const liveBotLink = container.querySelector('a[data-bot-mention="main"]') as HTMLAnchorElement | null;
    expect(liveBotLink).not.toBeNull();
    expect(liveBotLink?.getAttribute('href')).toBe('/chat/ses_main');
    expect(liveBotLink?.textContent).toContain('@奶酪包');

    fireEvent.click(liveBotLink!);
    expect(getByTestId('location').textContent).toBe('/chat/ses_main');

    expect(container.querySelector('a[data-bot-mention="gone"]')).toBeNull();
    const missingBotSpan = container.querySelector('span[data-bot-mention="gone"]');
    expect(missingBotSpan?.textContent).toBe('@前任助理');
    expect(missingBotSpan?.className).not.toContain('cursor-pointer');
    expect(missingBotSpan?.className).not.toContain('hover:bg-mint/20');
    expect(missingBotSpan?.className).not.toContain('focus-visible:ring-2');
  });

  it('renders BotMentionChip as a plain chip off the Owner surface and as an <a> outside a router', () => {
    const outsideOwner = render(
      <I18nextProvider i18n={i18n}>
        <BotMentionChip handle="main" fallback="@奶酪包" />
      </I18nextProvider>,
    );
    expect(outsideOwner.container.querySelector('a')).toBeNull();
    expect(outsideOwner.container.querySelector('span[data-bot-mention="main"]')?.textContent).toBe('@奶酪包');
    outsideOwner.unmount();

    const outsideRouter = render(
      <I18nextProvider i18n={i18n}>
        <BotsContext.Provider value={mockBotsState}>
          <BotMentionChip handle="main" fallback="@奶酪包" />
        </BotsContext.Provider>
      </I18nextProvider>,
    );
    const anchor = outsideRouter.container.querySelector('a[data-bot-mention="main"]');
    expect(anchor?.getAttribute('href')).toBe('/chat/ses_main');
    outsideRouter.unmount();

    const unavailableMain = render(
      <I18nextProvider i18n={i18n}>
        <BotsContext.Provider value={{ ...mockBotsState, mainBotUnavailable: 'main_session_invalid' }}>
          <BotMentionChip handle="main" fallback="@奶酪包" />
        </BotsContext.Provider>
      </I18nextProvider>,
    );
    expect(unavailableMain.container.querySelector('a')).toBeNull();
    expect(unavailableMain.container.querySelector('span[data-bot-mention="main"]')).toBeTruthy();
    unavailableMain.unmount();
  });

  it('opens an existing Agent chip on the Agents page and keeps a deleted or non-interactive Agent chip plain', () => {
    const references: MentionReference[] = [
      { kind: 'agent', name: 'my helper', openable: true },
      { kind: 'agent', name: 'deleted-agent', openable: false },
    ];
    const { container, getByTestId } = render(
      <I18nextProvider i18n={i18n}>
        <MemoryRouter initialEntries={['/chat/ses_other']}>
          <LocationProbe />
          <Markdown
            content="Run @<agent:my helper> instead of @<agent:deleted-agent>."
            references={references}
          />
          <AgentMentionChip name="vibey" interactive={false} />
        </MemoryRouter>
      </I18nextProvider>,
    );

    const liveAgentLink = container.querySelector('a[data-agent-mention="my helper"]') as HTMLAnchorElement | null;
    expect(liveAgentLink).not.toBeNull();
    expect(liveAgentLink?.getAttribute('href')).toBe('/agents?tab=definitions&agent=my%20helper');
    fireEvent.click(liveAgentLink!);
    expect(getByTestId('location').textContent).toBe('/agents?tab=definitions&agent=my%20helper');

    expect(container.querySelector('a[data-agent-mention="deleted-agent"]')).toBeNull();
    const deletedSpan = container.querySelector('span[data-agent-mention="deleted-agent"]');
    expect(deletedSpan?.textContent).toBe('@deleted-agent');
    expect(deletedSpan?.className).not.toContain('cursor-pointer');
    expect(deletedSpan?.className).not.toContain('hover:bg-mint/20');

    expect(container.querySelector('a[data-agent-mention="vibey"]')).toBeNull();
    expect(container.querySelector('span[data-agent-mention="vibey"]')?.textContent).toBe('@vibey');
  });

  it('renders Harness bubble header, collapsed preview, and expanded body with Session & Bot chips and without SecretRequestCard', () => {
    if (typeof globalThis.ResizeObserver === 'undefined') {
      vi.stubGlobal('ResizeObserver', class {
        observe() {}
        unobserve() {}
        disconnect() {}
      });
    }
    const mockSession = {
      id: 'sesmain00001',
      scope_id: 'avibe::project::p1',
      project_id: 'p1',
      title: 'Main Chat',
      agent_id: 'agt-1',
      agent_name: 'claude',
      agent_backend: 'claude_code',
      agent_variant: null,
      model: null,
      reasoning_effort: null,
      status: 'active',
      pinned: false,
      agent_status: 'idle',
      workdir: null,
      native_session_id: null,
      created_at: '2026-11-29T00:00:00Z',
      updated_at: '2026-11-29T00:00:00Z',
      last_active_at: '2026-11-29T00:00:00Z',
      metadata: {},
    } as WorkbenchSession;

    const harnessMsg = {
      id: 'msg_h1',
      scope_id: 'avibe::project::p1',
      session_id: 'sesmain00001',
      platform: 'avibe',
      author: 'harness',
      type: 'harness',
      source: 'harness',
      author_id: 'run_1',
      author_name: 'agent_run',
      native_message_id: 'agent_run:run_1',
      parent_native_message_id: null,
      source_session_id: 'ses_product',
      source_session_title: null,
      source_session_agent_name: 'product',
      text:
        '[Reply truncated; use `vibe data query` to read #<sesw34zgzgcvp>\'s transcript in full.] '
        + 'See #sesw34zgzgcvp, @<bot:product>, #<sesmissing99>, and $<API_KEY>.',
      content: {
        references: [
          { kind: 'session', session_id: 'sesw34zgzgcvp', title: '登录跳转修复', openable: true },
          { kind: 'bot', handle: 'product', display_name: '产品伙伴' },
        ],
      },
      metadata: {},
      created_at: '2026-11-29T00:00:00Z',
      updated_at: '2026-11-29T00:00:00Z',
      delivered_at: '2026-11-29T00:00:00Z',
      read_at: '2026-11-29T00:00:00Z',
    } as unknown as WorkbenchMessage;

    // Collapsed: header uses SessionMentionChip with Bot display name resolved
    // through the real Transcript -> MessageRow boundary (no bare id suffix)
    // and collapsed preview resolves mentions to plain-text titles.
    const followingTailRef = createRef<boolean>() as React.MutableRefObject<boolean>;
    followingTailRef.current = true;
    const { container } = render(
      <I18nextProvider i18n={i18n}>
        <ToastProvider>
          <MemoryRouter>
            <WindowManagerProvider>
              <BotsContext.Provider value={mockBotsState}>
                <Transcript
                messages={[harnessMsg]}
                session={mockSession}
                agentDisplayName={null}
                working={false}
                hasOlder={false}
                loadingOlder={false}
                onLoadOlder={async () => true}
                needsLatestReload={false}
                onReloadLatest={async () => true}
                jumpTarget={null}
                onJumpHandled={() => {}}
                highlightedId={null}
                messageFontSize={14}
                onQuickReply={() => {}}
                provisionRequestsByMessage={new Map()}
                onVaultRequestResolved={() => {}}
                onQuoteSelection={() => {}}
                onAskInNewSession={() => {}}
                readOnly={false}
                followingTailRef={followingTailRef}
                showHarnessMessages
              />
              </BotsContext.Provider>
            </WindowManagerProvider>
          </MemoryRouter>
        </ToastProvider>
      </I18nextProvider>,
    );
    const headerChip = container.querySelector('a[data-session-mention="ses_product"]');
    expect(headerChip?.getAttribute('href')).toBe('/chat/ses_product');
    expect(headerChip?.textContent).toBe('#产品伙伴');
    // Header row constrains width so long Session chips truncate inside the bubble column at 320px.
    const headerRow = headerChip?.closest('div');
    expect(headerRow?.className).toContain('max-w-full');
    expect(headerRow?.className).toContain('min-w-0');
    const toggleBtn = container.querySelector('button[aria-expanded="false"]') as HTMLButtonElement | null;
    expect(toggleBtn?.textContent).toContain('登录跳转修复');
    expect(toggleBtn?.textContent).toContain('@产品伙伴');
    expect(toggleBtn?.textContent).not.toContain('#<sesw34zgzgcvp>');

    // Expanded: click the real toggle button and verify clickable Session chips
    // (for both bracketed receipt pointer and bare #ses...), Bot chip, verbatim
    // unresolved id, and never a SecretRequestCard.
    fireEvent.click(toggleBtn!);
    const bodySessionChips = container.querySelectorAll('a[data-session-mention="sesw34zgzgcvp"]');
    expect(bodySessionChips).toHaveLength(2);
    expect(bodySessionChips[0].getAttribute('href')).toBe('/chat/sesw34zgzgcvp');
    expect(bodySessionChips[0].textContent).toBe('#登录跳转修复');
    const bodyBotChip = container.querySelector('a[data-bot-mention="product"]');
    expect(bodyBotChip?.getAttribute('href')).toBe('/chat/ses_product');
    expect(bodyBotChip?.textContent).toContain('@产品伙伴');
    expect(container.textContent).toContain('#<sesmissing99>');
    expect(container.querySelector('[data-secret-name]')).toBeNull();
  });

  it('renders user-bubble topic mentions (titled, untitled, ended, duplicate titles, old #<ses...>) with navigation and keeps stripped private #<top...> as literal plain text', () => {
    const references: MentionReference[] = [
      { kind: 'session', session_id: 'top2222222222', title: 'Deploy', openable: true },
      { kind: 'session', session_id: 'top3333333333', title: 'Deploy', openable: true },
      { kind: 'session', session_id: 'top4444444444', title: null, openable: true },
      { kind: 'session', session_id: 'top5555555555', title: 'Ended topic', openable: true },
      { kind: 'session', session_id: 'sesw34zgzgcvp', title: 'Legacy chat', openable: true },
    ];
    const content =
      'Compare #<top2222222222>, #<top3333333333>, #<top4444444444>, #<top5555555555>, '
      + '#<sesw34zgzgcvp>, #<toppr7vate222>, and [link #<toppr7vate222>](https://example.com).';

    const { container, getByTestId } = render(
      <I18nextProvider i18n={i18n}>
        <MemoryRouter initialEntries={['/chat/ses_main']}>
          <BotsContext.Provider value={mockBotsState}>
            <LocationProbe />
            <Markdown content={content} references={references} />
          </BotsContext.Provider>
        </MemoryRouter>
      </I18nextProvider>,
    );

    const links = Array.from(container.querySelectorAll('a[data-session-mention]'));
    expect(links.map((el) => [el.getAttribute('data-session-mention'), el.getAttribute('href'), el.textContent])).toEqual([
      ['top2222222222', '/chat/top2222222222', '#Deploy'],
      ['top3333333333', '/chat/top3333333333', '#Deploy'],
      ['top4444444444', '/chat/top4444444444', `#${i18n.t('workbench.untitledSession')}`],
      ['top5555555555', '/chat/top5555555555', '#Ended topic'],
      ['sesw34zgzgcvp', '/chat/sesw34zgzgcvp', '#Legacy chat'],
    ]);
    // Stripped private topic stays visible verbatim (never a chip, never dropped as HTML),
    // including inside an ordinary Markdown link label.
    expect(container.querySelector('[data-session-mention="toppr7vate222"]')).toBeNull();
    expect(container.textContent).toContain('#<toppr7vate222>');
    expect(container.querySelector('a[href="https://example.com"]')?.textContent).toBe('link #<toppr7vate222>');

    // Tapping a topic chip navigates to that exact topic.
    fireEvent.click(links[1]);
    expect(getByTestId('location').textContent).toBe('/chat/top3333333333');
  });

  it('keeps an unauthorized reader’s lone stripped #<top...> visible as plain text even when references is empty', () => {
    const { container } = render(
      <I18nextProvider i18n={i18n}>
        <MemoryRouter>
          <BotsContext.Provider value={mockBotsState}>
            <Markdown content="Look at #<toppr7vate222> please." references={[]} />
          </BotsContext.Provider>
        </MemoryRouter>
      </I18nextProvider>,
    );

    expect(container.querySelector('[data-session-mention]')).toBeNull();
    expect(container.textContent).toBe('Look at #<toppr7vate222> please.');
  });
});
