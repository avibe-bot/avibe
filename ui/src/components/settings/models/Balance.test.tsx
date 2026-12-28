// @vitest-environment jsdom
// What 余额 says about a reading: never more than the host told, and never a sum.
import { act, cleanup, render, renderHook, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { createInstance } from 'i18next';
import * as React from 'react';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import en from '../../../i18n/en.json';
import zh from '../../../i18n/zh.json';
import { DirectBalance, NoBalance, RelayBalance } from './Balance';
import { formatMoney, keyExpiry, limitLeftPct, resetClock, tightestLimit } from './balanceProjection';
import { BalancePage } from './BalancePage';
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
  currency: 'USD', amount: 128.4, topped_up: null, granted: null, daily_fall: 14.2, days_left: 9.9, pace_days: 7, state: 'ok', fetched_at: at(-5),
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

  it('of several used-up limits the last to come back counts, and one without a time is the last', () => {
    const spent = (period: '5h' | '7d' | '30d', resets_at: string | null) => ({ period, limit: 10, used: 10, remaining: 0, used_pct: 100, resets_at });
    const [soon, later, unknown] = [spent('5h', at(60)), spent('7d', at(600)), spent('30d', null)];
    const said = (...limits: BalanceSource['limits']) => tightestLimit(key({ limits }), NOW)?.period;
    expect([said(soon, later), said(later, soon)]).toEqual(['7d', '7d']);
    expect([said(soon, unknown), said(unknown, soon)]).toEqual(['30d', '30d']);
  });

  it('names a reset by the clock: today, tomorrow, a weekday, then a date', () => {
    const local = (day: number, hour: number) => new Date(2026, 11, day, hour, 30).getTime();
    const say = (day: number, hour: number) => resetClock(local(day, hour), local(21, 9), 'zh', (time) => `明天 ${time}`);
    expect([say(21, 21), say(22, 0), say(24, 8), say(30, 8)]).toEqual(['21:30', '明天 00:30', '周四 08:30', '12/30 08:30']);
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
    [{ days_left: null, daily_fall: null }, '余额 $128.40。'],
    [{ days_left: 2.9 }, '余额 $128.40，约够 2 天。'],
    [{ days_left: 0.4 }, '余额 $128.40，不够一天。'],
    [{ amount: -3, days_left: null }, '余额 -$3.00。'],
  ])('balance %j reads %s', (over, text) => {
    showRelay(relay({ balances: [wallet(over)] }));
    // As drawn: the sentence is quiet, however little is left.
    expect(screen.getByText(text).className).toContain('text-muted');
  });

  it('a read that failed keeps the figure with its age, and the button asks again', async () => {
    const { read } = showRelay(relay({
      state: 'stale', error_key: 'models.balance.error.unavailable', fetched_at: at(-180),
      balances: [wallet({ state: 'stale', fetched_at: at(-180) })],
      sources: [key({ state: 'stale', error_key: 'models.balance.error.unavailable', fetched_at: at(-180) })],
    }));
    // The amount stays in the sentence, in the words of the row that leads here.
    expect(screen.getByText('余额 $128.40，3 小时前的数字。')).toBeTruthy();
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
    expect(screen.getByText('余额 $128.40，3 天前的数字。')).toBeTruthy();
    expect(screen.queryByText('3 天前读的')).toBeNull();
    expect(screen.getByText('Key B 的密钥')).toBeTruthy();
    const refused = screen.getByRole('button', { name: /Key A/ });
    expect(within(refused).getByText('这把密钥被拒绝了')).toBeTruthy();
    expect(within(refused).queryByText('今天 $6.00')).toBeNull();
    // A limit whose reset has passed says that, not the amount it had before.
    expect(screen.getByText('已重置，等待刷新')).toBeTruthy();
    expect(read.refresh).toHaveBeenCalledTimes(1);
  });

  it('an old wallet beside a fresh one is a row with its age, and not in the sentence', () => {
    showRelay(relay({ balances: [wallet(), wallet({ amount: 42, state: 'stale', fetched_at: at(-3 * 24 * 60), source_ids: ['src_b'] })] }));
    expect(screen.getByText('余额 $128.40，约够 9 天。')).toBeTruthy();
    expect(screen.getByText('3 天前读的')).toBeTruthy();
    expect(screen.getByText('$42.00')).toBeTruthy();
  });

  it('a relay whose only key is refused says so beside its old figures', () => {
    showRelay(relay({
      state: 'stale', error_key: 'models.balance.error.refused', balances: [wallet({ state: 'stale' })],
      sources: [key({ state: 'stale', error_key: 'models.balance.error.refused' })],
    }));
    expect(screen.getByText('这把密钥被拒绝了')).toBeTruthy();
  });

  it('a relay that refused every key at the first read says which on the rows, not in the head', () => {
    const no = { state: 'error', error_key: 'models.balance.error.refused', fetched_at: null, basis: null } as const;
    showRelay(relay({ ...no, balances: [], sources: [key(no), key({ ...no, source_id: 'src_b', display_name: 'Key B' })] } as Partial<BalanceAccount>));
    expect(screen.getByText('暂时查不到还剩多少')).toBeTruthy();
    expect(screen.getAllByText('这把密钥被拒绝了')).toHaveLength(2);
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
    expect(screen.getByText(`${resetClock(NOW + 60 * 60_000, NOW, 'zh', (time) => `明天 ${time}`)} 恢复`)).toBeTruthy();
    expect(screen.queryByText(/共 \$/)).toBeNull();
    expect(screen.getAllByRole('meter')).toHaveLength(1);
    expect(screen.getByText('不限，已用 $55.50')).toBeTruthy();
    expect(screen.getByText('不过期')).toBeTruthy();
    expect(within(screen.getByRole('button', { name: /Key B/ })).getByText('这把密钥被拒绝了')).toBeTruthy();
  });
});

