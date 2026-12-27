/* @vitest-environment jsdom */

import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { MemoryRouter } from 'react-router-dom';
import type { TFunction } from 'i18next';

import type { InboxSession } from '../../context/ApiContext';
import type { Bot } from '../../lib/bots';
import { InboxRow } from './InboxRow';

const t = ((key: string, opts?: Record<string, unknown>) => {
  if (key === 'topics.summary.image') return 'Image';
  if (key === 'topics.summary.imageNamed') return `Image: ${opts?.name}`;
  if (key === 'topics.summary.you') return `You: ${opts?.words}`;
  if (key === 'workbench.untitledSession') return 'Untitled topic';
  if (key === 'workbench.inbox.markRead') return 'Mark read';
  if (key === 'workbench.inbox.markUnread') return 'Mark unread';
  if (key === 'common.relative.justNow') return 'just now';
  return key;
}) as unknown as TFunction;

const makeSession = (overrides: Partial<InboxSession> = {}): InboxSession => ({
  session_id: 'ses_row',
  scope_id: null,
  project_id: 'proj_avibe',
  project_name: 'avibe',
  title: 'Deliver PR #3073',
  last_activity_at: new Date().toISOString(),
  last_message_author: 'agent',
  partner: null,
  agent_backend: 'codex',
  summary: { text: 'CI is green; one review round…' },
  preview_text: 'Full raw preview text that must never be cut client-side.',
  preview_at: new Date().toISOString(),
  unread_count: 2,
  unread: true,
  ...overrides,
});

afterEach(cleanup);

