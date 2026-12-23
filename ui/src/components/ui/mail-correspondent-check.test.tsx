/* @vitest-environment jsdom */

import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import i18next from 'i18next';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';

import type { ApiContextType, MailCheckCard } from '@/context/ApiContext';
import { ApiContext } from '@/context/apiContextInstance';
import { MailChecksContext, type MailChecksState } from '@/context/MailChecksContext';
import { ToastContext } from '@/context/ToastContext';
import enLocale from '@/i18n/en.json';
import zhLocale from '@/i18n/zh.json';

import { MailCorrespondentCheck, MailCorrespondentCheckView } from './mail-correspondent-check';
import { VaultApprovalFloat } from './vault-chat-requests';
import { VaultPendingRequests } from './vault-pending-requests';

const i18n = i18next.createInstance();

beforeAll(async () => {
  await i18n.use(initReactI18next).init({
    lng: 'en',
    fallbackLng: 'en',
    resources: {
      en: { translation: enLocale },
      zh: { translation: zhLocale },
    },
    interpolation: { escapeValue: false },
  });
});

beforeEach(() => {
  // Stub clipboard paths so tests never touch the live macOS clipboard.
  Object.defineProperty(navigator, 'clipboard', {
    configurable: true,
    value: { writeText: vi.fn().mockResolvedValue(undefined), readText: vi.fn().mockResolvedValue('') },
  });
  Object.defineProperty(document, 'execCommand', {
    configurable: true,
    value: vi.fn().mockReturnValue(false),
  });
});

afterEach(async () => {
  cleanup();
  window.localStorage.clear();
  await i18n.changeLanguage('en');
  vi.clearAllMocks();
});

const makeCheck = (over: Partial<MailCheckCard> = {}): MailCheckCard => ({
  instance_id: 'inst-harbor',
  key_id: 'key-1',
  address: 'harbor.avibe.email',
  cause: 'key',
  can_confirm: true,
  state: 'open',
  letters: 2,
  placed_at: '2026-12-23T06:00:00Z',
  answered_at: null,
  bot: { handle: 'release', session_id: 'ses_release', name: 'Release lead' },
  ...over,
});

const wrap = (node: React.ReactNode, ctx?: Partial<MailChecksState>) => {
  const value: MailChecksState = {
    enabled: true,
    checks: [],
    openChecks: [],
    pendingByInstance: {},
    noticeByInstance: {},
    refresh: vi.fn(),
    answer: vi.fn().mockResolvedValue(undefined),
    ...ctx,
  };
  return (
    <MemoryRouter>
      <I18nextProvider i18n={i18n}>
        <ApiContext.Provider value={{} as ApiContextType}>
          <ToastContext.Provider value={{ showToast: vi.fn() }}>
            <MailChecksContext.Provider value={value}>{node}</MailChecksContext.Provider>
          </ToastContext.Provider>
        </ApiContext.Provider>
      </I18nextProvider>
    </MemoryRouter>
  );
};

