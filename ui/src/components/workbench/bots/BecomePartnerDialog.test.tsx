/* @vitest-environment jsdom */

import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { createInstance } from 'i18next';
import { I18nextProvider } from 'react-i18next';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import en from '@/i18n/en.json';
import zh from '@/i18n/zh.json';
import {
  botHandleForSessionId,
  botSessionIdForHandle,
  isBotSessionId,
  notePartnerSessions,
  type Bot,
  type BotLimit,
} from '@/lib/bots';
import { isBotResetSupported } from '@/lib/botReset';
import { isSessionRestorableAfterArchive } from '../sessionArchived';
import { BecomePartnerDialog } from './BecomePartnerDialog';
import { RemoveBotDialog } from './RemoveBotDialog';

const mocks = vi.hoisted(() => ({
  showToast: vi.fn(),
  botsState: {
    limit: { count: 2, max: 8 } as BotLimit | null,
    mainBot: { handle: 'main', display_name: 'Vibey', builtin: true } as Bot | null,
    displayName: (bot: Bot) => bot.display_name || 'Vibey',
    afterWrite: vi.fn(),
  },
  projects: [{ id: 'proj_avibe', display_name: 'avibe' }],
  api: {
    getBotRemovalCounts: vi.fn(),
    removeBot: vi.fn(),
  },
}));

vi.mock('../../../context/ApiContext', () => ({ useApi: () => mocks.api }));
vi.mock('../../../context/BotsContext', () => ({ useBots: () => mocks.botsState }));
vi.mock('../../../context/ToastContext', () => ({ useToast: () => ({ showToast: mocks.showToast }) }));
vi.mock('../../../context/WorkbenchProjectsContext', () => ({
  useWorkbenchProjectsTree: () => ({ projects: mocks.projects }),
}));

async function renderWithI18n(ui: React.ReactElement, lng: 'en' | 'zh' = 'en') {
  const i18n = createInstance();
  await i18n.init({
    lng,
    resources: { en: { translation: en }, zh: { translation: zh } },
    interpolation: { escapeValue: false },
  });
  return render(<I18nextProvider i18n={i18n}>{ui}</I18nextProvider>);
}

beforeEach(() => {
  mocks.showToast.mockReset();
  mocks.api.getBotRemovalCounts.mockReset().mockResolvedValue({
    waits: 0,
    stoppedCommands: 0,
    groups: 0,
    direct: 0,
    topics: 0,
  });
  mocks.api.removeBot.mockReset().mockResolvedValue(undefined);
  mocks.botsState.limit = { count: 2, max: 8 };
  notePartnerSessions([]);
});

afterEach(() => {
  cleanup();
  notePartnerSessions([]);
});

describe('BecomePartnerDialog', () => {
  it('explains the Project move when the chat stands in a Project, and no-Project copy otherwise', async () => {
    const { rerender } = await renderWithI18n(
      <BecomePartnerDialog session={{ id: 'sesabc1234567', project_id: 'proj_avibe' }} onOpenChange={vi.fn()} />,
    );
    expect(screen.getByText(/It moves from “avibe” to your Bots/)).toBeTruthy();

    const i18n = createInstance();
    await i18n.init({ lng: 'en', resources: { en: { translation: en } }, interpolation: { escapeValue: false } });
    rerender(
      <I18nextProvider i18n={i18n}>
        <BecomePartnerDialog session={{ id: 'sesabc1234567', project_id: null }} onOpenChange={vi.fn()} />
      </I18nextProvider>,
    );
    expect(screen.getByText(/It appears among your Bots/)).toBeTruthy();
  });

  it('requires a non-empty name, submits trimmed name, toasts, and closes', async () => {
    const onBecome = vi.fn().mockResolvedValue(undefined);
    const onOpenChange = vi.fn();
    await renderWithI18n(
      <BecomePartnerDialog
        session={{ id: 'sesabc1234567', project_id: 'proj_avibe' }}
        onOpenChange={onOpenChange}
        onBecome={onBecome}
      />,
    );

    const confirmBtn = screen.getByRole('button', { name: 'Turn into a Bot' });
    fireEvent.click(confirmBtn);
    expect(screen.getByRole('alert').textContent).toContain('Give the Bot a name.');
    expect(onBecome).not.toHaveBeenCalled();

    const input = screen.getByPlaceholderText('e.g. Chief Security Officer');
    fireEvent.change(input, { target: { value: '  Designer  ' } });
    fireEvent.click(confirmBtn);

    await waitFor(() => expect(onBecome).toHaveBeenCalledWith('Designer'));
    expect(mocks.showToast).toHaveBeenCalledWith('Designer is a Bot now', 'success');
    expect(onOpenChange).toHaveBeenCalledWith(false);
  });

  it('raises stale count on bot_limit_reached, blocks Enter, and clears once room frees up', async () => {
    mocks.botsState.limit = { count: 7, max: 8 };
    const onBecome = vi.fn().mockRejectedValue(Object.assign(new Error('limit'), { code: 'bot_limit_reached' }));
    const i18n = createInstance();
    await i18n.init({
      lng: 'en',
      resources: { en: { translation: en }, zh: { translation: zh } },
      interpolation: { escapeValue: false },
    });
    const { rerender } = render(
      <I18nextProvider i18n={i18n}>
        <BecomePartnerDialog
          session={{ id: 'sesabc1234567', project_id: 'proj_avibe' }}
          onOpenChange={vi.fn()}
          onBecome={onBecome}
        />
      </I18nextProvider>,
    );

    const input = screen.getByPlaceholderText('e.g. Chief Security Officer');
    fireEvent.change(input, { target: { value: 'Designer' } });
    const confirmBtn = screen.getByRole('button', { name: 'Turn into a Bot' }) as HTMLButtonElement;
    fireEvent.click(confirmBtn);

    await waitFor(() => expect(screen.getByRole('status').textContent).toContain('8/8'));
    expect(confirmBtn.disabled).toBe(true);
    expect(mocks.botsState.afterWrite).toHaveBeenCalled();

    // Pressing Enter while blocked must not submit again.
    fireEvent.keyDown(input, { key: 'Enter' });
    expect(onBecome).toHaveBeenCalledTimes(1);

    // When a place is freed and BotsContext delivers a new limit object, refusal clears.
    mocks.botsState.limit = { count: 6, max: 8 };
    rerender(
      <I18nextProvider i18n={i18n}>
        <BecomePartnerDialog
          session={{ id: 'sesabc1234567', project_id: 'proj_avibe' }}
          onOpenChange={vi.fn()}
          onBecome={onBecome}
        />
      </I18nextProvider>,
    );
    expect(screen.queryByRole('status')).toBeNull();
    expect(confirmBtn.disabled).toBe(false);
  });

  it('shows approved fallback copy for generic server faults and server text for known bot_* codes', async () => {
    const onBecome = vi.fn().mockRejectedValueOnce(new Error('Request failed: /api/bots/from-chat (500)'));
    const { unmount } = await renderWithI18n(
      <BecomePartnerDialog
        session={{ id: 'sesabc1234567', project_id: null }}
        onOpenChange={vi.fn()}
        onBecome={onBecome}
      />,
    );

    fireEvent.change(screen.getByPlaceholderText('e.g. Chief Security Officer'), { target: { value: 'Designer' } });
    fireEvent.click(screen.getByRole('button', { name: 'Turn into a Bot' }));

    await waitFor(() => expect(screen.getByRole('alert').textContent).toContain('It did not work. Try again.'));
    unmount();

    const onCoded = vi.fn().mockRejectedValueOnce(
      Object.assign(new Error('Only Vibey topics can become Bots.'), { code: 'bot_backend_unsupported' }),
    );
    await renderWithI18n(
      <BecomePartnerDialog
        session={{ id: 'sesabc1234567', project_id: null }}
        onOpenChange={vi.fn()}
        onBecome={onCoded}
      />,
    );
    fireEvent.change(screen.getByPlaceholderText('e.g. Chief Security Officer'), { target: { value: 'Designer' } });
    fireEvent.click(screen.getByRole('button', { name: 'Turn into a Bot' }));

    await waitFor(() =>
      expect(screen.getByRole('alert').textContent).toContain('Only Vibey topics can become Bots.'),
    );
  });
});

