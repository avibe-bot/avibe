// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import i18n from '@/i18n';
import { groupAsks, type EnvelopeRow } from '@/lib/board';

import { AsksList } from './AsksList';
import { AsksListContainer, AsksListPopover } from './AsksListContainer';

const mockApiFetch = vi.hoisted(() => vi.fn());
const mockSendSessionMessage = vi.hoisted(() => vi.fn());
const mockConnectWorkbenchEvents = vi.hoisted(() => vi.fn(() => () => {}));

vi.mock('@/lib/apiFetch', () => ({
  apiFetch: (...args: unknown[]) => mockApiFetch(...args),
}));

vi.mock('@/context/ApiContext', () => ({
  useApi: () => ({
    connectWorkbenchEvents: mockConnectWorkbenchEvents,
    sendSessionMessage: mockSendSessionMessage,
  }),
}));

const NOW = Date.UTC(2026, 11, 20, 12, 0, 0);

function row(overrides: Partial<EnvelopeRow> = {}): EnvelopeRow {
  return {
    message_id: 'm1',
    session_id: 'ses_1',
    session_title: 'Android 发布签名',
    lane_bot_handle: 'pm',
    bot_handle: null,
    dispatched_by_session_id: null,
    dispatched_by_title: null,
    subject: 'Android 发布签名的密码改为保护档',
    expects: 'reply',
    when: 'blocked',
    created_at: new Date(NOW - 3 * 60 * 60_000).toISOString(),
    answered_at: null,
    buttons: [],
    chosen: null,
    ...overrides,
  };
}

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

function RouteProbe() {
  const loc = useLocation();
  return <div data-testid="route-probe">{`${loc.pathname}${loc.search}`}</div>;
}

describe('AsksList view', () => {
  beforeEach(async () => {
    await i18n.changeLanguage('zh');
    mockApiFetch.mockReset();
    mockSendSessionMessage.mockReset();
  });

  afterEach(async () => {
    cleanup();
    await i18n.changeLanguage('zh');
  });

  it('renders all five groups in zh without ever using 等你, plus buttons and answered fact', () => {
    const rows = [
      row({ message_id: 'b1', when: 'blocked', subject: '阻塞项' }),
      row({ message_id: 't1', when: 'today', bot_handle: 'pm', subject: '今天项' }),
      row({ message_id: 'w1', when: 'whenever', subject: '不急项', buttons: ['做', '不做'] }),
      row({ message_id: 'r1', expects: 'read', subject: '看一眼项' }),
      row({
        message_id: 'a1',
        when: 'today',
        subject: '已回项',
        answered_at: new Date(NOW - 20_000).toISOString(),
        chosen: '我已删',
        buttons: ['我已删', '先留着'],
      }),
    ];
    const onAnswer = vi.fn();
    const onDismiss = vi.fn();
    const onOpen = vi.fn();
    const onUndo = vi.fn();

    const { container } = render(
      <AsksList
        groups={groupAsks(rows, NOW)}
        bot={{ handle: 'pm', name: '产品伙伴', avatar: null }}
        lastDismissed={row({ message_id: 'cleared', subject: '刚清掉的那条' })}
        now={NOW}
        onOpen={onOpen}
        onAnswer={onAnswer}
        onDismiss={onDismiss}
        onUndo={onUndo}
      />,
    );

    expect(screen.getByText('产品伙伴 找你')).toBeTruthy();
    expect(screen.getByText('停着等')).toBeTruthy();
    expect(screen.getByText('今天')).toBeTruthy();
    expect(screen.getByText('不急')).toBeTruthy();
    expect(screen.getByText('看一眼')).toBeTruthy();
    expect(screen.getByText('你回过')).toBeTruthy();
    expect(container.textContent).not.toContain('等你');

    // Quick-reply buttons show on unanswered row and stay hidden on answered row.
    fireEvent.click(screen.getByRole('button', { name: '做' }));
    expect(onAnswer).toHaveBeenCalledWith('w1', '做');
    expect(screen.queryByRole('button', { name: '我已删' })).toBeNull();
    expect(screen.getByText('你 刚刚 回过：我已删')).toBeTruthy();

    // Clicking the row opens the message.
    fireEvent.click(screen.getByText('阻塞项'));
    expect(onOpen).toHaveBeenCalledWith(expect.objectContaining({ message_id: 'b1' }));

    // Clicking clear calls onDismiss.
    const clearButtons = screen.getAllByRole('button', { name: '清掉' });
    fireEvent.click(clearButtons[0]!);
    expect(onDismiss).toHaveBeenCalledWith('b1');

    // Undo footer renders and fires onUndo.
    expect(screen.getByText('清掉了「刚清掉的那条」')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: '撤销' }));
    expect(onUndo).toHaveBeenCalledTimes(1);
  });

  it('renders empty state and English working copy cleanly', async () => {
    await i18n.changeLanguage('en');
    render(<AsksList groups={[]} now={NOW} />);
    expect(screen.getByText('For you')).toBeTruthy();
    expect(screen.getByText('Nothing for you')).toBeTruthy();
  });
});

describe('AsksListContainer and AsksListPopover', () => {
  beforeEach(async () => {
    await i18n.changeLanguage('zh');
    mockApiFetch.mockReset();
    mockSendSessionMessage.mockReset();
  });

  afterEach(() => {
    cleanup();
  });

  it('renders nothing at all when session-whiteboard is off (404)', async () => {
    mockApiFetch.mockResolvedValueOnce(jsonResponse({ error: 'not_found' }, 404));
    const { container } = render(
      <MemoryRouter initialEntries={['/inbox']}>
        <AsksListPopover open onOpenChange={() => {}} trigger={<button type="button">触发器</button>} />
      </MemoryRouter>,
    );
    await waitFor(() => expect(mockApiFetch).toHaveBeenCalledTimes(1));
    expect(container.innerHTML).toBe('');
  });

  it('navigates to /chat/<sid>?msg=<mid> on row click and supports optimistic dismiss + undo', async () => {
    const r1 = row({ message_id: 'm_nav', session_id: 'ses_signing', subject: '签名的密码改为保护档' });
    mockApiFetch
      .mockResolvedValueOnce(jsonResponse({ enabled: true, rows: [r1], truncated: false }))
      .mockResolvedValueOnce(jsonResponse({ ok: true }))
      .mockResolvedValueOnce(jsonResponse({ ok: true }));

    render(
      <MemoryRouter initialEntries={['/inbox']}>
        <Routes>
          <Route path="/inbox" element={<AsksListContainer botHandle="pm" />} />
          <Route path="/chat/:sessionId" element={<RouteProbe />} />
        </Routes>
      </MemoryRouter>,
    );

    await waitFor(() => expect(screen.getByText('签名的密码改为保护档')).toBeTruthy());

    // Dismiss -> shows empty state + undo footer -> undo brings it back.
    fireEvent.click(screen.getByRole('button', { name: '清掉' }));
    expect(screen.getByText('没有事找你')).toBeTruthy();
    expect(screen.getByText('清掉了「签名的密码改为保护档」')).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: '撤销' }));
    await waitFor(() => expect(screen.getByText('签名的密码改为保护档')).toBeTruthy());

    // Clicking the row navigates to the chat message deep link.
    fireEvent.click(screen.getByText('签名的密码改为保护档'));
    await waitFor(() => expect(screen.getByTestId('route-probe').textContent).toBe('/chat/ses_signing?msg=m_nav'));
  });
});