describe('MailCorrespondentCheckView', () => {
  it.each(['en', 'zh'] as const)('renders open key/moved, >100 letters, can_confirm=false, kept, and blocked (incl. 14d expiry) in %s', async (lng) => {
    await i18n.changeLanguage(lng);
    const onAnswer = vi.fn();

    // Key changed, 2 letters
    const openKey = makeCheck({ cause: 'key', letters: 2 });
    const { rerender, container } = render(
      wrap(<MailCorrespondentCheckView check={openKey} onAnswer={onAnswer} />),
    );
    expect(screen.getByRole('region')).toBeTruthy();
    expect(container.querySelector('a')).toBeNull(); // Address is never a link.
    const addrNode = screen.getByText('harbor.avibe.email');
    expect(addrNode.tagName).toBe('SPAN');
    expect(addrNode.className).toContain('break-all');
    expect(screen.getByText(lng === 'en' ? 'Is this still the same correspondent?' : '还是原来的对方吗？')).toBeTruthy();
    expect(screen.getByText(lng === 'en' ? '2 letters are waiting.' : '2 封信在等你。')).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: lng === 'en' ? /Yes, keep writing/ : /是，继续收发/ }));
    expect(onAnswer).toHaveBeenCalledWith(
      { instance_id: 'inst-harbor', key_id: 'key-1', address: 'harbor.avibe.email', cause: 'key' },
      'yes',
    );

    // Moved cause + >100 letters
    rerender(wrap(<MailCorrespondentCheckView check={makeCheck({ cause: 'moved', letters: 101 })} onAnswer={onAnswer} />));
    expect(screen.getByText(lng === 'en' ? 'More than 100 letters are waiting.' : '100 多封信在等你。')).toBeTruthy();
    expect(screen.getByText(lng === 'en' ? /now leads to another Avibe/ : /现在指向另一台 Avibe/)).toBeTruthy();

    // can_confirm: false -> reused key sentence and ONLY No, block button
    rerender(wrap(<MailCorrespondentCheckView check={makeCheck({ can_confirm: false, letters: 1 })} onAnswer={onAnswer} />));
    expect(
      screen.getByText(
        lng === 'en'
          ? /uses a mail key again that it had already replaced\. That can't be confirmed\./
          : /又用回了已经换掉的邮件钥匙，这种情况没法确认。/,
      ),
    ).toBeTruthy();
    expect(screen.queryByRole('button', { name: lng === 'en' ? /Yes, keep writing/ : /是，继续收发/ })).toBeNull();
    expect(screen.getByRole('button', { name: lng === 'en' ? /No, block/ : /不是，拦下/ })).toBeTruthy();

    // Kept (1 letter)
    rerender(wrap(<MailCorrespondentCheckView check={makeCheck({ state: 'kept', letters: 1, answered_at: '2026-12-23T06:10:00Z' })} />));
    expect(screen.getByText(lng === 'en' ? 'Confirmed. 1 letter was released.' : '已确认，1 封信已放行。')).toBeTruthy();

    // Blocked within 14 days vs 14 days later
    const answeredAt = '2026-12-01T00:00:00Z';
    rerender(wrap(
      <MailCorrespondentCheckView
        check={makeCheck({ state: 'blocked', letters: 3, answered_at: answeredAt })}
        nowMs={Date.parse('2026-12-10T00:00:00Z')}
        onAnswer={onAnswer}
      />,
    ));
    expect(
      screen.getByText(
        lng === 'en'
          ? "Blocked. They won't be told. 3 letters are kept for 14 days."
          : '已拦下，对方不会收到通知。3 封信先留着，14 天后删除。',
      ),
    ).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: lng === 'en' ? /Allow again/ : /改回继续收发/ }));
    expect(onAnswer).toHaveBeenLastCalledWith(
      { instance_id: 'inst-harbor', key_id: 'key-1', address: 'harbor.avibe.email', cause: 'key' },
      'allow_again',
    );

    rerender(wrap(
      <MailCorrespondentCheckView
        check={makeCheck({ state: 'blocked', letters: 3, answered_at: answeredAt })}
        nowMs={Date.parse('2026-12-15T00:00:00Z')}
      />,
    ));
    expect(screen.getByText(lng === 'en' ? "Blocked. They won't be told." : '已拦下，对方不会收到通知。')).toBeTruthy();
  });

  it('disables both buttons while busy and renders 409 and 503 notices', () => {
    const check = makeCheck();
    const { rerender } = render(
      wrap(<MailCorrespondentCheckView check={check} busyAnswer="yes" notice="changed" />),
    );
    expect(screen.getByRole('alert').textContent).toBe('It has changed since this was shown. Please look once more.');
    const yesBtn = screen.getByRole('button', { name: /Yes, keep writing/ });
    const noBtn = screen.getByRole('button', { name: /No, block/ });
    expect((yesBtn as HTMLButtonElement).disabled).toBe(true);
    expect((noBtn as HTMLButtonElement).disabled).toBe(true);
    expect(yesBtn.getAttribute('aria-busy')).toBe('true');

    rerender(wrap(<MailCorrespondentCheckView check={check} busyAnswer={null} notice="later" />));
    expect(screen.getByRole('alert').textContent).toBe("This can't be confirmed right now. Try again later.");
    expect((screen.getByRole('button', { name: /Yes, keep writing/ }) as HTMLButtonElement).disabled).toBe(false);
    expect((screen.getByRole('button', { name: /No, block/ }) as HTMLButtonElement).disabled).toBe(false);
  });

  it('integrates with VaultPendingRequests (Inbox count, subtitle, bot link) and VaultApprovalFloat (bar + fallback dialog)', () => {
    const check = makeCheck({ letters: 2 });
    const answer = vi.fn().mockResolvedValue(undefined);
    window.localStorage.setItem('avibe.inbox.pending-requests-fold.v1', JSON.stringify({ state: 'open' }));

    const inboxView = render(
      wrap(
        <VaultPendingRequests surface="inbox" requests={[]} mailChecks={[check]} onSettled={vi.fn()} />,
        { checks: [check], openChecks: [check], answer },
      ),
    );
    expect(screen.getByText('Waiting for you.')).toBeTruthy();
    expect(screen.getByText('1')).toBeTruthy();
    expect(screen.getByText('Release lead')).toBeTruthy();
    expect(screen.getByText('harbor.avibe.email').tagName).toBe('SPAN');
    inboxView.unmount();

    const onFocusMailCheck = vi.fn().mockReturnValue(false);
    render(
      wrap(
        <VaultApprovalFloat
          offscreen={[]}
          pending={[]}
          onResolved={vi.fn()}
          offscreenMailChecks={[check]}
          pendingMailChecks={[check]}
          onFocusMailCheck={onFocusMailCheck}
        />,
        { checks: [check], openChecks: [check], answer },
      ),
    );
    fireEvent.click(screen.getByRole('button', { name: /A correspondent needs your confirmation/ }));
    expect(onFocusMailCheck).toHaveBeenCalledWith(check);
    const dialog = screen.getByRole('dialog');
    expect(dialog).toBeTruthy();
    expect(within(dialog).getByRole('region', { name: 'Is this still the same correspondent?' })).toBeTruthy();
  });

  it('uses shared MailChecksContext state so chat and inbox cards stay in sync', () => {
    const check = makeCheck();
    const answer = vi.fn().mockResolvedValue(undefined);
    render(
      wrap(
        <div>
          <MailCorrespondentCheck check={check} surface="chat" />
          <MailCorrespondentCheck check={check} surface="inbox" />
        </div>,
        {
          checks: [check],
          openChecks: [check],
          pendingByInstance: { 'inst-harbor': 'no' },
          answer,
        },
      ),
    );
    const buttons = screen.getAllByRole('button');
    expect(buttons).toHaveLength(4);
    for (const btn of buttons) {
      expect((btn as HTMLButtonElement).disabled).toBe(true);
    }
  });

  it('ignores a touch/pointer click whose press began on another question, another correspondent, or another button', () => {
    // Real browsers send the click of a tap to whatever element lies under the lifted finger
    // (verified in Chromium). Each answer counts only when the press began on the same button
    // of the same question; keyboard / assistive clicks (`detail === 0`) always count.
    const k2 = makeCheck({ key_id: 'key-2' });
    const k3 = makeCheck({ key_id: 'key-3', cause: 'moved' });
    const other = makeCheck({ instance_id: 'inst-other', key_id: 'key-9', address: 'other.avibe.email' });
    const blockedA = makeCheck({ instance_id: 'inst-harbor', key_id: 'key-2', state: 'blocked', answered_at: '2026-12-23T06:05:00Z' });
    const blockedB = makeCheck({ instance_id: 'inst-other', key_id: 'key-9', address: 'other.avibe.email', state: 'blocked', answered_at: '2026-12-23T06:05:00Z' });
    const answer = vi.fn().mockResolvedValue(undefined);
    const yes = () => screen.getByRole('button', { name: /Yes, keep writing/ });
    const no = () => screen.getByRole('button', { name: /No, block/ });

    const { rerender } = render(wrap(<MailCorrespondentCheck check={k2} surface="inbox" />, { answer }));
    // Finger down on Yes for K2, then card changes to K3 or another correspondent slides in above.
    for (const next of [k3, other]) {
      const prevBtn = yes();
      fireEvent.pointerDown(prevBtn);
      rerender(wrap(<MailCorrespondentCheck check={next} surface="inbox" />, { answer }));
      expect(prevBtn.isConnected).toBe(false);
      fireEvent.click(yes(), { detail: 1 });
      expect(answer).not.toHaveBeenCalled();
    }

    // Finger down on No, lifted over Yes on the SAME question -> ignored.
    fireEvent.pointerDown(no());
    fireEvent.click(yes(), { detail: 1 });
    expect(answer).not.toHaveBeenCalled();

    // Finger down on No for `other`, then card changes to `k2` -> ignored.
    fireEvent.pointerDown(no());
    rerender(wrap(<MailCorrespondentCheck check={k2} surface="inbox" />, { answer }));
    fireEvent.click(no(), { detail: 1 });
    expect(answer).not.toHaveBeenCalled();

    // Keyboard or assistive click (`detail === 0`) always counts; normal same-button tap counts.
    fireEvent.click(yes(), { detail: 0 });
    expect(answer).toHaveBeenCalledTimes(1);
    fireEvent.pointerDown(yes());
    fireEvent.click(yes(), { detail: 1 });
    expect(answer).toHaveBeenCalledTimes(2);

    // Same guard for "Allow again" on blocked records.
    rerender(wrap(<MailCorrespondentCheck check={blockedA} surface="chat" />, { answer }));
    fireEvent.pointerDown(screen.getByRole('button', { name: /Allow again/ }));
    rerender(wrap(<MailCorrespondentCheck check={blockedB} surface="chat" />, { answer }));
    fireEvent.click(screen.getByRole('button', { name: /Allow again/ }), { detail: 1 });
    expect(answer).toHaveBeenCalledTimes(2);
    fireEvent.pointerDown(screen.getByRole('button', { name: /Allow again/ }));
    fireEvent.click(screen.getByRole('button', { name: /Allow again/ }), { detail: 1 });
    expect(answer).toHaveBeenCalledTimes(3);

    // Holding a finger down for 3 seconds (> 2s) before the card changes and lifting still
    // rejects the click on the replacement question (the 2s window starts at lift, not press).
    vi.useFakeTimers();
    try {
      rerender(wrap(<MailCorrespondentCheck check={k2} surface="inbox" />, { answer }));
      fireEvent.pointerDown(yes());
      vi.advanceTimersByTime(3000);
      rerender(wrap(<MailCorrespondentCheck check={k3} surface="inbox" />, { answer }));
      fireEvent.pointerUp(yes());
      fireEvent.click(yes(), { detail: 1 });
      expect(answer).toHaveBeenCalledTimes(3);
    } finally {
      vi.useRealTimers();
    }
  });

  it('uses role="alert" for both 409 changed and 503 later notices', () => {
    const check = makeCheck();
    const { rerender } = render(
      wrap(<MailCorrespondentCheckView check={check} notice="changed" onAnswer={vi.fn()} />),
    );
    expect(screen.getByRole('alert').textContent).toBe('It has changed since this was shown. Please look once more.');

    rerender(wrap(<MailCorrespondentCheckView check={check} notice="later" onAnswer={vi.fn()} />));
    expect(screen.getByRole('alert').textContent).toBe("This can't be confirmed right now. Try again later.");
  });
});