describe('RemoveBotDialog for a partner promoted from an ordinary chat', () => {
  it('explains returning to its old Project when project_name is present', async () => {
    const bot = {
      handle: 'designer',
      display_name: 'Designer',
      session_id: 'sesabc1234567',
      from_chat: { title: 'Mobile interaction design', project_name: 'avibe' },
    } as Bot;
    await renderWithI18n(<RemoveBotDialog bot={bot} open onOpenChange={vi.fn()} />, 'en');
    expect(
      screen.getByText(/It goes back to “avibe” as the topic “Mobile interaction design”/),
    ).toBeTruthy();
  });

  it('explains returning to no Project when its old Project is gone', async () => {
    const bot = {
      handle: 'designer',
      display_name: 'Designer',
      session_id: 'sesabc1234567',
      from_chat: { title: 'Mobile interaction design', project_name: null },
    } as Bot;
    await renderWithI18n(<RemoveBotDialog bot={bot} open onOpenChange={vi.fn()} />, 'en');
    expect(
      screen.getByText(/It goes back to being the topic “Mobile interaction design”, in no Project/),
    ).toBeTruthy();
  });
});

describe('kept Session id partner helpers', () => {
  it('recognizes a promoted chat kept id while on the roster and releases it once removed', () => {
    const keptId = 'sesabc1234567';
    expect(isBotSessionId(keptId)).toBe(false);
    expect(botHandleForSessionId(keptId)).toBeNull();
    expect(botSessionIdForHandle('designer')).toBe('ses_designer');

    notePartnerSessions([
      { handle: 'designer', display_name: 'Designer', session_id: keptId } as Bot,
    ]);

    expect(isBotSessionId(keptId)).toBe(true);
    expect(botHandleForSessionId(keptId)).toBe('designer');
    expect(botSessionIdForHandle('designer')).toBe(keptId);
    expect(isBotResetSupported({ id: keptId, agent_backend: 'vibey' }, [])).toBe(true);
    expect(
      isSessionRestorableAfterArchive({
        id: keptId,
        agent_backend: 'vibey',
        native_session_id: 'nat1',
        status: 'active',
        visibility: 'foreground',
      } as Parameters<typeof isSessionRestorableAfterArchive>[0]),
    ).toBe(false);

    // Once removed from Bots, the kept ID returns to ordinary chat behavior immediately.
    notePartnerSessions([]);
    expect(isBotSessionId(keptId)).toBe(false);
    expect(botHandleForSessionId(keptId)).toBeNull();
    expect(botSessionIdForHandle('designer')).toBe('ses_designer');
    expect(isBotResetSupported({ id: keptId, agent_backend: 'vibey' }, [])).toBe(false);
  });
});
