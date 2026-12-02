/* @vitest-environment jsdom */

import { renderToStaticMarkup } from 'react-dom/server';
import { cleanup, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { Archive, EyeOff, GitFork, Pencil, Pin } from 'lucide-react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { Popover, PopoverTrigger } from '../ui/popover';
import {
  ChatSessionActionMenu,
  SessionActionMenu,
  SessionActionMenuContent,
  SessionActionsTrigger,
  type SessionActionDescriptor,
} from './sessionActions';
import { chatHeaderSessionActions, mobileChatSessionActions, mobileSessionActions } from './chatSessionActions';

const row = (over: Partial<SessionActionDescriptor> & Pick<SessionActionDescriptor, 'id' | 'group' | 'label'>) =>
  ({ icon: Pin, onSelect: () => undefined, ...over }) as SessionActionDescriptor;

// The shape ``useSessionActions`` produces for a live, forkable session.
const fullMenu = (): SessionActionDescriptor[] => [
  row({ id: 'pin', group: 'organize', label: 'Pin to top', icon: Pin }),
  row({ id: 'rename', group: 'organize', label: 'Rename', icon: Pencil }),
  row({ id: 'fork', group: 'continue', label: 'Fork session', icon: GitFork }),
  row({ id: 'visibility', group: 'continue', label: 'Hide to background', icon: EyeOff }),
  row({ id: 'archive', group: 'lifecycle', label: 'Archive session', icon: Archive, danger: true, hint: '⇧⌘D' }),
];

const renderMenu = (actions: SessionActionDescriptor[]) =>
  renderToStaticMarkup(<SessionActionMenu actions={actions} label="Session actions" />);

const countButtons = (markup: string) => (markup.match(/<button/g) ?? []).length;

afterEach(() => {
  cleanup();
});

describe('SessionActionMenu', () => {
  // ── Codex review (sessionActions.tsx:101) ───────────────────────────────────
  // The body used to claim role="menu" / role="menuitem" inside a Radix Popover,
  // which is a dialog: that announces a menu keyboard contract (one tab stop,
  // type-ahead) the popover does not implement. It is a labelled group of buttons
  // now — what it actually is.
  it('exposes a labelled group of buttons rather than a fake menu', () => {
    const html = renderMenu(fullMenu());

    expect(html).toContain('role="group"');
    expect(html).toContain('aria-label="Session actions"');
    expect(html).not.toContain('role="menu"');
    expect(html).not.toContain('role="menuitem"');
    expect(countButtons(html)).toBe(5);
    expect(html).toContain('Pin to top');
    expect(html).toContain('Rename');
    expect(html).toContain('Fork session');
    expect(html).toContain('Hide to background');
    expect(html).toContain('Archive session');
  });

  it('draws one hairline divider per group change, never above the first row', () => {
    const html = renderMenu(fullMenu());

    // organize → continue and continue → lifecycle; pin/rename and fork/visibility pair up.
    expect(html.match(/border-t border-border/g)).toHaveLength(2);
    expect(html.indexOf('border-t border-border')).toBeGreaterThan(html.indexOf('Pin to top'));
  });

  it('styles archive as destructive and shows its keyboard hint', () => {
    const html = renderMenu(fullMenu());

    expect(html).toContain('text-pink-ink');
    expect(html).toContain('⇧⌘D');
    expect(html).toContain('font-mono');
  });

  // ── Codex review (sessionActions.tsx:93) ────────────────────────────────────
  // A natively ``disabled`` button cannot be focused, so the row uses aria-disabled.
  // Its reason stays out of the resting menu and appears through a hover/focus/tap
  // disclosure that also supplies the accessible description.
  it('keeps an unforkable fork row gray and discloses its reason without resting menu copy', () => {
    const reason = 'This session has no native agent session to fork yet.';
    const html = renderMenu([
      row({ id: 'fork', group: 'continue', label: 'Fork session', icon: GitFork, disabled: true, title: reason }),
    ]);

    expect(html).toContain('aria-disabled="true"');
    expect(html).not.toContain('disabled=""');
    expect(html).toContain('aria-describedby=');
    expect(html).toContain('role="tooltip"');
    expect(html).toContain('opacity-0');
    expect(html).toContain('group-hover/action:opacity-100');
    expect(html).toContain('group-focus-within/action:opacity-100');
    expect(html).not.toContain(`title="${reason}"`);
    expect(html).not.toContain('class="sr-only"');
    expect(html).toContain('cursor-not-allowed text-muted');
    expect(html).not.toContain('text-[10.5px] leading-tight text-muted');
    expect(html).toContain('Fork session');
  });

  // A Bot's "Hide details" (docs/plans/bots.md D5) is a setting, not a command:
  // the menu stays open so the flip is seen to take.
  it('draws a setting as a switch that flips without closing the menu', async () => {
    const onAction = vi.fn();
    const onSelect = vi.fn();
    render(
      <SessionActionMenu
        actions={[row({ id: 'details', group: 'organize', label: 'Hide details', icon: EyeOff, checked: true, onSelect })]}
        onAction={onAction}
        label="Session actions"
      />,
    );

    const toggle = screen.getByRole('switch', { name: 'Hide details' });
    expect(toggle.getAttribute('aria-checked')).toBe('true');
    await userEvent.setup().click(toggle);
    expect(onSelect).toHaveBeenCalledTimes(1);
    expect(onAction).not.toHaveBeenCalled();
  });

  it('swaps a pending row’s icon for a spinner', () => {
    const html = renderMenu([row({ id: 'pin', group: 'organize', label: 'Pin to top', pending: true, disabled: true })]);

    expect(html).toContain('animate-spin');
  });

  it('renders nothing for an empty action list (read-only session)', () => {
    const html = renderMenu([]);

    expect(countButtons(html)).toBe(0);
  });
});

describe('SessionActionsTrigger', () => {
  // ── Codex review (sessionActions.tsx:67) ────────────────────────────────────
  // The trigger used to hand-write aria-haspopup="menu"; <PopoverTrigger asChild>
  // spreads its own props LAST, so the shipped button always said "dialog" and only
  // a direct render (the old test) ever saw "menu". The composed render is the truth.
  it('takes its popup semantics from the popover it triggers', () => {
    const composed = renderToStaticMarkup(
      <Popover open>
        <PopoverTrigger asChild>
          <SessionActionsTrigger label="Session actions" open />
        </PopoverTrigger>
      </Popover>,
    );

    expect(composed).toContain('aria-label="Session actions"');
    expect(composed).toContain('aria-haspopup="dialog"');
    expect(composed).toContain('aria-expanded="true"');
    expect(composed).toContain('data-state="open"');

    const closed = renderToStaticMarkup(
      <Popover open={false}>
        <PopoverTrigger asChild>
          <SessionActionsTrigger label="Session actions" open={false} />
        </PopoverTrigger>
      </Popover>,
    );
    expect(closed).toContain('aria-expanded="false"');

    // Rendered on its own it claims no popup at all — no second, contradictory
    // source of truth for what the button opens.
    const bare = renderToStaticMarkup(<SessionActionsTrigger label="Session actions" open={false} />);
    expect(bare).toContain('aria-label="Session actions"');
    expect(bare).not.toContain('aria-haspopup');
    expect(bare).not.toContain('aria-expanded');
  });

  it('hides the row variant until hover, keyboard focus, a coarse pointer, or an open menu', () => {
    const closed = renderToStaticMarkup(<SessionActionsTrigger label="Session actions" open={false} />);

    expect(closed).toContain('size-5');
    expect(closed).toContain('rounded-md');
    expect(closed).not.toContain('rounded-lg');
    expect(closed).toContain('opacity-0');
    expect(closed).toContain('group-hover/sess:opacity-100');
    expect(closed).toContain('group-focus-within/sess:opacity-100');
    expect(closed).toContain('pointer-coarse:opacity-100');
    expect(renderToStaticMarkup(<SessionActionsTrigger label="Session actions" open />)).toContain('opacity-100');
  });

  it('keeps the bar variant (chat header, mobile row) permanently visible', () => {
    const html = renderToStaticMarkup(<SessionActionsTrigger label="Session actions" open={false} variant="bar" />);

    expect(html).not.toContain('opacity-0');
    expect(html).toContain('size-7');
  });
});

describe('ChatSessionActionMenu', () => {
  it('drops rename on every viewport and the archive shortcut hint only on mobile', () => {
    const actions = fullMenu();
    const mobile = mobileChatSessionActions(actions);
    const desktop = chatHeaderSessionActions(actions);

    expect(mobile.map((action) => action.id)).toEqual(['pin', 'fork', 'visibility', 'archive']);
    expect(mobile.find((action) => action.id === 'archive')?.hint).toBeUndefined();
    expect(desktop.map((action) => action.id)).toEqual(['pin', 'fork', 'visibility', 'archive']);
    expect(desktop.find((action) => action.id === 'archive')?.hint).toBe('⇧⌘D');
    expect(actions.find((action) => action.id === 'archive')?.hint).toBe('⇧⌘D');
  });

  // The header mounts one trigger per viewport: beside the title on desktop and at
  // the far right of the compact bar. Exactly one may show at any width.
  it('shows the compact trigger only below the desktop breakpoint and the wide one only above it', () => {
    const compact = renderToStaticMarkup(
      <ChatSessionActionMenu actions={fullMenu()} label="Session actions" viewport="compact" />,
    );
    const wide = renderToStaticMarkup(
      <ChatSessionActionMenu actions={fullMenu()} label="Session actions" viewport="wide" />,
    );

    const rootClasses = (html: string) => html.match(/^<div class="([^"]*)"/)?.[1].split(' ') ?? [];
    expect(rootClasses(compact)).toEqual(['md:hidden']);
    expect(rootClasses(wide)).toEqual(expect.arrayContaining(['hidden', 'md:block']));
    expect(rootClasses(wide)).not.toContain('md:hidden');
    expect(compact).toContain('aria-label="Session actions"');
    expect(wide).toContain('aria-label="Session actions"');
  });

  it('withdraws the trigger when the surface offers no actions', () => {
    for (const viewport of ['compact', 'wide'] as const) {
      expect(
        renderToStaticMarkup(<ChatSessionActionMenu actions={[]} label="Session actions" viewport={viewport} />),
      ).toBe('');
    }
  });
});

