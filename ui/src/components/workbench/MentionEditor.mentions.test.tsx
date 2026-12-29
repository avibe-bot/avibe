/* @vitest-environment jsdom */

import { createRef } from 'react';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { I18nextProvider } from 'react-i18next';
import { afterEach, describe, expect, it, vi } from 'vitest';

vi.hoisted(() => {
  const zeroRect = () =>
    ({ x: 0, y: 0, width: 0, height: 0, top: 0, right: 0, bottom: 0, left: 0, toJSON: () => ({}) }) as DOMRect;
  Range.prototype.getBoundingClientRect = zeroRect;
  Range.prototype.getClientRects = () =>
    ({ length: 0, item: () => null, [Symbol.iterator]: [][Symbol.iterator] }) as unknown as DOMRectList;
  if (typeof globalThis.ResizeObserver === 'undefined') {
    globalThis.ResizeObserver = class ResizeObserver {
      observe() {}
      unobserve() {}
      disconnect() {}
    };
  }
  HTMLElement.prototype.scrollIntoView = () => {};
  Object.defineProperty(window, 'matchMedia', {
    configurable: true,
    value: vi.fn().mockReturnValue({ matches: false }),
  });
});

import { BotsContext, type BotsState } from '@/context/BotsContext';
import { InstanceAuthorizationContext } from '@/context/InstanceAuthorizationContext';
import i18n from '@/i18n';
import type { Bot } from '@/lib/bots';
import { DENIED_INSTANCE_CAPABILITIES } from '@/lib/sessionInfo';
import { MentionEditor, type MentionEditorHandle } from './MentionEditor';

const authValue = (topicList: boolean) => ({
  remote: false,
  instanceKind: null,
  instanceRole: 'owner' as const,
  capabilities: DENIED_INSTANCE_CAPABILITIES,
  topicList,
});

const botsValue = (bots: Bot[]): BotsState => ({
  enabled: true,
  canManage: true,
  bots,
  loaded: true,
  listed: true,
  mainBot: bots.find((b) => b.builtin) ?? null,
  limit: null,
  atLimit: false,
  statusBySession: {},
  botForSession: (sid) => bots.find((b) => b.session_id === sid),
  botForAgent: (name) => bots.find((b) => b.agent_name === name),
  botForHandle: (handle) => bots.find((b) => b.handle === handle),
  displayName: (bot) => bot.display_name || bot.handle,
  afterWrite: async () => undefined,
  holdOrder: () => () => undefined,
  setHideDetails: async () => false,
  openProfile: () => undefined,
  profileRequest: null,
  closeProfile: () => undefined,
});

afterEach(cleanup);

