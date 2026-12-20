/* @vitest-environment jsdom */
import { createInstance } from 'i18next';
import type { ReactElement } from 'react';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.hoisted(() => {
  Object.defineProperty(window, 'matchMedia', {
    configurable: true,
    value: vi.fn().mockReturnValue({ matches: false }),
  });
});

import { ToastProvider } from '../../context/ToastProvider';
import { MotionPreferenceContext } from '../../lib/motion';
import en from '../../i18n/en.json';
import zh from '../../i18n/zh.json';
import {
  sessionDraftAttachmentsCache,
  type SessionDraftAttachment,
} from '../../lib/sessionDraftAttachmentsCache';

const mockApiFetch = vi.hoisted(() => vi.fn());
vi.mock('../../lib/apiFetch', () => ({
  apiFetch: (...args: unknown[]) => mockApiFetch(...args),
}));

import { Composer, type ComposerAttachment } from './Composer';

const i18n = createInstance();
void i18n.use(initReactI18next).init({
  lng: 'zh',
  fallbackLng: 'en',
  resources: {
    zh: { translation: zh },
    en: { translation: en },
  },
  interpolation: { escapeValue: false },
});

const providers = (ui: ReactElement) => (
  <I18nextProvider i18n={i18n}>
    <ToastProvider>{ui}</ToastProvider>
  </I18nextProvider>
);

const stagedFile: SessionDraftAttachment = {
  token: 'tok_1',
  name: '2.4-公告候选.md',
  mime: 'text/markdown',
  size: 3200,
  kind: 'file',
  url: '/api/media/tok_1',
};

beforeEach(async () => {
  await i18n.changeLanguage('zh');
  mockApiFetch.mockReset();
  mockApiFetch.mockResolvedValue(
    new Response(JSON.stringify({ available: true }), {
      status: 200,
      headers: { 'Content-Type': 'application/json' },
    }),
  );
  sessionDraftAttachmentsCache.clear('ses_reply_test');
});

afterEach(() => {
  cleanup();
  sessionDraftAttachmentsCache.clear('ses_reply_test');
});