describe('SessionActionMenuContent width', () => {
  it('keeps ordinary Session menus fixed at 176px and widens only when the Bot-only replyWhileWorking switch is present', () => {
    const { rerender } = render(
      <Popover open>
        <SessionActionMenuContent actions={fullMenu()} label="Session actions" onClose={() => undefined} />
      </Popover>,
    );
    const ordinaryClasses = (screen.getByRole('group', { name: 'Session actions' }).parentElement?.className ?? '').split(/\s+/);
    expect(ordinaryClasses).toContain('w-[176px]');
    expect(ordinaryClasses).not.toContain('w-max');

    rerender(
      <Popover open>
        <SessionActionMenuContent
          actions={[
            ...fullMenu(),
            row({ id: 'replyWhileWorking', group: 'organize', label: 'Reply while working', checked: false }),
          ]}
          label="Session actions"
          onClose={() => undefined}
        />
      </Popover>,
    );
    const botClasses = (screen.getByRole('group', { name: 'Session actions' }).parentElement?.className ?? '').split(/\s+/);
    expect(botClasses).toContain('w-max');
    expect(botClasses).toContain('min-w-[176px]');
    expect(botClasses).not.toContain('w-[176px]');
  });
});

describe('mobileSessionActions', () => {
  it('removes only the archive shortcut hint from mobile session menus', () => {
    const actions = fullMenu();
    const visibleActions = mobileSessionActions(actions);

    expect(visibleActions.map((action) => action.id)).toEqual(actions.map((action) => action.id));
    expect(visibleActions.find((action) => action.id === 'archive')?.hint).toBeUndefined();
    expect(visibleActions.find((action) => action.id === 'fork')).toBe(actions.find((action) => action.id === 'fork'));
    expect(actions.find((action) => action.id === 'archive')?.hint).toBe('⇧⌘D');
  });
});
