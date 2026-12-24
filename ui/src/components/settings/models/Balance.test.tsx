// @vitest-environment jsdom
// What 余额 says about a reading: never more than the host told, and never a sum.
import { act, cleanup, render, renderHook, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { createInstance } from 'i18next';
import * as React from 'react';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import en from '../../../i18n/en.json';
import zh from '../../../i18n/zh.json';
import { RelayBalance, SourceBalance } from './Balance';
import { formatMoney, keyExpiry, limitLeftPct } from './balanceProjection';
import { modelsApi } from './modelsApi';
import { readyRegion } from './regionRead';
import type { AccountBalance, BalanceAccount, BalanceSource, BalanceSummary, Source, UsageReport } from './types';
import { useBalance, type BalanceRead } from './useBalance';

const i18n = createInstance();
void i18n.use(initReactI18next).init({
  lng: 'zh', fallbackLng: 'en', resources: { en: { translation: en }, zh: { translation: zh } }, interpolation: { escapeValue: false },
});

const NOW = Date.parse('2026-12-24T12:00:00Z');
const at = (minutes: number) => new Date(NOW + minutes * 60_000).toISOString();

const wallet = (over: Partial<AccountBalance> = {}): AccountBalance => ({
  currency: 'USD', amount: 128.4, topped_up: null, granted: null, daily_fall: 14.2, days_left: 9.9, state: 'ok', fetched_at: at(-5),
  source_ids: ['src_a'], ...over,
});
const key = (over: Partial<BalanceSource> = {}): BalanceSource => ({
  source_id: 'src_a', display_name: 'Key A', vendor: 'openai', state: 'ok', error_key: null, fetched_at: at(-5), basis: 'balance', limits: [],
  expires_at: null, expiry_known: false, currency: 'USD', today_spend: 0, month_spend: 12.5, ...over,
});
const relay = (over: Partial<BalanceAccount> = {}): BalanceAccount => ({
  id: 'bal_0000000000000001', kind: 'relay', host: 'relay.example.com', display_name: null, state: 'ok', error_key: null, fetched_at: at(-5),
  balances: [wallet()], sources: [key()], ...over,
});
const summaryOf = (account: BalanceAccount, unsupported: string[] = []): BalanceSummary => ({
  refresh_interval_seconds: 300, accounts: [account], unsupported,
});
const balanceRead = (summary: BalanceSummary, over: Partial<BalanceRead> = {}): BalanceRead => ({
  read: readyRegion(summary), summary, refreshing: false, failed: false, answered: null, refresh: vi.fn(async () => undefined), ...over,
});
const wrap = (node: React.ReactNode) => render(<I18nextProvider i18n={i18n}>{node}</I18nextProvider>);
const showRelay = (account: BalanceAccount, over: Partial<BalanceRead> = {}, onOpenSource = vi.fn()) => {
  const read = balanceRead(summaryOf(account), over);
  const sources = [{ id: 'src_a', models: [{ id: 'gpt-a' }, { id: 'gpt-old', retired: true }, { id: 'gpt-b' }] }] as unknown as Source[];
  wrap(<RelayBalance account={account} balance={read} sources={sources} onOpenSource={onOpenSource} now={NOW} />);
  return { read, onOpenSource };
};

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.useRealTimers();
});

describe('balance projection', () => {
  it.each([
    [128.4, 'USD', '$128.40'], [0, 'USD', '$0'], [0.001, 'USD', '<$0.01'], [-2.5, 'USD', '-$2.50'], [86.4, 'CNY', '¥86.40'],
  ])('writes %s %s in its own currency', (value, currency, expected) => {
    expect(formatMoney(value, currency, 'en')).toBe(expected);
  });

  it('reads a limit as left percent: a spent one is 0, a sliver is never 0, a passed reset is full, none is unlimited', () => {
    const limit = { period: '5h' as const, limit: 10, used: 10, remaining: 0, resets_at: at(60) };
    expect(limitLeftPct({ ...limit, used_pct: 100 }, NOW)).toBe(0);
    expect(limitLeftPct({ ...limit, used_pct: 99.9 }, NOW)).toBe(1);
    expect(limitLeftPct({ ...limit, used_pct: 100, resets_at: at(-1) }, NOW)).toBe(100);
    expect(limitLeftPct({ ...limit, limit: null, used_pct: null }, NOW)).toBeNull();
  });

  it('claims 「never expires」 only when the host said so', () => {
    expect(keyExpiry(key(), NOW)).toBeNull();
    expect(keyExpiry(key({ expiry_known: true }), NOW)).toEqual({ kind: 'never' });
    expect(keyExpiry(key({ expiry_known: true, expires_at: at(60 * 24 * 5) }), NOW)).toMatchObject({ kind: 'soon', days: 5 });
    expect(keyExpiry(key({ expiry_known: true, expires_at: at(-1) }), NOW)?.kind).toBe('past');
  });
});