describe('Composer reply chip', () => {
  it('renders accessible reply chip with touch target, announces status, and returns focus to input on ×', () => {
    const onDismissReply = vi.fn();
    render(
      providers(
        <Composer
          sessionId="ses_reply_test"
          layout="stacked"
          onSend={vi.fn()}
          replyTarget={{ messageId: 'm2', subject: '2.4 的更新公告写哪几项' }}
          onDismissReply={onDismissReply}
          replyAnnouncement="回复：2.4 的更新公告写哪几项"
        />,
      ),
    );

    const group = screen.getByRole('group', { name: '回复：2.4 的更新公告写哪几项' });
    expect(group.getAttribute('title')).toBe('2.4 的更新公告写哪几项');
    expect(screen.getByText('回复')).toBeTruthy();
    expect(screen.getByText('2.4 的更新公告写哪几项')).toBeTruthy();
    expect(screen.getByRole('status').textContent).toBe('回复：2.4 的更新公告写哪几项');

    // Bound reply requires non-empty text: Send is disabled while empty.
    const sendBtn = screen.getByLabelText(zh.chat.compose.send) as HTMLButtonElement;
    expect(sendBtn.disabled).toBe(true);

    // × keeps visible size-5 and expands touch target on coarse pointers.
    const dismissBtn = screen.getByLabelText(zh.live.reply.remove);
    expect(dismissBtn.className).toContain('relative');
    expect(dismissBtn.className).toContain('pointer-coarse:before:-inset-2.5');
    dismissBtn.focus();
    fireEvent.click(dismissBtn);
    expect(onDismissReply).toHaveBeenCalledTimes(1);
    expect(document.activeElement).toBe(screen.getByRole('textbox'));
  });

  it('enables Send with files staged and no words while the reply chip is armed and submits empty text with the files', async () => {
    sessionDraftAttachmentsCache.write('ses_reply_test', [stagedFile]);
    const onSend = vi.fn(async () => undefined);
    render(
      providers(
        <Composer
          sessionId="ses_reply_test"
          layout="stacked"
          onSend={onSend}
          replyTarget={{ messageId: 'm2', subject: '2.4 的更新公告写哪几项' }}
          onDismissReply={vi.fn()}
        />,
      ),
    );

    await waitFor(() => expect(screen.getByText('2.4-公告候选.md')).toBeTruthy());
    const sendBtn = screen.getByLabelText(zh.chat.compose.send) as HTMLButtonElement;
    expect(sendBtn.disabled).toBe(false);
    fireEvent.click(sendBtn);

    await waitFor(() => expect(onSend).toHaveBeenCalledTimes(1));
    const [text, sent] = onSend.mock.calls[0] as [string, ComposerAttachment[]];
    expect(text).toBe('');
    expect(sent).toHaveLength(1);
    expect(sent[0]).toMatchObject({ token: 'tok_1', status: 'ready' });
  });

  it('places the reply chip first in the staged-files row without self-start and sends words and files together', async () => {
    sessionDraftAttachmentsCache.write('ses_reply_test', [stagedFile]);
    const onSend = vi.fn(async () => undefined);

    render(
      providers(
        <Composer
          sessionId="ses_reply_test"
          layout="stacked"
          initialDraft="写前四项，第五项并进第二项；六、七不写。"
          onSend={onSend}
          replyTarget={{ messageId: 'm2', subject: '2.4 的更新公告写哪几项' }}
          onDismissReply={vi.fn()}
        />,
      ),
    );

    await waitFor(() => expect(screen.getByText('2.4-公告候选.md')).toBeTruthy());

    // Reply chip sits first in the stretched chip row, before the staged file chip.
    const replyChip = document.querySelector<HTMLElement>('[data-reply-chip]')!;
    expect(replyChip).not.toBeNull();
    expect(replyChip.className).not.toContain('self-start');
    expect(replyChip.className).toContain('min-w-0');
    const row = replyChip.parentElement!;
    expect(row.className).toBe('flex flex-wrap gap-2');
    expect(row.firstElementChild).toBe(replyChip);
    expect(row.children.length).toBe(2);

    // Send is enabled and submits both text and the ready attachment together.
    const sendBtn = screen.getByLabelText(zh.chat.compose.send) as HTMLButtonElement;
    expect(sendBtn.disabled).toBe(false);
    fireEvent.click(sendBtn);

    await waitFor(() => expect(onSend).toHaveBeenCalledTimes(1));
    const [text, sent] = onSend.mock.calls[0] as [string, ComposerAttachment[]];
    expect(text).toBe('写前四项，第五项并进第二项；六、七不写。');
    expect(sent).toHaveLength(1);
    expect(sent[0]).toMatchObject({ token: 'tok_1', status: 'ready' });
  });

  it('keeps hold-to-talk ready when the reply chip is armed with a staged file', async () => {
    sessionDraftAttachmentsCache.write('ses_reply_test', [stagedFile]);

    render(
      providers(
        <Composer
          sessionId="ses_reply_test"
          layout="stacked"
          onSend={vi.fn()}
          replyTarget={{ messageId: 'm2', subject: '2.4 的更新公告写哪几项' }}
          onDismissReply={vi.fn()}
        />,
      ),
    );

    await waitFor(() => expect(mockApiFetch).toHaveBeenCalledWith('/api/asr/status'));
    const composerBox = () => document.querySelector<HTMLElement>('.composer-edge')!;
    await waitFor(() => expect(composerBox().getAttribute('data-hold-to-talk')).toBe('ready'));
  });

  it('renders English copy cleanly when locale is en', async () => {
    await i18n.changeLanguage('en');
    sessionDraftAttachmentsCache.write('ses_reply_test', [stagedFile]);

    render(
      providers(
        <Composer
          sessionId="ses_reply_test"
          layout="stacked"
          onSend={vi.fn()}
          replyTarget={{ messageId: 'm2', subject: 'What the 2.4 announcement lists' }}
          onDismissReply={vi.fn()}
        />,
      ),
    );

    await waitFor(() => {
      expect(screen.getByRole('group', { name: 'Reply to What the 2.4 announcement lists' })).toBeTruthy();
      expect(screen.getByText(en.live.reply.to)).toBeTruthy();
      expect(screen.getByText('What the 2.4 announcement lists')).toBeTruthy();
      expect(screen.getByLabelText(en.live.reply.remove)).toBeTruthy();
    });
  });

  it('replaces the chip words in place with muted closed notice and no ×, skips transition under reduced motion, and leaves when cleared', () => {
    const { rerender } = render(
      providers(
        <MotionPreferenceContext.Provider value={false}>
          <Composer
            sessionId="ses_reply_test"
            layout="stacked"
            onSend={vi.fn()}
            replyTarget={{ messageId: 'm2', subject: '2.4 的更新公告写哪几项' }}
            replyClosed={false}
            onDismissReply={vi.fn()}
          />
        </MotionPreferenceContext.Provider>,
      ),
    );

    const armedChip = document.querySelector<HTMLElement>('[data-reply-chip]')!;
    expect(armedChip).not.toBeNull();
    expect(screen.getByLabelText(zh.live.reply.remove)).toBeTruthy();

    // Ask closed meanwhile: same chip slot shows muted closed sentence with no ×.
    rerender(
      providers(
        <MotionPreferenceContext.Provider value={false}>
          <Composer
            sessionId="ses_reply_test"
            layout="stacked"
            onSend={vi.fn()}
            replyTarget={null}
            replyClosed
            onDismissReply={vi.fn()}
            replyAnnouncement={zh.live.reply.closed}
          />
        </MotionPreferenceContext.Provider>,
      ),
    );

    const closedChip = document.querySelector<HTMLElement>('[data-reply-chip="closed"]')!;
    expect(closedChip).not.toBeNull();
    expect(closedChip.textContent).toBe(zh.live.reply.closed);
    expect(screen.queryByLabelText(zh.live.reply.remove)).toBeNull();
    const closedSpan = closedChip.querySelector('span')!;
    expect(closedSpan.className).toContain('text-muted');
    expect(closedSpan.className).toContain('motion-safe:animate-');
    expect(closedSpan.className).toContain('motion-reduce:animate-none');
    // Still only one role="status" (the sr-only live region) so screen readers do not double-announce.
    expect(screen.getAllByRole('status')).toHaveLength(1);

    // Reduced motion: no transition/animation class applied.
    rerender(
      providers(
        <MotionPreferenceContext.Provider value={true}>
          <Composer
            sessionId="ses_reply_test"
            layout="stacked"
            onSend={vi.fn()}
            replyTarget={null}
            replyClosed
            onDismissReply={vi.fn()}
            replyAnnouncement={zh.live.reply.closed}
          />
        </MotionPreferenceContext.Provider>,
      ),
    );
    const reducedSpan = document.querySelector<HTMLElement>('[data-reply-chip="closed"] span')!;
    expect(reducedSpan.className).not.toContain('motion-safe:animate-');

    // Once the 5 s timer elapses or user sends, replyClosed turns false and the chip leaves.
    rerender(
      providers(
        <MotionPreferenceContext.Provider value={true}>
          <Composer
            sessionId="ses_reply_test"
            layout="stacked"
            onSend={vi.fn()}
            replyTarget={null}
            replyClosed={false}
            onDismissReply={vi.fn()}
          />
        </MotionPreferenceContext.Provider>,
      ),
    );
    expect(document.querySelector('[data-reply-chip]')).toBeNull();
    // With neither an armed target, a closed notice, nor attachments, the chip row is not rendered at all.
    expect(document.querySelector('[data-composer-root] .flex.flex-wrap.gap-2')).toBeNull();
  });
});
