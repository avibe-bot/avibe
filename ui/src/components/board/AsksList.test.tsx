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
  return (
    <div data-testid="route-probe" data-state={JSON.stringify(loc.state)}>
      {`${loc.pathname}${loc.search}`}
    </div>
  );
}

describe('AsksList view', () => {
  beforeEach(async () => {
    await i18n.changeLanguage('zh');
    mockApiFetch.mockReset();
    mockSendSessionMessage.mockReset();
    mockConnectWorkbenchEvents.mockClear();
  });

  afterEach(async () => {
    cleanup();
    await i18n.changeLanguage('zh');
  });

  it('renders all five groups as labelled lists in zh without 等你, links buttons/clear to subjects, and keeps a mounted live region', () => {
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
    expect(screen.getByRole('list', { name: '停着等' })).toBeTruthy();
    expect(screen.getByRole('list', { name: '今天' })).toBeTruthy();
    expect(screen.getByRole('list', { name: '不急' })).toBeTruthy();
    expect(screen.getByRole('list', { name: '看一眼' })).toBeTruthy();
    expect(screen.getByRole('list', { name: '你回过' })).toBeTruthy();
    expect(container.textContent).not.toContain('等你');

    // Quick-reply button and clear button are described by their row subject.
    const doBtn = screen.getByRole('button', { name: '做' });
    expect(doBtn.getAttribute('aria-describedby')).toBeTruthy();
    expect(document.getElementById(doBtn.getAttribute('aria-describedby')!)?.textContent).toBe('不急项');

    fireEvent.click(doBtn);
    expect(onAnswer).toHaveBeenCalledWith('w1', '做');
    expect(screen.queryByRole('button', { name: '我已删' })).toBeNull();
    expect(screen.getByText('你 刚刚 回过：我已删')).toBeTruthy();

    // Clicking the row opens the message.
    fireEvent.click(screen.getByText('阻塞项'));
    expect(onOpen).toHaveBeenCalledWith(expect.objectContaining({ message_id: 'b1' }));

    // Clicking clear calls onDismiss and is described by the row subject.
    const clearButtons = screen.getAllByRole('button', { name: '清掉' });
    expect(document.getElementById(clearButtons[0]!.getAttribute('aria-describedby')!)?.textContent).toBe('阻塞项');
    fireEvent.click(clearButtons[0]!);
    expect(onDismiss).toHaveBeenCalledWith('b1');

    // Always-mounted status live region carries the cleared announcement; undo button works.
    expect(screen.getByRole('status').textContent).toBe('清掉了「刚清掉的那条」');
    fireEvent.click(screen.getByRole('button', { name: '撤销' }));
    expect(onUndo).toHaveBeenCalledTimes(1);
  });

  it('renders empty state with an empty pre-mounted status live region and English copy cleanly', async () => {
    await i18n.changeLanguage('en');
    render(<AsksList groups={[]} now={NOW} />);
    expect(screen.getByText('For you')).toBeTruthy();
    expect(screen.getByText('Nothing for you')).toBeTruthy();
    expect(screen.getByRole('status').textContent).toBe('');
  });

  it('marks exiting rows inert instead of focusable', () => {
    const r1 = row({ message_id: 'm1', subject: '正在离开' });
    const { container } = render(
      <AsksList groups={groupAsks([r1], NOW)} exitingIds={new Set(['m1'])} now={NOW} />,
    );
    const exitingWrapper = container.querySelector('[inert]');
    expect(exitingWrapper).not.toBeNull();
    expect(exitingWrapper?.contains(screen.getByText('正在离开'))).toBe(true);
  });

  it('draws one muted truncated line at the end of rows above the undo foot in full and Bot lists (zh and en)', async () => {
    const r1 = row({ message_id: 'm1', subject: '待决事项' });
    const dismissed = row({ message_id: 'm_cleared', subject: '刚清掉的那条' });

    const { container, rerender } = render(
      <AsksList
        groups={groupAsks([r1], NOW)}
        lastDismissed={dismissed}
        truncated
        now={NOW}
      />,
    );

    const truncEl = container.querySelector('[data-asks-truncated]') as HTMLElement;
    const undoEl = container.querySelector('[data-asks-undo]') as HTMLElement;
    const rowEl = container.querySelector('[data-ask-id="m1"]') as HTMLElement;
    expect(truncEl).toBeTruthy();
    expect(truncEl.textContent).toBe('更早的没有列出');
    // At the end of rows (after the row) and above the undo foot.
    expect(Boolean(rowEl.compareDocumentPosition(truncEl) & Node.DOCUMENT_POSITION_FOLLOWING)).toBe(true);
    expect(Boolean(truncEl.compareDocumentPosition(undoEl) & Node.DOCUMENT_POSITION_FOLLOWING)).toBe(true);

    // Also renders in a Bot-scoped list and in English.
    await i18n.changeLanguage('en');
    rerender(
      <AsksList
        groups={groupAsks([r1], NOW)}
        bot={{ handle: 'pm', name: 'Product Manager', avatar: null }}
        lastDismissed={dismissed}
        truncated
        now={NOW}
      />,
    );
    expect(container.querySelector('[data-asks-truncated]')?.textContent).toBe('Earlier ones are not listed');

    // Absent when truncated is false.
    rerender(<AsksList groups={groupAsks([r1], NOW)} truncated={false} now={NOW} />);
    expect(container.querySelector('[data-asks-truncated]')).toBeNull();
  });
});