describe('InboxRow (variant 2 shared row)', () => {
  it('renders 54px row with title + inline Project on line 1, server summary + tabular time on line 2, never cutting preview_text', () => {
    render(
      <MemoryRouter>
        <InboxRow
          session={makeSession()}
          unread={2}
          quiet={false}
          bot={undefined}
          botLabel=""
          canMark
          finePointer
          minute={0}
          t={t}
          onOpen={vi.fn()}
          onMarkRead={vi.fn()}
        />
      </MemoryRouter>,
    );

    const row = document.querySelector<HTMLElement>('[data-inbox-session-id="ses_row"]')!;
    expect(row.className).toContain('min-h-[3.375rem]');
    const link = screen.getByRole('link');
    expect(link.textContent).toBe('Deliver PR #3073 · avibe');
    expect(link.querySelector('[data-inbox-place]')?.textContent).toBe(' · avibe');
    expect(screen.getByText('CI is green; one review round…')).toBeTruthy();
    expect(screen.queryByText(/Full raw preview text/)).toBeNull();
    expect(row.querySelector('[data-unread-count]')?.textContent).toBe('2');
  });

  it('shows localized image summary for kind="image" and keeps line 2 with time alone when summary is absent', () => {
    const view = render(
      <MemoryRouter>
        <InboxRow
          session={makeSession({ summary: { kind: 'image', text: 'Onboarding, step two' } })}
          unread={0}
          quiet={false}
          bot={undefined}
          botLabel=""
          canMark
          finePointer
          minute={0}
          t={t}
          onOpen={vi.fn()}
          onMarkRead={vi.fn()}
        />
      </MemoryRouter>,
    );
    expect(screen.getByText('Image: Onboarding, step two')).toBeTruthy();

    view.rerender(
      <MemoryRouter>
        <InboxRow
          session={makeSession({ summary: { kind: 'image', text: '' } })}
          unread={0}
          quiet={false}
          bot={undefined}
          botLabel=""
          canMark
          finePointer
          minute={0}
          t={t}
          onOpen={vi.fn()}
          onMarkRead={vi.fn()}
        />
      </MemoryRouter>,
    );
    expect(screen.getByText('Image')).toBeTruthy();

    view.rerender(
      <MemoryRouter>
        <InboxRow
          session={makeSession({ summary: undefined })}
          unread={0}
          quiet={false}
          bot={undefined}
          botLabel=""
          canMark
          finePointer
          minute={0}
          t={t}
          onOpen={vi.fn()}
          onMarkRead={vi.fn()}
        />
      </MemoryRouter>,
    );
    expect(screen.queryByText(/Full raw preview text/)).toBeNull();
    expect(screen.getByText('just now')).toBeTruthy();
  });

  it('shows partner alone without Project for a partner main chat', () => {
    const bot: Bot = {
      handle: 'pm',
      display_name: 'PM',
      avatar: null,
      role: '',
      agent_name: 'pm',
      session_id: 'ses_pm',
      builtin: false,
      hide_details: true,
    };
    render(
      <MemoryRouter>
        <InboxRow
          session={makeSession({ session_id: 'ses_pm', project_name: 'should-not-show' })}
          unread={1}
          quiet={false}
          bot={bot}
          botLabel="PM"
          canMark
          finePointer
          minute={0}
          t={t}
          onOpen={vi.fn()}
          onMarkRead={vi.fn()}
        />
      </MemoryRouter>,
    );
    const link = screen.getByRole('link');
    expect(link.textContent).toBe('PM');
    expect(link.querySelector('[data-inbox-place]')).toBeNull();
  });

  it('gives touch screen readers an sr-only Mark read / Mark unread button, hover counterparts on page and peek, and omits both for viewers', () => {
    const onMarkRead = vi.fn();
    const onMarkUnread = vi.fn();
    const view = render(
      <MemoryRouter>
        <InboxRow
          session={makeSession()}
          unread={1}
          quiet={false}
          bot={undefined}
          botLabel=""
          canMark
          finePointer={false}
          minute={0}
          t={t}
          onOpen={vi.fn()}
          onMarkRead={onMarkRead}
          onMarkUnread={onMarkUnread}
        />
      </MemoryRouter>,
    );
    const btn = screen.getByRole('button', { name: 'Mark read' });
    expect(btn.className).toContain('sr-only');
    expect(btn.className).toContain('pointer-events-none');
    expect(btn.className).toContain('focus-visible:not-sr-only');
    fireEvent.click(btn);
    expect(onMarkRead).toHaveBeenCalledWith('ses_row');

    // Read row on touch: sr-only Mark unread button.
    view.rerender(
      <MemoryRouter>
        <InboxRow
          session={makeSession({ unread_count: 0, unread: false })}
          unread={0}
          quiet={false}
          bot={undefined}
          botLabel=""
          canMark
          finePointer={false}
          minute={0}
          t={t}
          onOpen={vi.fn()}
          onMarkRead={onMarkRead}
          onMarkUnread={onMarkUnread}
        />
      </MemoryRouter>,
    );
    const unreadBtn = screen.getByRole('button', { name: 'Mark unread' });
    expect(unreadBtn.className).toContain('sr-only');
    fireEvent.click(unreadBtn);
    expect(onMarkUnread).toHaveBeenCalledWith('ses_row');

    // Read row on desktop hover popover (`surface="peek"`): shows Mark unread hover button.
    onMarkUnread.mockClear();
    view.rerender(
      <MemoryRouter>
        <InboxRow
          session={makeSession({ unread_count: 0, unread: false })}
          unread={0}
          quiet={false}
          bot={undefined}
          botLabel=""
          canMark
          finePointer
          surface="peek"
          minute={0}
          t={t}
          onOpen={vi.fn()}
          onMarkRead={onMarkRead}
          onMarkUnread={onMarkUnread}
        />
      </MemoryRouter>,
    );
    fireEvent.click(screen.getByRole('button', { name: 'Mark unread' }));
    expect(onMarkUnread).toHaveBeenCalledWith('ses_row');

    // Viewer (canMark=false): no Mark read or Mark unread button at all.
    view.rerender(
      <MemoryRouter>
        <InboxRow
          session={makeSession({ unread_count: 0, unread: false })}
          unread={0}
          quiet={false}
          bot={undefined}
          botLabel=""
          canMark={false}
          finePointer={false}
          minute={0}
          t={t}
          onOpen={vi.fn()}
          onMarkRead={onMarkRead}
          onMarkUnread={onMarkUnread}
        />
      </MemoryRouter>,
    );
    expect(screen.queryByRole('button', { name: 'Mark read' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Mark unread' })).toBeNull();
  });

  it('draws the row again when only who spoke has changed', () => {
    const shared = {
      unread: 0, quiet: false, bot: undefined, botLabel: '', canMark: false, finePointer: true, minute: 0, t, onOpen: vi.fn(), onMarkRead: vi.fn(),
    };
    const session = makeSession({ summary: { text: 'Ship it' } });
    const view = render(<MemoryRouter><InboxRow {...shared} session={session} /></MemoryRouter>);
    expect(screen.getByText('Ship it')).toBeTruthy();
    view.rerender(
      <MemoryRouter><InboxRow {...shared} session={{ ...session, summary: { text: 'Ship it', speaker: { kind: 'you' } } }} /></MemoryRouter>,
    );
    expect(screen.getByText('You: Ship it')).toBeTruthy();
  });

  it('always draws a 24 px TopicFace even when partner and agent_backend are absent', () => {
    render(
      <MemoryRouter>
        <InboxRow
          session={makeSession({ partner: null, agent_backend: null })}
          unread={0}
          quiet={false}
          bot={undefined}
          botLabel=""
          canMark
          finePointer
          minute={0}
          t={t}
          onOpen={vi.fn()}
          onMarkRead={vi.fn()}
        />
      </MemoryRouter>,
    );
    const row = document.querySelector<HTMLElement>('[data-inbox-session-id="ses_row"]')!;
    // First direct child is the 24 px face container, second is the text column.
    expect(row.children).toHaveLength(2);
    expect(row.children[0].querySelector('svg, img')).toBeTruthy();
  });
});