describe('RelayBalance', () => {
  it('MH-BALANCE-007: says the balance and whole days rounded down, and who draws on it', async () => {
    const { onOpenSource } = showRelay(relay());
    expect(screen.getByText('余额 $128.40，约够 9 天。')).toBeTruthy();
    expect(screen.getByText('relay.example.com')).toBeTruthy();
    const row = screen.getByRole('button', { name: /Key A/ });
    expect(within(row).getByText('gpt-a 等 2 个')).toBeTruthy();
    expect(within(row).getByText('今天 $0')).toBeTruthy();
    expect(within(row).getByText('近 30 天 $12.50')).toBeTruthy();
    expect(screen.queryByText('到期')).toBeNull();
    await userEvent.click(row);
    expect(onOpenSource).toHaveBeenCalledWith('src_a');
  });

  it('writes different balances beside each other, never their sum, and no days', () => {
    showRelay(relay({ balances: [wallet(), wallet({ amount: 7.5, source_ids: ['src_b'] })] }));
    expect(screen.getByText('余额 $128.40、$7.50。')).toBeTruthy();
  });

  it.each([
    [{ days_left: null, daily_fall: null }, '余额 $128.40。', false],
    [{ days_left: 2.9 }, '余额 $128.40，约够 2 天。', true],
    [{ days_left: 0.4 }, '余额 $128.40，不够一天。', true],
    [{ amount: -3, days_left: null }, '余额 -$3.00。', true],
  ])('balance %j reads %s', (over, text, low) => {
    showRelay(relay({ balances: [wallet(over)] }));
    expect(screen.getByText(text).className.includes('text-destructive-ink')).toBe(low);
  });

  it('a read that failed keeps the figure with its age, and the button asks again', async () => {
    const { read } = showRelay(relay({
      state: 'stale', error_key: 'models.balance.error.unavailable', fetched_at: at(-180),
      balances: [wallet({ state: 'stale' })], sources: [key({ state: 'stale', error_key: 'models.balance.error.unavailable' })],
    }));
    expect(screen.getByText('没查到余额，下面是 3 小时前的数字。')).toBeTruthy();
    expect(screen.getByText('$128.40')).toBeTruthy();
    expect(screen.getByText('没查到，还是 3 小时前的数字')).toBeTruthy();
    await userEvent.click(screen.getByRole('button', { name: '重新查询' }));
    expect(read.refresh).toHaveBeenCalledTimes(1);
  });

  it('one key that answers does not make the wallet of a refused one new', async () => {
    const { read } = showRelay(relay({
      balances: [wallet({ state: 'stale', fetched_at: at(-3 * 24 * 60) })],
      sources: [
        key({ state: 'stale', error_key: 'models.balance.error.refused', fetched_at: at(-3 * 24 * 60), today_spend: 6 }),
        key({ source_id: 'src_b', display_name: 'Key B', basis: 'key_limit', limits: [
          { period: '1d', limit: 10, used: 10, remaining: 0, used_pct: 100, resets_at: at(-1) },
        ] }),
        key({ source_id: 'src_c', display_name: 'Key C', state: 'stale', error_key: 'models.balance.error.malformed', fetched_at: at(-120), limits: [
          { period: '7d', limit: 10, used: 1, remaining: 9, used_pct: 10, resets_at: null },
        ] }),
      ],
    }));
    // Said aloud, it carries no age: that would be read out again every minute.
    await userEvent.click(screen.getByRole('button', { name: '重新查询' }));
    expect(screen.getByRole('status').textContent).toBe('暂时查不到还剩多少');
    // Nor do its limits: each key kept from before says how old it is.
    expect(screen.getAllByText(/^没查到，还是/).map((line) => line.textContent)).toEqual(['没查到，还是 2 小时前的数字']);
    expect(screen.getByText('没查到余额，下面是 3 天前的数字。')).toBeTruthy();
    expect(screen.getByText('3 天前读的')).toBeTruthy();
    expect(screen.getByText('$128.40')).toBeTruthy();
    const refused = screen.getByRole('button', { name: /Key A/ });
    expect(within(refused).getByText('供应商拒绝了这把密钥')).toBeTruthy();
    expect(within(refused).queryByText('今天 $6.00')).toBeNull();
    // A limit whose reset has passed says that, not the amount it had before.
    expect(screen.getByText('已重置，等待刷新')).toBeTruthy();
    expect(screen.queryByText('已用 $10.00，共 $10.00')).toBeNull();
    expect(read.refresh).toHaveBeenCalledTimes(1);
  });

  it('a relay whose only key is refused says so beside its old figures', () => {
    showRelay(relay({
      state: 'stale', error_key: 'models.balance.error.refused', balances: [wallet({ state: 'stale' })],
      sources: [key({ state: 'stale', error_key: 'models.balance.error.refused' })],
    }));
    expect(screen.getByText('供应商拒绝了这把密钥')).toBeTruthy();
  });

  it('a relay that tells neither a balance nor a limit says only that', () => {
    showRelay(relay({ balances: [], sources: [key({ basis: 'plan' })] }));
    expect(screen.getByText('中转站没有报余额。')).toBeTruthy();
  });

  it('a key with limits shows each one and no wallet; one refused key says so on its own row', () => {
    showRelay(relay({
      balances: [],
      sources: [
        key({ basis: 'key_limit', expiry_known: true, limits: [
          { period: '5h', limit: 10, used: 10, remaining: 0, used_pct: 100, resets_at: at(60) },
          { period: '30d', limit: null, used: 55.5, remaining: null, used_pct: null, resets_at: null },
        ] }),
        key({ source_id: 'src_b', display_name: 'Key B', state: 'error', error_key: 'models.balance.error.refused', basis: null, today_spend: null, month_spend: null }),
      ],
    }));
    expect(screen.getByText('中转站只报了这些密钥的限额，没有报余额。')).toBeTruthy();
    expect(screen.getByText('已用完')).toBeTruthy();
    expect(screen.getByText('1 小时后恢复')).toBeTruthy();
    expect(screen.getAllByRole('meter')).toHaveLength(1);
    expect(screen.getByText('不限，已用 $55.50')).toBeTruthy();
    expect(screen.getByText('不过期')).toBeTruthy();
    expect(within(screen.getByRole('button', { name: /Key B/ })).getByText('供应商拒绝了这把密钥')).toBeTruthy();
  });
});