// The editor owns the marker a picked mention becomes (docs/plans/bots.md D3):
// a Bot's chip shows its display name while the text carries its frozen handle,
// and an Agent's marker names its kind, so the two never read alike.
describe('MentionEditor typed mentions', () => {
  it('serializes a Bot by handle and an Agent by name, each with its kind', async () => {
    const ref = createRef<MentionEditorHandle>();
    const onChange = vi.fn();
    render(
      <MentionEditor
        ref={ref}
        placeholder="Message"
        onChange={onChange}
        onSubmit={vi.fn()}
        onSearchAgents={async () => []}
        onSearchSessions={async () => []}
      />,
    );
    const editor = screen.getByLabelText('Message');
    await waitFor(() => expect(ref.current).not.toBeNull());

    act(() => {
      ref.current?.setText('Ask ');
      ref.current?.insertMention('@', '首席安全官', { kind: 'bot', handle: 'cso' });
    });
    await waitFor(() => expect(editor.querySelector('[data-beautiful-mention="@首席安全官"]')).not.toBeNull());
    act(() => {
      ref.current?.insertMention('@', 'reviewer', { kind: 'agent', agentId: 'agt-reviewer', backend: 'claude' });
    });

    await waitFor(() => {
      const [text, references] = onChange.mock.calls.at(-1)!;
      expect(text).toBe('Ask @<bot:cso> @<agent:reviewer> ');
      expect(references).toEqual([
        { kind: 'bot', handle: 'cso', display_name: '首席安全官' },
        { kind: 'agent', name: 'reviewer', agent_id: 'agt-reviewer', backend: 'claude' },
      ]);
    });
    // The chip reads as the Bot, not as its handle.
    expect(editor.textContent).toContain('@首席安全官');
    expect(editor.textContent).not.toContain('cso');
  });

  it('lists untitled topics and duplicate titles distinctly in # popup and serializes each to its own #<top...> marker', async () => {
    const ref = createRef<MentionEditorHandle>();
    const onChange = vi.fn();
    const untitledLabel = i18n.t('workbench.untitledSession');
    const onSearchSessions = vi.fn(async () => [
      { session_id: 'top2222222222', title: 'Deploy' },
      { session_id: 'top3333333333', title: 'Deploy' },
      { session_id: 'top4444444444', title: '' },
    ]);
    render(
      <InstanceAuthorizationContext.Provider value={authValue(true)}>
        <I18nextProvider i18n={i18n}>
          <MentionEditor
            ref={ref}
            placeholder="Message"
            onChange={onChange}
            onSubmit={vi.fn()}
            onSearchAgents={async () => []}
            onSearchSessions={onSearchSessions}
          />
        </I18nextProvider>
      </InstanceAuthorizationContext.Provider>,
    );
    const editor = screen.getByLabelText('Message');
    await waitFor(() => expect(ref.current).not.toBeNull());

    // Open # popup and pick the SECOND duplicate-title topic.
    act(() => {
      ref.current?.focus();
      fireEvent.focus(editor);
      ref.current?.setText('#');
    });
    const firstMenu = await waitFor(() => {
      const items = Array.from(document.querySelectorAll('[data-mention-picker] [role="menuitem"]'));
      expect(items).toHaveLength(3);
      return items;
    });
    expect(firstMenu.map((item) => item.textContent)).toEqual([
      'Deploy',
      'Deploy',
      untitledLabel,
    ]);
    act(() => {
      fireEvent.click(firstMenu[1]);
    });
    await waitFor(() => {
      const [text, references] = onChange.mock.calls.at(-1)!;
      expect(text).toBe('#<top3333333333> ');
      expect(references).toEqual([{ kind: 'session', session_id: 'top3333333333', title: 'Deploy' }]);
    });

    // Also insert the FIRST duplicate-title topic and the untitled topic: both stay distinct,
    // and the untitled topic keeps title: null on its sidecar reference.
    act(() => {
      ref.current?.insertMention('#', 'Deploy', { sessionId: 'top2222222222' });
      ref.current?.insertMention('#', untitledLabel, { sessionId: 'top4444444444', untitled: true });
    });
    await waitFor(() => {
      const [text, references] = onChange.mock.calls.at(-1)!;
      expect(text).toContain('#<top3333333333>');
      expect(text).toContain('#<top2222222222>');
      expect(text).toContain('#<top4444444444>');
      expect(references).toEqual([
        { kind: 'session', session_id: 'top3333333333', title: 'Deploy' },
        { kind: 'session', session_id: 'top2222222222', title: 'Deploy' },
        { kind: 'session', session_id: 'top4444444444', title: null },
      ]);
    });
  });

  it('keeps legacy id fallback for untitled chats when the topic list switch is off', async () => {
    const ref = createRef<MentionEditorHandle>();
    const onChange = vi.fn();
    render(
      <InstanceAuthorizationContext.Provider value={authValue(false)}>
        <I18nextProvider i18n={i18n}>
          <MentionEditor
            ref={ref}
            placeholder="Message"
            onChange={onChange}
            onSubmit={vi.fn()}
            onSearchAgents={async () => []}
            onSearchSessions={async () => [{ session_id: 'seslegacy0001', title: '' }]}
          />
        </I18nextProvider>
      </InstanceAuthorizationContext.Provider>,
    );
    const editor = screen.getByLabelText('Message');
    await waitFor(() => expect(ref.current).not.toBeNull());

    act(() => {
      ref.current?.focus();
      fireEvent.focus(editor);
      ref.current?.setText('#');
    });
    const item = await waitFor(() => {
      const items = Array.from(document.querySelectorAll('[data-mention-picker] [role="menuitem"]'));
      expect(items).toHaveLength(1);
      return items[0];
    });
    expect(item.textContent).toBe('#seslegacy0001');
    expect(item.querySelector('span.truncate')?.className).not.toContain('max-w-80');
    act(() => {
      fireEvent.click(item);
    });
    await waitFor(() => {
      const [text, references] = onChange.mock.calls.at(-1)!;
      expect(text).toBe('#<seslegacy0001> ');
      expect(references).toEqual([{ kind: 'session', session_id: 'seslegacy0001', title: 'seslegacy0001' }]);
    });
  });

  it('keeps the latest # search results when an earlier server search resolves afterwards', async () => {
    const ref = createRef<MentionEditorHandle>();
    let resolveFirst: ((rows: { session_id: string; title: string }[]) => void) | null = null;
    let resolveSecond: ((rows: { session_id: string; title: string }[]) => void) | null = null;
    const onSearchSessions = vi.fn(
      (query: string) =>
        new Promise<{ session_id: string; title: string }[]>((resolve) => {
          if (query === 'D') resolveFirst = resolve;
          else if (query === 'Dep') resolveSecond = resolve;
          else resolve([]);
        }),
    );
    render(
      <InstanceAuthorizationContext.Provider value={authValue(true)}>
        <I18nextProvider i18n={i18n}>
          <MentionEditor
            ref={ref}
            placeholder="Message"
            onChange={vi.fn()}
            onSubmit={vi.fn()}
            onSearchAgents={async () => []}
            onSearchSessions={onSearchSessions}
          />
        </I18nextProvider>
      </InstanceAuthorizationContext.Provider>,
    );
    const editor = screen.getByLabelText('Message');
    await waitFor(() => expect(ref.current).not.toBeNull());

    act(() => {
      ref.current?.focus();
      fireEvent.focus(editor);
      ref.current?.setText('#D');
    });
    await waitFor(() => expect(resolveFirst).toBeTypeOf('function'));

    act(() => {
      ref.current?.setText('#Dep');
    });
    await waitFor(() => expect(resolveSecond).toBeTypeOf('function'));

    await act(async () => {
      resolveSecond!([{ session_id: 'top3333333333', title: 'Deploy only' }]);
    });
    await waitFor(() => {
      const items = Array.from(document.querySelectorAll('[data-mention-picker] [role="menuitem"]'));
      expect(items.map((item) => item.textContent)).toEqual(['Deploy only']);
    });

    await act(async () => {
      resolveFirst!([{ session_id: 'top2222222222', title: 'Draft old' }]);
    });
    const items = Array.from(document.querySelectorAll('[data-mention-picker] [role="menuitem"]'));
    expect(items.map((item) => item.textContent)).toEqual(['Deploy only']);
  });

  it('draws TopicFace in # list rows for partners (with and without pictures) and ordinary chats while leaving chips unchanged', async () => {
    const ref = createRef<MentionEditorHandle>();
    const onChange = vi.fn();
    const bots: Bot[] = [
      {
        handle: 'photo_bot',
        display_name: 'Photo Partner',
        avatar: { kind: 'image', url: '/avatars/photo.png' },
        role: 'Photo role',
        agent_name: 'photo_bot',
        session_id: 'ses_photo_bot',
        builtin: false,
        hide_details: false,
      },
      {
        handle: 'plain_bot',
        display_name: 'Plain Partner',
        avatar: null,
        role: 'Plain role',
        agent_name: 'plain_bot',
        session_id: 'ses_plain_bot',
        builtin: false,
        hide_details: false,
      },
    ];
    const longTitle = 'A very long topic title that should stay on one truncated line inside the mention picker without squishing its face';
    render(
      <InstanceAuthorizationContext.Provider value={authValue(true)}>
        <BotsContext.Provider value={botsValue(bots)}>
          <I18nextProvider i18n={i18n}>
            <MentionEditor
              ref={ref}
              placeholder="Message"
              onChange={onChange}
              onSubmit={vi.fn()}
              onSearchAgents={async () => []}
              onSearchSessions={async () => [
                { session_id: 'top2222222222', title: 'With photo', partner: 'photo_bot', agent_backend: null },
                { session_id: 'top3333333333', title: longTitle, partner: 'plain_bot', agent_backend: null },
                { session_id: 'sesabc1234567', title: 'Ordinary chat', partner: null, agent_backend: 'claude' },
              ]}
            />
          </I18nextProvider>
        </BotsContext.Provider>
      </InstanceAuthorizationContext.Provider>,
    );
    const editor = screen.getByLabelText('Message');
    await waitFor(() => expect(ref.current).not.toBeNull());

    act(() => {
      ref.current?.focus();
      fireEvent.focus(editor);
      ref.current?.setText('#');
    });
    const items = await waitFor(() => {
      const found = Array.from(document.querySelectorAll('[data-mention-picker] [role="menuitem"]'));
      expect(found).toHaveLength(3);
      return found;
    });

    // No row begins with a literal `#` prefix or leaks custom item props onto `<li>`.
    for (const item of items) {
      expect(item.querySelector('span.shrink-0.text-muted')).toBeNull();
      expect(item.hasAttribute('partner')).toBe(false);
      expect(item.hasAttribute('agentBackend')).toBe(false);
      expect(item.hasAttribute('agentbackend')).toBe(false);
    }

    // 1. Partner topic with uploaded image: Partner avatar <img> at 18px.
    const photoImg = items[0].querySelector('img');
    expect(photoImg?.getAttribute('src')).toBe('/avatars/photo.png');
    expect(items[0].querySelector('span.truncate')?.textContent).toBe('With photo');

    // 2. Partner topic without a picture: initial disc (`bot-avatar-initial`) + single truncated title line capped to max-w-80.
    const initialFace = items[1].querySelector('.bot-avatar-initial');
    expect(initialFace?.textContent).toBe('P');
    const longTitleSpan = items[1].querySelector('span.truncate');
    expect(longTitleSpan?.textContent).toBe(longTitle);
    expect(longTitleSpan?.className).toContain('max-w-80');

    // 3. Ordinary chat: quiet grey circle (`bg-wash`) with backend icon SVG, no bot avatar.
    expect(items[2].querySelector('.bot-avatar')).toBeNull();
    const ordinaryWell = items[2].querySelector('.bg-wash');
    expect(ordinaryWell?.querySelector('svg')).not.toBeNull();
    expect(items[2].querySelector('span.truncate')?.textContent).toBe('Ordinary chat');

    // Picking a partner topic still inserts a plain `#With photo` chip without an avatar inside the chip.
    act(() => {
      fireEvent.click(items[0]);
    });
    await waitFor(() => {
      const chip = editor.querySelector('[data-beautiful-mention="#With photo"]');
      expect(chip).not.toBeNull();
      expect(chip?.querySelector('img')).toBeNull();
      expect(chip?.querySelector('.bot-avatar')).toBeNull();
    });
  });

  it('keeps @ picker rows uncapped and unchanged when the topic list is on', async () => {
    const ref = createRef<MentionEditorHandle>();
    const longBotName = 'A very long partner display name that stays uncapped inside the @ picker';
    render(
      <InstanceAuthorizationContext.Provider value={authValue(true)}>
        <I18nextProvider i18n={i18n}>
          <MentionEditor
            ref={ref}
            placeholder="Message"
            onChange={vi.fn()}
            onSubmit={vi.fn()}
            onSearchAgents={async () => [
              { kind: 'bot', handle: 'long_partner', display_name: longBotName, avatar: null },
            ]}
            onSearchSessions={async () => []}
          />
        </I18nextProvider>
      </InstanceAuthorizationContext.Provider>,
    );
    const editor = screen.getByLabelText('Message');
    await waitFor(() => expect(ref.current).not.toBeNull());

    act(() => {
      ref.current?.focus();
      fireEvent.focus(editor);
      ref.current?.setText('@');
    });
    const item = await waitFor(() => {
      const found = Array.from(document.querySelectorAll('[data-mention-picker] [role="menuitem"]'));
      expect(found).toHaveLength(1);
      return found[0];
    });
    const labelSpan = item.querySelector('span.truncate');
    expect(labelSpan?.textContent).toBe(longBotName);
    expect(labelSpan?.className).not.toContain('max-w-80');
  });

  it('shows the Contacts group between local partners and Agents, hides it when empty, and serializes by address', async () => {
    const ref = createRef<MentionEditorHandle>();
    const onChange = vi.fn();
    render(
      <InstanceAuthorizationContext.Provider value={authValue(true)}>
        <I18nextProvider i18n={i18n}>
          <MentionEditor
            ref={ref}
            placeholder="Message"
            onChange={onChange}
            onSubmit={vi.fn()}
            onSearchAgents={async () => [
              { kind: 'bot', handle: 'main', display_name: '歪比', avatar: null },
              { kind: 'mail', address: 'pm@example', display_name: 'Sam', has_name: true },
              { kind: 'mail', address: 'wai@sample', display_name: '歪比 · sample', has_name: true },
              { kind: 'mail', address: 'alice@example.com', display_name: 'Sam', has_name: true },
              { kind: 'mail', address: 'ops@sandbox', display_name: 'ops@sandbox', has_name: false },
              { kind: 'agent', name: 'vibey', backend: 'vibey' },
            ]}
            onSearchSessions={async () => []}
          />
        </I18nextProvider>
      </InstanceAuthorizationContext.Provider>,
    );
    const editor = screen.getByLabelText('Message');
    await waitFor(() => expect(ref.current).not.toBeNull());

    act(() => {
      ref.current?.focus();
      fireEvent.focus(editor);
      ref.current?.setText('@');
    });

    const items = await waitFor(() => {
      const found = Array.from(document.querySelectorAll('[data-mention-picker] [role="menuitem"]'));
      expect(found).toHaveLength(6);
      return found;
    });

    // Exactly one non-interactive Contacts heading sits before the first contact row.
    const headings = Array.from(document.querySelectorAll('[data-mention-picker] [role="presentation"]'));
    expect(headings).toHaveLength(1);
    expect(headings[0].textContent).toBe(i18n.t('contacts.title'));

    // Contact rows show name + quiet address; unnamed contact does not duplicate the address.
    expect(items[1].textContent).toContain('Sam');
    expect(items[1].textContent).toContain('pm@example');
    expect(items[2].textContent).toContain('歪比 · sample');
    expect(items[2].textContent).toContain('wai@sample');
    expect(items[3].textContent).toContain('Sam');
    expect(items[3].textContent).toContain('alice@example.com');
    const unnamedMonoSpans = Array.from(items[4].querySelectorAll('span.font-mono'));
    expect(unnamedMonoSpans).toHaveLength(1);
    expect(unnamedMonoSpans[0].textContent).toBe('ops@sandbox');

    // Picking the second same-named contact serializes its exact address, not the first's.
    act(() => {
      fireEvent.click(items[3]);
    });
    await waitFor(() => {
      const last = onChange.mock.calls.at(-1);
      expect(last?.[0]).toBe('@<mail:alice@example.com>');
      expect(last?.[1]).toEqual([
        { kind: 'mail', address: 'alice@example.com', display_name: 'Sam' },
      ]);
    });

    // When no contacts match, the Contacts heading is omitted completely.
    cleanup();
    const emptyRef = createRef<MentionEditorHandle>();
    render(
      <InstanceAuthorizationContext.Provider value={authValue(true)}>
        <I18nextProvider i18n={i18n}>
          <MentionEditor
            ref={emptyRef}
            placeholder="Empty"
            onChange={vi.fn()}
            onSubmit={vi.fn()}
            onSearchAgents={async () => [
              { kind: 'bot', handle: 'main', display_name: '歪比', avatar: null },
              { kind: 'agent', name: 'vibey', backend: 'vibey' },
            ]}
            onSearchSessions={async () => []}
          />
        </I18nextProvider>
      </InstanceAuthorizationContext.Provider>,
    );
    const emptyEditor = screen.getByLabelText('Empty');
    await waitFor(() => expect(emptyRef.current).not.toBeNull());
    act(() => {
      emptyRef.current?.focus();
      fireEvent.focus(emptyEditor);
      emptyRef.current?.setText('@');
    });
    await waitFor(() => {
      expect(document.querySelectorAll('[data-mention-picker] [role="menuitem"]')).toHaveLength(2);
    });
    expect(document.querySelectorAll('[data-mention-picker] [role="presentation"]')).toHaveLength(0);
  });

  it('keeps # session results capped at 12 even with the wider @ menu limit', async () => {
    const ref = createRef<MentionEditorHandle>();
    render(
      <InstanceAuthorizationContext.Provider value={authValue(false)}>
        <I18nextProvider i18n={i18n}>
          <MentionEditor
            ref={ref}
            placeholder="HashCap"
            onChange={vi.fn()}
            onSubmit={vi.fn()}
            onSearchAgents={async () => []}
            onSearchSessions={async () =>
              Array.from({ length: 18 }, (_, i) => ({
                session_id: `sescap${String(i).padStart(6, '0')}`,
                title: `Session ${i + 1}`,
              }))
            }
          />
        </I18nextProvider>
      </InstanceAuthorizationContext.Provider>,
    );
    const editor = screen.getByLabelText('HashCap');
    await waitFor(() => expect(ref.current).not.toBeNull());
    act(() => {
      ref.current?.focus();
      fireEvent.focus(editor);
      ref.current?.setText('#');
    });
    await waitFor(() => {
      expect(document.querySelectorAll('[data-mention-picker] [role="menuitem"]')).toHaveLength(12);
    });
  });
});
