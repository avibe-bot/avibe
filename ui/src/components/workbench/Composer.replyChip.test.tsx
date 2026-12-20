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
  it('renders the reply chip above the composer box and fires onDismissReply on ×', () => {
    const onDismissReply = vi.fn();
    render(
      providers(
        <Composer
          sessionId="ses_reply_test"
          layout="stacked"
          onSend={vi.fn()}
          replyTarget={{ messageId: 'm2', subject: '2.4 的更新公告写哪几项' }}
          onDismissReply={onDismissReply}
        />,
      ),
    );

    expect(screen.getByText('回复')).toBeTruthy();
    expect(screen.getByText('2.4 的更新公告写哪几项')).toBeTruthy();

    // Bound reply requires non-empty text: Send is disabled while empty.
    const sendBtn = screen.getByLabelText(zh.chat.compose.send) as HTMLButtonElement;
    expect(sendBtn.disabled).toBe(true);

    fireEvent.click(screen.getByLabelText(zh.live.reply.remove));
    expect(onDismissReply).toHaveBeenCalledTimes(1);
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
    const row = replyChip.parentElement!;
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
      expect(screen.getByText(en.live.reply.to)).toBeTruthy();
      expect(screen.getByText('What the 2.4 announcement lists')).toBeTruthy();
      expect(screen.getByLabelText(en.live.reply.remove)).toBeTruthy();
    });
  });
});