describe('SourceBalance', () => {
  const month = (sources: object[]) => vi.fn(async () => ({ sources }) as unknown as UsageReport);

  it('MH-BALANCE-008: a direct source names its parts in its own currency beside its list-price use', async () => {
    const account = relay({
      kind: 'direct', host: 'api.deepseek.com', display_name: 'DeepSeek',
      balances: [wallet({ currency: 'CNY', amount: 86.4, topped_up: 80, granted: 6.4, daily_fall: 38.4, days_left: 2.2 })],
    });
    const openUsage = vi.fn();
    wrap(<SourceBalance sourceId="src_a" balance={balanceRead(summaryOf(account))} now={NOW} onOpenUsage={openUsage}
      readMonth={month([{ source_id: 'src_a', api_cost_usd: 118.2, excluded_tokens: 5 }])} />);
    expect(screen.getByText(/余额 ¥86.40，约够 2 天。/)).toBeTruthy();
    expect(screen.getByText('最近平均每天掉 ¥38.40。')).toBeTruthy();
    expect(screen.getByText('¥80.00')).toBeTruthy();
    expect(screen.getByText('¥6.40')).toBeTruthy();
    const used = await screen.findByRole('button', { name: /近 30 天用了约 \$118.20（按标价估，不是账单）.*部分用量暂无价格/ });
    await userEvent.click(used);
    expect(openUsage).toHaveBeenCalled();
  });

  it('a plan that tells only shares shows them without amounts, and no word of a balance', async () => {
    const account = relay({
      kind: 'direct', host: 'open.bigmodel.cn', display_name: 'Zhipu', balances: [],
      sources: [key({ basis: 'plan', currency: null, today_spend: null, month_spend: null, limits: [
        { period: '5h', limit: null, used: null, remaining: null, used_pct: 30, resets_at: at(60) },
      ] })],
    });
    const { container } = wrap(<SourceBalance sourceId="src_a" balance={balanceRead(summaryOf(account))} now={NOW} readMonth={month([])} />);
    expect(screen.getByText('70% 剩余')).toBeTruthy();
    expect(screen.getByText('1 小时后重置')).toBeTruthy();
    await screen.findByText(/近 30 天用了约 \$0/);
    expect(container.textContent).not.toMatch(/余额|共 |不限/);
  });

  it('what a plan says after a failed read or a new one speaks of no relay and no balance', async () => {
    const plan = (over: Partial<BalanceAccount>, source: Partial<BalanceSource> = {}) => relay({
      kind: 'direct', host: 'open.bigmodel.cn', display_name: 'Zhipu', balances: [],
      sources: [key({ basis: 'plan', currency: null, limits: [
        { period: '5h', limit: null, used: null, remaining: null, used_pct: 38, resets_at: null },
        { period: '7d', limit: null, used: null, remaining: null, used_pct: 100, resets_at: null },
      ], ...source })], ...over,
    });
    const show = (account: BalanceAccount) => wrap(<SourceBalance sourceId="src_a" balance={balanceRead(summaryOf(account))} now={NOW} readMonth={month([])} />);
    const fresh = show(plan({}));
    await userEvent.click(screen.getByRole('button', { name: '重新查询' }));
    expect(screen.getByRole('status').textContent).toBe('5 小时限额 62% 剩余、每周限额 已用完');
    expect(screen.getByRole('region', { name: '这把密钥' })).toBeTruthy();
    fresh.unmount();
    const refused = { state: 'stale', error_key: 'models.balance.error.refused', fetched_at: at(-180) } as const;
    const { container } = show(plan(refused, refused));
    await userEvent.click(screen.getByRole('button', { name: '重新查询' }));
    expect(screen.getByRole('status').textContent).toBe('供应商拒绝了这把密钥');
    expect(screen.getAllByText('没查到，还是 3 小时前的数字')).toHaveLength(1);
    await screen.findByText(/近 30 天用了约/);
    expect(container.textContent).not.toMatch(/余额|中转站/);
  });

  it('an empty second currency is left out, and does not make a full balance look low', async () => {
    const account = relay({
      kind: 'direct', host: 'api.deepseek.com', display_name: 'DeepSeek',
      balances: [wallet({ currency: 'CNY', amount: 86.4, days_left: null, daily_fall: null }), wallet({ currency: 'USD', amount: 0, days_left: null, daily_fall: null })],
    });
    wrap(<SourceBalance sourceId="src_a" balance={balanceRead(summaryOf(account))} now={NOW} readMonth={month([])} />);
    expect(screen.getByText('余额 ¥86.40。').className).toContain('text-foreground');
    await screen.findByText(/近 30 天用了约/);
  });

  it('a refused key and a read that never arrived both say so', async () => {
    const account = relay({
      kind: 'direct', state: 'stale', error_key: 'models.balance.error.refused', balances: [wallet({ state: 'stale' })],
      sources: [key({ state: 'stale', error_key: 'models.balance.error.refused' })],
    });
    const view = wrap(<SourceBalance sourceId="src_a" balance={balanceRead(summaryOf(account))} now={NOW} readMonth={month([])} />);
    expect(screen.getByText('供应商拒绝了这把密钥')).toBeTruthy();
    await screen.findByText(/近 30 天用了约/);
    view.unmount();
    const read = { ...balanceRead(summaryOf(account)), summary: null, failed: true };
    wrap(<SourceBalance sourceId="src_a" balance={read} readMonth={month([])} />);
    expect(screen.getByText('暂时查不到还剩多少')).toBeTruthy();
    await userEvent.click(screen.getByRole('button', { name: '重新查询' }));
    expect(read.refresh).toHaveBeenCalledTimes(1);
  });

  it.each([
    [{ api_cost_usd: 42.75, api_cost_lower_bound: true, excluded_tokens: 9 }, '近 30 天至少用了 $42.75（按标价估，不是账单）', true],
    [{ api_cost_usd: 0, api_cost_lower_bound: true, excluded_tokens: 9 }, '近 30 天的用量暂无价格。', false],
  ])('use without a price: %j', async (row, text, partly) => {
    wrap(<SourceBalance sourceId="src_x" balance={balanceRead(summaryOf(relay(), ['src_x']))} readMonth={month([{ source_id: 'src_x', ...row }])} />);
    expect((await screen.findByText(new RegExp(text.replace(/[$.()（）]/g, '\\$&')))).textContent?.includes('部分用量暂无价格')).toBe(partly);
  });

  it('waits for the first prices instead of saying there are none', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const report = (cost: number, excluded: number, pending: boolean) => ({
      pricing: { pending }, sources: [{ source_id: 'src_x', api_cost_usd: cost, excluded_tokens: excluded }],
    }) as unknown as UsageReport;
    const read = vi.fn<() => Promise<UsageReport>>().mockResolvedValueOnce(report(0, 9, true)).mockResolvedValue(report(4.2, 0, false));
    wrap(<SourceBalance sourceId="src_x" balance={balanceRead(summaryOf(relay(), ['src_x']))} readMonth={read} />);
    await act(async () => { await vi.advanceTimersByTimeAsync(100); });
    expect(read).toHaveBeenCalledTimes(1);
    expect(screen.queryByText(/近 30 天/)).toBeNull();
    await act(async () => { await vi.advanceTimersByTimeAsync(2_000); });
    expect(screen.getByText(/近 30 天用了约 \$4.20/)).toBeTruthy();
    await act(async () => { await vi.advanceTimersByTimeAsync(20_000); });
    expect(read).toHaveBeenCalledTimes(2);
  });

  it('a vendor that tells no balance says only that; an unknown source and a relay key say nothing', async () => {
    const read = balanceRead(summaryOf(relay(), ['src_x']));
    const view = wrap(<SourceBalance sourceId="src_x" balance={read} readMonth={month([])} />);
    expect(screen.getByText('Avibe 查不到这个供应商的余额。')).toBeTruthy();
    expect(screen.queryByRole('button', { name: '重新查询' })).toBeNull();
    expect(await screen.findByText(/近 30 天用了约 \$0/)).toBeTruthy();
    view.unmount();
    for (const id of ['src_unknown', 'src_a']) {
      expect(wrap(<SourceBalance sourceId={id} balance={read} readMonth={month([])} />).container.textContent).toBe('');
      cleanup();
    }
  });
});