describe('AsksListContainer and AsksListPopover', () => {
  beforeEach(async () => {
    await i18n.changeLanguage('zh');
    mockApiFetch.mockReset();
    mockSendSessionMessage.mockReset();
    mockConnectWorkbenchEvents.mockClear();
  });

  afterEach(() => {
    cleanup();
  });

  it('makes zero requests and renders nothing by default when enabled is omitted', () => {
    const { container } = render(
      <MemoryRouter initialEntries={['/inbox']}>
        <AsksListContainer botHandle="pm" />
        <AsksListPopover open onOpenChange={() => {}} trigger={<button type="button">触发器</button>} />
      </MemoryRouter>,
    );
    expect(container.innerHTML).toBe('');
    expect(mockApiFetch).not.toHaveBeenCalled();
    expect(mockConnectWorkbenchEvents).not.toHaveBeenCalled();
  });

  it('renders nothing at all when enabled is true but server returns 404', async () => {
    mockApiFetch.mockResolvedValueOnce(jsonResponse({ error: 'not_found' }, 404));
    const { container } = render(
      <MemoryRouter initialEntries={['/inbox']}>
        <AsksListPopover open onOpenChange={() => {}} enabled trigger={<button type="button">触发器</button>} />
      </MemoryRouter>,
    );
    await waitFor(() => expect(mockApiFetch).toHaveBeenCalledTimes(1));
    expect(container.innerHTML).toBe('');
  });

  it('moves focus to the next row after clear, to the restored row after undo, and navigates on click', async () => {
    const rev1 = '1'.repeat(64);
    const r1 = row({ message_id: 'm1', session_id: 'ses_1', subject: '第一条', revision: rev1, created_at: new Date(NOW - 60_000).toISOString() });
    const r2 = row({ message_id: 'm2', session_id: 'ses_2', subject: '第二条', created_at: new Date(NOW - 120_000).toISOString() });
    mockApiFetch
      .mockResolvedValueOnce(jsonResponse({ enabled: true, rows: [r1, r2], truncated: false }))
      .mockResolvedValueOnce(jsonResponse({ ok: true }))
      .mockResolvedValueOnce(jsonResponse({ ok: true }));

    render(
      <MemoryRouter initialEntries={['/inbox']}>
        <Routes>
          <Route path="/inbox" element={<AsksListContainer botHandle="pm" enabled />} />
          <Route path="/chat/:sessionId" element={<RouteProbe />} />
        </Routes>
      </MemoryRouter>,
    );

    await waitFor(() => expect(screen.getByText('第一条')).toBeTruthy());

    // Dismiss first row -> focus moves to second row's main button.
    const clearButtons = screen.getAllByRole('button', { name: '清掉' });
    fireEvent.click(clearButtons[0]!);
    await waitFor(() => {
      expect(document.activeElement?.getAttribute('data-ask-main')).toBe('m2');
    });

    // Undo -> focus moves to restored first row's main button.
    fireEvent.click(screen.getByRole('button', { name: '撤销' }));
    await waitFor(() => {
      expect(document.activeElement?.getAttribute('data-ask-main')).toBe('m1');
    });

    // Clicking the row navigates to /chat/<sid>?msg=<mid> with boardReply state for an unanswered expects=reply ask with revision.
    fireEvent.click(screen.getByText('第一条'));
    await waitFor(() => expect(screen.getByTestId('route-probe').textContent).toBe('/chat/ses_1?msg=m1'));
    expect(JSON.parse(screen.getByTestId('route-probe').getAttribute('data-state') || 'null')).toEqual({
      boardReply: {
        sessionId: 'ses_1',
        messageId: 'm1',
        subject: '第一条',
        revision: rev1,
      },
    });
  });

  it('does not attach boardReply router state when opening a read-only, already-answered, or revisionless row', async () => {
    const readRow = row({
      message_id: 'r1',
      session_id: 'ses_read',
      subject: '看一眼消息',
      expects: 'read',
      revision: 'r'.repeat(64),
    });
    const answeredRow = row({
      message_id: 'a1',
      session_id: 'ses_ans',
      subject: '已回复消息',
      expects: 'reply',
      answered_at: new Date(NOW - 30_000).toISOString(),
      revision: 'a'.repeat(64),
    });
    const noRevisionRow = row({
      message_id: 'n1',
      session_id: 'ses_norev',
      subject: '没有版本的消息',
      expects: 'reply',
      answered_at: null,
      revision: null,
    });
    mockApiFetch
      .mockResolvedValueOnce(jsonResponse({ enabled: true, rows: [readRow, answeredRow, noRevisionRow], truncated: false }))
      .mockResolvedValueOnce(jsonResponse({ ok: true }));

    const { unmount } = render(
      <MemoryRouter initialEntries={['/inbox']}>
        <Routes>
          <Route path="/inbox" element={<AsksListContainer botHandle="pm" enabled />} />
          <Route path="/chat/:sessionId" element={<RouteProbe />} />
        </Routes>
      </MemoryRouter>,
    );

    await waitFor(() => expect(screen.getByText('看一眼消息')).toBeTruthy());
    fireEvent.click(screen.getByText('看一眼消息'));
    await waitFor(() => expect(screen.getByTestId('route-probe').textContent).toBe('/chat/ses_read?msg=r1'));
    expect(JSON.parse(screen.getByTestId('route-probe').getAttribute('data-state') || 'null')).toBeNull();
    unmount();

    mockApiFetch.mockResolvedValueOnce(jsonResponse({ enabled: true, rows: [answeredRow], truncated: false }));
    const { unmount: unmount2 } = render(
      <MemoryRouter initialEntries={['/inbox']}>
        <Routes>
          <Route path="/inbox" element={<AsksListContainer botHandle="pm" enabled />} />
          <Route path="/chat/:sessionId" element={<RouteProbe />} />
        </Routes>
      </MemoryRouter>,
    );

    await waitFor(() => expect(screen.getByText('已回复消息')).toBeTruthy());
    fireEvent.click(screen.getByText('已回复消息'));
    await waitFor(() => expect(screen.getByTestId('route-probe').textContent).toBe('/chat/ses_ans?msg=a1'));
    expect(JSON.parse(screen.getByTestId('route-probe').getAttribute('data-state') || 'null')).toBeNull();
    unmount2();

    mockApiFetch.mockResolvedValueOnce(jsonResponse({ enabled: true, rows: [noRevisionRow], truncated: false }));
    render(
      <MemoryRouter initialEntries={['/inbox']}>
        <Routes>
          <Route path="/inbox" element={<AsksListContainer botHandle="pm" enabled />} />
          <Route path="/chat/:sessionId" element={<RouteProbe />} />
        </Routes>
      </MemoryRouter>,
    );

    await waitFor(() => expect(screen.getByText('没有版本的消息')).toBeTruthy());
    fireEvent.click(screen.getByText('没有版本的消息'));
    await waitFor(() => expect(screen.getByTestId('route-probe').textContent).toBe('/chat/ses_norev?msg=n1'));
    expect(JSON.parse(screen.getByTestId('route-probe').getAttribute('data-state') || 'null')).toBeNull();
  });

  it('shows inline error line and returns focus to the tapped button when quick-reply send fails', async () => {
    const r1 = row({ message_id: 'm1', session_id: 'ses_1', subject: '发不出去的那条', buttons: ['做', '不做'] });
    mockApiFetch.mockResolvedValueOnce(jsonResponse({ enabled: true, rows: [r1], truncated: false }));
    mockSendSessionMessage.mockRejectedValueOnce(new Error('network down'));

    render(
      <MemoryRouter initialEntries={['/inbox']}>
        <AsksListContainer botHandle="pm" enabled />
      </MemoryRouter>,
    );

    await waitFor(() => expect(screen.getByRole('button', { name: '做' })).toBeTruthy());
    fireEvent.click(screen.getByRole('button', { name: '做' }));

    await waitFor(() => {
      expect(screen.getByRole('alert').textContent).toBe('没发出去，再点一次');
    });
    const restoredBtn = screen.getByRole('button', { name: '做' });
    expect(document.activeElement).toBe(restoredBtn);
  });

  it('renders action-specific failure copy in zh and en above the undo line', async () => {
    const r1 = row({ message_id: 'm1', subject: '测试行' });
    const { rerender } = render(
      <AsksList groups={groupAsks([r1], NOW)} actionError={{ messageId: 'm1', action: 'dismiss' }} now={NOW} />,
    );
    expect(screen.getByRole('alert').textContent).toBe('没清掉，再点一次');

    rerender(
      <AsksList
        groups={[]}
        lastDismissed={r1}
        actionError={{ messageId: 'm1', action: 'undo' }}
        now={NOW}
      />,
    );
    expect(screen.getByRole('alert').textContent).toBe('没撤销，再点一次');

    await i18n.changeLanguage('en');
    rerender(
      <AsksList groups={groupAsks([r1], NOW)} actionError={{ messageId: 'm1', action: 'answer' }} now={NOW} />,
    );
    expect(screen.getByRole('alert').textContent).toBe('Not sent. Try again.');
    rerender(
      <AsksList groups={groupAsks([r1], NOW)} actionError={{ messageId: 'm1', action: 'dismiss' }} now={NOW} />,
    );
    expect(screen.getByRole('alert').textContent).toBe('Not cleared. Try again.');
    rerender(
      <AsksList groups={[]} lastDismissed={r1} actionError={{ messageId: 'm1', action: 'undo' }} now={NOW} />,
    );
    expect(screen.getByRole('alert').textContent).toBe('Not undone. Try again.');
  });

  it('renders 其他会话 找你 (zh) / From Other Sessions (en) without a Bot face and shows only null-lane asks when botHandle is null', async () => {
    const pmAsk = row({
      message_id: 'm_pm',
      lane_bot_handle: 'pm',
      bot_handle: 'pm',
      subject: '伙伴的事项',
    });
    const otherAsk = row({
      message_id: 'm_other',
      lane_bot_handle: null,
      bot_handle: null,
      session_title: '刷新线上 CDN 缓存',
      subject: '清理生产 CDN 缓存',
    });
    mockApiFetch.mockResolvedValueOnce(
      jsonResponse({ enabled: true, rows: [pmAsk, otherAsk], truncated: false }),
    );

    const { container, rerender } = render(
      <MemoryRouter initialEntries={['/inbox']}>
        <AsksListContainer botHandle={null} enabled />
      </MemoryRouter>,
    );

    await waitFor(() => expect(screen.getByText('清理生产 CDN 缓存')).toBeTruthy());
    expect(screen.getByRole('heading', { level: 2 }).textContent).toBe('其他会话 找你');
    expect(screen.queryByText('伙伴的事项')).toBeNull();
    expect(screen.getByText('刷新线上 CDN 缓存')).toBeTruthy();
    // No Bot face in the header for 其他会话.
    expect(container.querySelector('header img, header [data-bot-face]')).toBeNull();
    expect(container.querySelector('header')?.children.length).toBe(1);

    await i18n.changeLanguage('en');
    rerender(
      <MemoryRouter initialEntries={['/inbox']}>
        <AsksListContainer botHandle={null} enabled />
      </MemoryRouter>,
    );
    expect(screen.getByRole('heading', { level: 2 }).textContent).toBe('From Other Sessions');
    await i18n.changeLanguage('zh');
  });

  it('threads truncated from GET /api/inbox/envelopes to both the full list and a Bot list', async () => {
    const pmAsk = row({ message_id: 'm_pm', lane_bot_handle: 'pm', subject: '截断列表里的事项' });
    mockApiFetch
      .mockResolvedValueOnce(jsonResponse({ enabled: true, rows: [pmAsk], truncated: true }))
      .mockResolvedValueOnce(jsonResponse({ enabled: true, rows: [pmAsk], truncated: true }));

    const { unmount } = render(
      <MemoryRouter initialEntries={['/inbox']}>
        <AsksListContainer enabled />
      </MemoryRouter>,
    );
    await waitFor(() => expect(screen.getByText('更早的没有列出')).toBeTruthy());
    unmount();

    render(
      <MemoryRouter initialEntries={['/inbox']}>
        <AsksListContainer botHandle="pm" enabled />
      </MemoryRouter>,
    );
    await waitFor(() => expect(screen.getByText('更早的没有列出')).toBeTruthy());
  });
});
