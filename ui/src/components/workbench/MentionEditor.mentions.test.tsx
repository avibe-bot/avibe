/* @vitest-environment jsdom */

import { createRef } from 'react';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { I18nextProvider } from 'react-i18next';
import { afterEach, describe, expect, it, vi } from 'vitest';

vi.hoisted(() => {
  Object.defineProperty(window, 'matchMedia', {
    configurable: true,
    value: vi.fn().mockReturnValue({ matches: false }),
  });
});

import i18n from '@/i18n';
import { MentionEditor, type MentionEditorHandle } from './MentionEditor';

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
      <I18nextProvider i18n={i18n}>
        <MentionEditor
          ref={ref}
          placeholder="Message"
          onChange={onChange}
          onSubmit={vi.fn()}
          onSearchAgents={async () => []}
          onSearchSessions={onSearchSessions}
        />
      </I18nextProvider>,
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
      '#Deploy',
      '#Deploy',
      `#${untitledLabel}`,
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
});