describe('useBalance', () => {
  beforeEach(() => { vi.useFakeTimers({ shouldAdvanceTime: true }); });

  it('reads only while shown, again while a host is still being asked, and every five minutes', async () => {
    const pending = { ...summaryOf(relay()), pending: ['bal_0000000000000001'] };
    const get = vi.spyOn(modelsApi, 'getBalance').mockResolvedValueOnce(pending).mockResolvedValue(summaryOf(relay()));
    const { rerender, result } = renderHook(({ active }) => useBalance(active), { initialProps: { active: false } });
    await act(async () => { await vi.advanceTimersByTimeAsync(10 * 60_000); });
    expect(get).not.toHaveBeenCalled();
    rerender({ active: true });
    await waitFor(() => expect(get).toHaveBeenCalledTimes(1));
    await act(async () => { await vi.advanceTimersByTimeAsync(2_100); });
    expect(get).toHaveBeenCalledTimes(2);
    expect(result.current.summary?.pending).toBeUndefined();
    await act(async () => { await vi.advanceTimersByTimeAsync(5 * 60_000); });
    expect(get).toHaveBeenCalledTimes(3);
  });

  it('a new topic is read for at once, and answered only by that read', async () => {
    let land: (summary: BalanceSummary) => void = () => undefined;
    const get = vi.spyOn(modelsApi, 'getBalance').mockResolvedValueOnce(summaryOf(relay()))
      .mockReturnValueOnce(new Promise((resolve) => { land = resolve; }));
    const { rerender, result } = renderHook(({ topic }) => useBalance(true, topic), { initialProps: { topic: null as string | null } });
    await waitFor(() => expect(result.current.summary).not.toBeNull());
    rerender({ topic: 'bal_new' });
    expect(get).toHaveBeenCalledTimes(2);
    expect(result.current.answered).toBeNull();
    await act(async () => { land(summaryOf(relay({ id: 'bal_new' }))); });
    expect(result.current.answered).toBe('bal_new');
    expect(result.current.summary?.accounts[0].id).toBe('bal_new');
  });

  it('keeps the figures while it asks again and when that fails', async () => {
    vi.spyOn(modelsApi, 'getBalance').mockResolvedValue(summaryOf(relay()));
    let fail: (error: Error) => void = () => undefined;
    vi.spyOn(modelsApi, 'refreshBalance').mockReturnValue(new Promise((_resolve, reject) => { fail = reject; }));
    const { result } = renderHook(() => useBalance(true));
    await waitFor(() => expect(result.current.summary).not.toBeNull());
    let asking: Promise<void> = Promise.resolve();
    act(() => { asking = result.current.refresh(); });
    expect(result.current.refreshing).toBe(true);
    expect(result.current.summary?.accounts).toHaveLength(1);
    await act(async () => { fail(new Error('offline')); await asking; });
    expect(result.current).toMatchObject({ refreshing: false, failed: true });
    expect(result.current.summary?.accounts).toHaveLength(1);
  });
});