describe('a balance on its own page', () => {
  const month = (sources: object[]) => vi.fn(async () => ({ sources }) as unknown as UsageReport);
  const direct = (over: Partial<BalanceAccount> = {}) => relay({
    kind: 'direct', host: 'api.deepseek.com', display_name: 'DeepSeek',
    balances: [wallet({ currency: 'CNY', amount: 86.4, topped_up: 80, granted: 6.4, daily_fall: 38.4, days_left: 2.2 })], ...over,
  });
  const showDirect = (account: BalanceAccount, use: object[] = [], openUsage = vi.fn()) => {
    const read = balanceRead(summaryOf(account));
    return { read, openUsage, ...wrap(<DirectBalance account={account} balance={read} now={NOW} onOpenUsage={openUsage} readMonth={month(use)} />) };
  };
  const row = (name: string) => screen.getByText(name).closest('div[class*="min-h-12"], button')!.textContent;

  it('MH-BALANCE-008: a provider names its parts in its own currency, one row each, and its list-price use', async () => {
    const { openUsage } = showDirect(direct({ balances: [
      wallet({ currency: 'CNY', amount: 86.4, topped_up: 80, granted: 6.4, days_left: 2.2, daily_fall: 38.4 }),
      wallet({ currency: 'USD', amount: 12, topped_up: 12, granted: 0, days_left: null, daily_fall: null }),
    ] }), [{ source_id: 'src_a', api_cost_usd: 118.2, excluded_tokens: 0 }]);
    expect(screen.getByRole('heading', { name: 'DeepSeek' })).toBeTruthy();
    expect(screen.getByText('余额 ¥86.40，约够 2 天。近 7 天平均每天掉 ¥38.40。')).toBeTruthy();
    expect([row('总余额'), row('充值的'), row('赠送的'), row('另一个币种的余额')]).toEqual([
      '总余额¥86.40', '充值的¥80.00', '赠送的¥6.40', '另一个币种的余额$12.00',
    ]);
    const used = await screen.findByRole('button', { name: /近 30 天用了/ });
    expect(used.textContent).toBe('近 30 天用了约 $118.20（按标价估）');
    await userEvent.click(used);
    expect(openUsage).toHaveBeenCalled();
  });

  it.each([[6, '近 7 天平均每天掉 ¥38.40。'], [5.9, '最近平均每天掉 ¥38.40。'], [undefined, '最近平均每天掉 ¥38.40。']])('after %s days of readings the fall reads %s', async (days, text) => {
    const { container } = showDirect(direct({ balances: [wallet({ currency: 'CNY', amount: 86.4, daily_fall: 38.4, days_left: 2.2, pace_days: days })] }));
    expect(container.textContent).toContain(`余额 ¥86.40，约够 2 天。${text}`);
    await screen.findByText('近 30 天用了');
  });

  it('in English the two sentences keep a space between them', async () => {
    await i18n.changeLanguage('en');
    showDirect(direct());
    expect(screen.getByText('¥86.40 left, about 2 days. It fell ¥38.40 a day on average over the last 7 days.')).toBeTruthy();
    await screen.findByText('Used in 30 days');
    await i18n.changeLanguage('zh');
  });

  it('a plan that tells only shares shows them without amounts, and no word of a balance or a relay', async () => {
    const limits = [
      { period: '5h' as const, limit: null, used: null, remaining: null, used_pct: 38, resets_at: at(60) },
      { period: '7d' as const, limit: null, used: null, remaining: null, used_pct: 100, resets_at: null },
    ];
    const plan = (over: Partial<BalanceAccount> = {}, source: Partial<BalanceSource> = {}) => direct({
      host: 'open.bigmodel.cn', display_name: 'Zhipu', balances: [], sources: [key({ basis: 'plan', currency: null, limits, ...source })], ...over,
    });
    const fresh = showDirect(plan());
    expect(screen.getByText('62% 剩余')).toBeTruthy();
    // Under the name stands the limit that ends first; a plan's windows are the plan's, not the key's.
    expect(screen.getByText('每周 已用完。')).toBeTruthy();
    expect(screen.getByText('套餐')).toBeTruthy();
    await userEvent.click(screen.getByRole('button', { name: '重新查询' }));
    expect(screen.getByRole('status').textContent).toBe('5 小时 62% 剩余、每周 已用完');
    fresh.unmount();
    const refused = { state: 'stale', error_key: 'models.balance.error.refused', fetched_at: at(-180) } as const;
    const { container } = showDirect(plan(refused, refused));
    await userEvent.click(screen.getByRole('button', { name: '重新查询' }));
    expect(screen.getByRole('status').textContent).toBe('这把密钥被拒绝了');
    expect(screen.getAllByText('没查到，还是 3 小时前的数字')).toHaveLength(1);
    await screen.findByText('近 30 天用了');
    expect(container.textContent).not.toMatch(/余额|中转站/);
  });

  it('a cap of the key is the key\'s, and says when it is reset', async () => {
    const capped = key({ basis: 'key_limit', limits: [{ period: '1d', limit: 100, used: 25, remaining: 75, used_pct: 25, resets_at: at(60) }] });
    showDirect(direct({ host: 'openrouter.ai', display_name: 'OpenRouter', balances: [], sources: [capped] }));
    const clock = resetClock(NOW + 60 * 60_000, NOW, 'zh', (time) => `明天 ${time}`);
    expect(screen.getByText(`每天 75% 剩余，${clock} 重置。`)).toBeTruthy();
    expect(screen.getByText('这把密钥')).toBeTruthy();
    await screen.findByText('近 30 天用了');
  });

  it('a used-up limit and one without a cap read as part of the sentence, in English too', async () => {
    await i18n.changeLanguage('en');
    showDirect(direct({ balances: [], sources: [key({ basis: 'key_limit', limits: [
      { period: '7d', limit: 10, used: 10, remaining: 0, used_pct: 100, resets_at: null },
      { period: 'total', limit: null, used: 25.5, remaining: null, used_pct: null, resets_at: null },
    ] })] }));
    expect(screen.getByText('Weekly used up.')).toBeTruthy();
    await userEvent.click(screen.getByRole('button', { name: 'Ask again' }));
    expect(screen.getByRole('status').textContent).toBe('Weekly used up, Total limit unlimited, $25.50 used');
    await screen.findByText('Used in 30 days');
    await i18n.changeLanguage('zh');
  });

  it('a provider that answers with nothing says so, and one without any cap leaves the line out', async () => {
    const nothing = showDirect(direct({ balances: [], sources: [key()] }));
    expect(screen.getByText('Avibe 查不到这个供应商的余额。')).toBeTruthy();
    await userEvent.click(screen.getByRole('button', { name: '重新查询' }));
    expect(screen.getByRole('status').textContent).toBe('Avibe 查不到这个供应商的余额。');
    nothing.unmount();
    const { container } = showDirect(direct({ balances: [], sources: [key({ basis: 'key_limit', limits: [
      { period: 'total', limit: null, used: 25.5, remaining: null, used_pct: null, resets_at: null },
    ] })] }));
    expect(container.querySelector('header p')).toBeNull();
    await screen.findByText('近 30 天用了');
  });

  it('an empty second currency is left out', async () => {
    showDirect(direct({ balances: [wallet({ currency: 'CNY', amount: 86.4, days_left: null, daily_fall: null }), wallet({ currency: 'USD', amount: 0 })] }));
    expect(screen.getByText('余额 ¥86.40。')).toBeTruthy();
    expect(screen.queryByText('另一个币种的余额')).toBeNull();
    await screen.findByText('近 30 天用了');
  });

  it.each([
    [{ api_cost_usd: 42.75, api_cost_lower_bound: true, excluded_tokens: 9 }, '近 30 天用了部分用量暂无价格约 $42.75（按标价估）'],
    [{ api_cost_usd: 42.75, api_cost_lower_bound: true, excluded_tokens: 0 }, '近 30 天用了至少 $42.75（按标价估）'],
    [{ api_cost_usd: 0, api_cost_lower_bound: true, excluded_tokens: 9 }, '近 30 天用了暂无价格'],
  ])('use without a price: %j', async (use, text) => {
    showDirect(direct(), [{ source_id: 'src_a', ...use }]);
    expect((await screen.findByRole('button', { name: /近 30 天用了/ })).textContent).toBe(text);
  });

  it.each([
    ['xai', null, '这个供应商不提供余额查询。'],
    ['xai', 'https://relay.example.com/v1', 'Avibe 查不到这个供应商的余额。'],
    ['siliconflow', null, 'Avibe 查不到这个供应商的余额。'],
  ])('%s at %s says %s and its use, which leads nowhere', async (vendor, base_url, text) => {
    const source = { id: 'src_x', display_name: 'xAI', vendor, base_url, models: [] } as unknown as Source;
    wrap(<NoBalance source={source} readMonth={month([{ source_id: 'src_x', api_cost_usd: 42.75, excluded_tokens: 0 }])} />);
    expect(screen.getByText(text)).toBeTruthy();
    expect(await screen.findByText('约 $42.75（按标价估）')).toBeTruthy();
    expect(screen.queryByRole('button')).toBeNull();
  });

  it('waits for the first prices instead of saying there are none', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const report = (cost: number, excluded: number, pending: boolean) => ({
      pricing: { pending }, sources: [{ source_id: 'src_x', api_cost_usd: cost, excluded_tokens: excluded }],
    }) as unknown as UsageReport;
    const read = vi.fn<() => Promise<UsageReport>>().mockResolvedValueOnce(report(0, 9, true)).mockResolvedValue(report(4.2, 0, false));
    wrap(<NoBalance source={{ id: 'src_x', display_name: 'X', vendor: 'xai', base_url: null } as unknown as Source} readMonth={read} />);
    await act(async () => { await vi.advanceTimersByTimeAsync(100); });
    expect(read).toHaveBeenCalledTimes(1);
    expect(screen.queryByText(/近 30 天/)).toBeNull();
    await act(async () => { await vi.advanceTimersByTimeAsync(2_000); });
    expect(screen.getByText('约 $4.20（按标价估）')).toBeTruthy();
    await act(async () => { await vi.advanceTimersByTimeAsync(20_000); });
    expect(read).toHaveBeenCalledTimes(2);
  });

  const Where = () => { const location = useLocation(); return <output data-testid="where">{`${location.pathname}${location.search}`}</output>; };
  const openPage = (id: string) => wrap(
    <MemoryRouter initialEntries={[`/balance/${id}`]}>
      <Routes><Route path="/balance/:id" element={<BalancePage />} /><Route path="*" element={null} /></Routes>
      <Where />
    </MemoryRouter>,
  );

  it('MH-BALANCE-012: the address opens a relay, and a source on it leads to that source', async () => {
    vi.spyOn(modelsApi, 'getBalance').mockResolvedValue(summaryOf(relay()));
    vi.spyOn(modelsApi, 'listSources').mockResolvedValue([{ id: 'src_a', models: [{ id: 'gpt-a' }] }] as unknown as Source[]);
    openPage('bal_0000000000000001');
    const heading = await screen.findByRole('heading', { name: '中转站' });
    await waitFor(() => expect(document.activeElement).toBe(heading));
    expect(screen.getByText('用这个中转站的来源')).toBeTruthy();
    await userEvent.click(await screen.findByRole('button', { name: /Key A/ }));
    expect(screen.getByTestId('where').textContent).toBe('/settings/models?source=src_a');
  });

  it('a provider without a balance is found again after its first read failed', async () => {
    vi.spyOn(modelsApi, 'getBalance').mockResolvedValue({ ...summaryOf(relay()), unsupported: ['src_x'] });
    vi.spyOn(modelsApi, 'refreshBalance').mockResolvedValue({ ...summaryOf(relay()), unsupported: ['src_x'] });
    vi.spyOn(modelsApi, 'getUsageSummary').mockResolvedValue({ sources: [] } as unknown as UsageReport);
    vi.spyOn(modelsApi, 'listSources').mockRejectedValueOnce(new Error('offline'))
      .mockResolvedValue([{ id: 'src_x', display_name: 'xAI', vendor: 'xai', base_url: null, models: [] }] as unknown as Source[]);
    openPage('src_x');
    await userEvent.click(await screen.findByRole('button', { name: '重新查询' }));
    expect(await screen.findByRole('heading', { name: 'xAI' })).toBeTruthy();
    expect(screen.getByText('这个供应商不提供余额查询。')).toBeTruthy();
  });

  it('a plan that ends while its page is open leaves the provider without a balance', async () => {
    const plan = direct({ balances: [], sources: [key({ source_id: 'src_x', basis: 'plan', limits: [{ period: '5h', limit: null, used: null, remaining: null, used_pct: 38, resets_at: null }] })] });
    vi.spyOn(modelsApi, 'getBalance').mockResolvedValue(summaryOf(plan));
    vi.spyOn(modelsApi, 'refreshBalance').mockResolvedValue({ refresh_interval_seconds: 300, accounts: [], unsupported: ['src_x'] });
    vi.spyOn(modelsApi, 'getUsageSummary').mockResolvedValue({ sources: [] } as unknown as UsageReport);
    vi.spyOn(modelsApi, 'listSources').mockResolvedValue([{ id: 'src_x', display_name: 'Zhipu', vendor: 'zhipuai', base_url: null, models: [] }] as unknown as Source[]);
    openPage(plan.id);
    expect(screen.getByText('加载中...')).toBeTruthy();
    await userEvent.click(await screen.findByRole('button', { name: '重新查询' }));
    expect(await screen.findByText('Avibe 查不到这个供应商的余额。')).toBeTruthy();
  });

  it('a plan that begins is shown at the address of its source', async () => {
    const plan = direct({ balances: [], sources: [key({ source_id: 'src_x', basis: 'plan', limits: [{ period: '5h', limit: null, used: null, remaining: null, used_pct: 38, resets_at: null }] })] });
    vi.spyOn(modelsApi, 'getBalance').mockResolvedValue(summaryOf(plan));
    vi.spyOn(modelsApi, 'getUsageSummary').mockResolvedValue({ sources: [] } as unknown as UsageReport);
    vi.spyOn(modelsApi, 'listSources').mockResolvedValue([]);
    openPage('src_x');
    expect(await screen.findByText('62% 剩余')).toBeTruthy();
  });

  it('an address that names nothing says so only after a read of its own, and offers another', async () => {
    let land: (summary: BalanceSummary) => void = () => undefined;
    vi.spyOn(modelsApi, 'getBalance').mockReturnValue(new Promise((resolve) => { land = resolve; }));
    vi.spyOn(modelsApi, 'listSources').mockResolvedValue([]);
    openPage('bal_gone');
    await act(async () => undefined);
    expect(screen.queryByText('暂时查不到还剩多少')).toBeNull();
    await act(async () => { land(summaryOf(relay())); });
    expect(await screen.findByText('暂时查不到还剩多少')).toBeTruthy();
    expect(screen.getByRole('button', { name: '重新查询' })).toBeTruthy();
    await userEvent.click(screen.getByRole('button', { name: /back|返回/i }));
    expect(screen.getByTestId('where').textContent).toBe('/agents');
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
