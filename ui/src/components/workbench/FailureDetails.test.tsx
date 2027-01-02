/** @vitest-environment jsdom */
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { createInstance } from 'i18next';
import { I18nextProvider, initReactI18next } from 'react-i18next';

import type { WorkbenchMessage } from '../../context/ApiContext';
import { InstanceAuthorizationContext } from '../../context/InstanceAuthorizationContext';
import { ToastProvider } from '../../context/ToastProvider';
import { DENIED_INSTANCE_CAPABILITIES } from '../../lib/sessionInfo';
import { isRetryableFailureNotice } from '../../lib/chatMessageTypes';
import zh from '../../i18n/zh.json';
import en from '../../i18n/en.json';
import { ApiCallError, modelsApi } from '../settings/models/modelsApi';
import type { TurnProvenance } from '../settings/models/types';
import { FailureDetails } from './FailureDetails';
import { resetFailureDetailsCache } from './failureDetailsReads';

const i18n = createInstance();
void i18n.use(initReactI18next).init({
  lng: 'zh', resources: { zh: { translation: zh }, en: { translation: en } }, interpolation: { escapeValue: false },
});
const notice = {
  id: 'notice', session_id: 'session', type: 'notify', author: 'agent', source: 'agent',
  text: '模型连接中断', content: {},
  metadata: { event: 'backend_failure', failure_id: 'failed', turn_id: 'turn-1' },
} as WorkbenchMessage;

const record = {
  contract_version: 1,
  turn_id: 'turn-1',
  ts: '2026-09-23T08:00:00Z',
  agent: 'opencode',
  requested_model_id: 'grok-4.6',
  outcome: 'failed_terminal',
  failed_attempts: [
    {
      source_id: 'src_a', configured_model_id: 'grok-4.6', channel: 'hub', reason: 'rate_limited', http_status: 429,
      upstream_detail: 'Rate limit reached: 60 requests per minute',
    },
  ],
  served: null,
  canceled_attempt: null,
  terminal_error: {
    source_id: 'src_b', configured_model_id: 'grok-4.6-beta', channel: 'hub',
    reason: 'invalid_parameter', stream_started: false, http_status: 400, upstream_error_code: 'model_not_found',
    upstream_detail: 'The model grok-4.6-beta does not exist',
  },
  model_supply_state: null,
  blockers: [{ source_id: 'src_c', model_id: 'grok-4.6', reason: 'source_missing' }],
} as unknown as TurnProvenance;

beforeEach(async () => {
  await i18n.changeLanguage('zh');
  vi.spyOn(modelsApi, 'listSources').mockResolvedValue([{ id: 'src_a', display_name: 'xAI 官方' }] as never);
});
afterEach(() => { cleanup(); vi.restoreAllMocks(); resetFailureDetailsCache(); });

function mount(message: WorkbenchMessage | WorkbenchMessage[] = notice, canManage = true, said?: string) {
  const authorization = {
    remote: true, instanceKind: null, instanceRole: null,
    capabilities: { ...DENIED_INSTANCE_CAPABILITIES, can_chat: true, can_manage_instance: canManage },
  };
  const messages = Array.isArray(message) ? message : [message];
  render(
    <I18nextProvider i18n={i18n}><ToastProvider>
      <InstanceAuthorizationContext.Provider value={authorization}>
        {messages.map((item) => <FailureDetails key={item.id} message={item} said={said ?? item.text ?? ''} />)}
      </InstanceAuthorizationContext.Provider>
    </ToastProvider></I18nextProvider>,
  );
}

describe('failed-turn upstream details', () => {
  it.each(['en', 'zh'])('keeps unlisted-model diagnostics behind the details toggle (%s)', async (language) => {
    await i18n.changeLanguage(language);
    vi.spyOn(modelsApi, 'getTurnProvenance').mockResolvedValue({
      ...record,
      requested_model_id: 'claude-regression-unlisted',
      outcome: 'exhausted',
      failed_attempts: [{
        source_id: 'src_a', configured_model_id: 'claude-regression-unlisted', channel: 'hub',
        reason: 'server_error', http_status: 503, upstream_detail: 'No available accounts',
      }],
      terminal_error: null,
      blockers: [{ source_id: 'src_b', model_id: 'claude-regression-unlisted', reason: 'cooldown' }],
    } as TurnProvenance);
    mount();
    const toggle = await screen.findByRole('button', { name: language === 'zh' ? '查看详情' : 'Show details' });
    expect(screen.queryByText('503')).toBeNull();
    expect(screen.queryByText('No available accounts')).toBeNull();
    fireEvent.click(toggle);
    expect(screen.getByText('xAI 官方 · claude-regression-unlisted')).toBeTruthy();
    expect(screen.getByText('503')).toBeTruthy();
    expect(screen.getByText('No available accounts')).toBeTruthy();
    expect(screen.getByText(/src_b · claude-regression-unlisted/)).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: language === 'zh' ? '收起详情' : 'Hide details' }));
    expect(screen.queryByText('No available accounts')).toBeNull();
  });

  it('stays hidden for a notice that is not a linked backend failure', () => {
    const read = vi.spyOn(modelsApi, 'getTurnProvenance');
    mount({ ...notice, metadata: { event: 'backend_failure' } } as WorkbenchMessage);
    expect(screen.queryByRole('button', { name: '查看详情' })).toBeNull();
    expect(read).not.toHaveBeenCalled();
  });

  it('does not read Model Hub provenance for a chat-only role', () => {
    const read = vi.spyOn(modelsApi, 'getTurnProvenance');
    mount({
      ...notice, metadata: { ...notice.metadata, local_error_detail: '[Errno 28] No space left on device' },
    } as WorkbenchMessage, false);
    expect(screen.queryByRole('button', { name: '查看详情' })).toBeNull();
    expect(read).not.toHaveBeenCalled();
  });

  it('shows a local diagnostic after a failed record read and after remounting', async () => {
    vi.spyOn(modelsApi, 'getTurnProvenance')
      .mockRejectedValue(new ApiCallError('provenance_unavailable', 'not found'));
    const diagnostic = '[Errno 28] No space left on device';
    const message = {
      ...notice, metadata: { ...notice.metadata, local_error_detail: diagnostic },
    } as WorkbenchMessage;
    for (let mountCount = 0; mountCount < 2; mountCount += 1) {
      mount(JSON.parse(JSON.stringify(message)));
      await act(async () => { await Promise.resolve(); });
      expect(screen.queryByText(diagnostic)).toBeNull();
      fireEvent.click(screen.getByRole('button', { name: '查看详情' }));
      expect(screen.getByText('本地错误')).toBeTruthy();
      expect(screen.getByText(diagnostic)).toBeTruthy();
      fireEvent.click(screen.getByRole('button', { name: '收起详情' }));
      expect(screen.queryByText(diagnostic)).toBeNull();
      cleanup();
      resetFailureDetailsCache();
    }
  });

  it('reads the local diagnostic from history when the notice has no snapshot', async () => {
    const diagnostic = '[Errno 13] Permission denied';
    vi.spyOn(modelsApi, 'getTurnProvenance').mockResolvedValue({
      ...record,
      terminal_error: { ...record.terminal_error, reason: 'engine_down', local_error_detail: diagnostic },
    } as TurnProvenance);
    mount();
    fireEvent.click(await screen.findByRole('button', { name: '查看详情' }));
    expect(screen.getByText(diagnostic)).toBeTruthy();
  });

  it.each([null, 'original-turn'])('shows detached replay details without provenance or Retry (%s)', (turnId) => {
    const read = vi.spyOn(modelsApi, 'getTurnProvenance');
    const diagnostic = '[Errno 28] No space left on device';
    const message = {
      ...notice,
      metadata: {
        ...notice.metadata, turn_id: turnId, detached: true, replayed: true,
        local_error_detail: diagnostic,
      },
    } as WorkbenchMessage;
    mount(message);
    fireEvent.click(screen.getByRole('button', { name: '查看详情' }));
    expect(screen.getByText(diagnostic)).toBeTruthy();
    expect(read).not.toHaveBeenCalled();
    expect(isRetryableFailureNotice(message)).toBe(false);
  });

  const copiedFrom = async (open: () => void) => {
    const writeText = vi.fn(async (_text: string) => undefined);
    Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } });
    document.execCommand = vi.fn(() => true);
    vi.stubGlobal('isSecureContext', true);
    open();
    fireEvent.click(await screen.findByRole('button', { name: '查看详情' }));
    fireEvent.click(await screen.findByRole('button', { name: '复制记录' }));
    await vi.waitFor(() => expect(writeText).toHaveBeenCalledTimes(1));
    vi.unstubAllGlobals();
    return Object.entries(JSON.parse(String(writeText.mock.calls[0]?.[0])));
  };
  const broken = {
    ...notice, text: '❌ 这一轮没能保存，请重试。', metadata: { ...notice.metadata, local_error_detail: 'database is locked' },
  } as WorkbenchMessage;

  it('copies why the Turn failed first, in the words of the page, also when the model had answered', async () => {
    const answered = { ...record, outcome: 'served', failed_attempts: [], terminal_error: null, blockers: [] } as TurnProvenance;
    vi.spyOn(modelsApi, 'getTurnProvenance').mockResolvedValue(answered);
    expect(await copiedFrom(() => mount(broken, true, '这一轮没能保存，请重试。'))).toEqual([
      ['error', '这一轮没能保存，请重试。'],
      ['error_detail', 'database is locked'],
      ['turn_id', 'turn-1'],
      ['model_calls', JSON.parse(JSON.stringify(answered))],
    ]);
  });

  it('copies what is known when the record itself cannot be read', async () => {
    vi.spyOn(modelsApi, 'getTurnProvenance').mockRejectedValue(new ApiCallError('provenance_unavailable', 'not found'));
    expect(await copiedFrom(() => mount(broken, true, '这一轮没能保存，请重试。'))).toEqual([
      ['error', '这一轮没能保存，请重试。'],
      ['error_detail', 'database is locked'],
      ['turn_id', 'turn-1'],
    ]);
  });

  it('shares one Sources read across the notices of a transcript', async () => {
    vi.spyOn(modelsApi, 'getTurnProvenance').mockResolvedValue(record);
    const sources = vi.mocked(modelsApi.listSources);
    mount([notice, { ...notice, id: 'second', metadata: { ...notice.metadata, turn_id: 'turn-2' } } as WorkbenchMessage]);
    expect(await screen.findAllByRole('button', { name: '查看详情' })).toHaveLength(2);
    expect(sources).toHaveBeenCalledTimes(1);
  });

  it('expands to the upstream status, error code, reason and message for every attempt', async () => {
    const read = vi.spyOn(modelsApi, 'getTurnProvenance').mockResolvedValue(record);
    mount();
    fireEvent.click(await screen.findByRole('button', { name: '查看详情' }));
    expect(read).toHaveBeenCalledExactlyOnceWith('turn-1');
    expect(screen.getByText('上游 API 拒绝了 grok-4.6 的请求。')).toBeTruthy();
    expect(screen.getByText('xAI 官方 · grok-4.6')).toBeTruthy();
    expect(screen.getByText('429')).toBeTruthy();
    expect(screen.getByText('触发限流')).toBeTruthy();
    expect(screen.getByText('Rate limit reached: 60 requests per minute')).toBeTruthy();
    // A source the Sources list no longer names still shows its stable id.
    expect(screen.getByText('src_b · grok-4.6-beta')).toBeTruthy();
    expect(screen.getByText('400')).toBeTruthy();
    expect(screen.getByText('model_not_found')).toBeTruthy();
    expect(screen.getByText('请求参数被拒绝')).toBeTruthy();
    expect(screen.getByText('The model grok-4.6-beta does not exist')).toBeTruthy();
    expect(screen.getByText(/供应商已不存在/)).toBeTruthy();
    expect(screen.getByText(/由上游供应商的 API 返回/)).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: '收起详情' }));
    expect(screen.queryByText('429')).toBeNull();
  });

  it('renders the set_aside reason as not usable in this version', async () => {
    vi.spyOn(modelsApi, 'getTurnProvenance').mockResolvedValue({
      ...record,
      outcome: 'no_candidate',
      terminal_error: null,
      failed_attempts: [{ ...record.failed_attempts[0], reason: 'set_aside', http_status: null, upstream_detail: undefined }],
      model_supply_state: 'interrupted',
      blockers: [],
    });
    mount();
    fireEvent.click(await screen.findByRole('button', { name: '查看详情' }));
    expect(screen.getByText('当前版本用不了')).toBeTruthy();
    expect(screen.queryByText('尚未配置路由')).toBeNull();
  });

  it.each([
    new ApiCallError('provenance_unavailable', 'models.provenance.direct_mode'),
    new ApiCallError('provenance_unavailable', 'models.provenance.attribution_ambiguous'),
    new ApiCallError('turn_not_found', 'not found'),
    new Error('offline'),
  ])('offers no details when the record cannot be shown (%s)', async (error) => {
    const read = vi.spyOn(modelsApi, 'getTurnProvenance').mockRejectedValue(error);
    mount();
    await act(async () => { await Promise.resolve(); });
    expect(read).toHaveBeenCalledOnce();
    expect(screen.queryByRole('button', { name: '查看详情' })).toBeNull();
  });

  it('reads again once a live notice\'s Turn has been settled', async () => {
    vi.useFakeTimers();
    try {
      const read = vi.spyOn(modelsApi, 'getTurnProvenance')
        .mockRejectedValueOnce(new ApiCallError('turn_not_found', 'not found'))
        .mockResolvedValue(record);
      mount();
      await act(async () => { await Promise.resolve(); });
      expect(screen.queryByRole('button', { name: '查看详情' })).toBeNull();
      await act(async () => { await vi.advanceTimersByTimeAsync(1_000); });
      expect(read).toHaveBeenCalledTimes(2);
      expect(screen.getByRole('button', { name: '查看详情' })).toBeTruthy();
    } finally {
      vi.useRealTimers();
    }
  });

  it('labels a network attempt\'s text as a connection error, not an upstream answer', async () => {
    vi.spyOn(modelsApi, 'getTurnProvenance').mockResolvedValue({
      ...record,
      outcome: 'exhausted',
      failed_attempts: [{
        source_id: 'src_a', configured_model_id: 'grok-4.6', channel: 'hub', reason: 'network',
        upstream_detail: 'read tcp 10.0.0.2:443: i/o timeout',
      }],
      terminal_error: null,
    } as unknown as TurnProvenance);
    mount();
    fireEvent.click(await screen.findByRole('button', { name: '查看详情' }));
    expect(screen.getByText('read tcp 10.0.0.2:443: i/o timeout')).toBeTruthy();
    expect(screen.getByText(/连接错误/)).toBeTruthy();
    expect(screen.queryByText(/上游返回/)).toBeNull();
    expect(screen.queryByText(/由上游供应商的 API 返回/)).toBeNull();
  });

  it.each([
    ['stalled', '模型请求等待数据超时', {}],
    ['ProviderProtocolViolation', 'ProviderProtocolViolation', {}],
    ['stalled', '模型请求等待数据超时', {
      http_status: 418, upstream_error_code: 'invalid_request_error', upstream_detail: 'untrusted mixed record',
    }],
  ])('shows a backend-reported %s failure as the backend\'s diagnostic, never an upstream answer', async (kind, shown, upstreamFields) => {
    vi.spyOn(modelsApi, 'getTurnProvenance').mockResolvedValue({
      ...record,
      agent: 'vibey',
      failed_attempts: [],
      terminal_error: {
        source_id: 'src_b', configured_model_id: 'grok-4.6-beta', channel: 'hub', reason: 'backend_error',
        stream_started: null, error_kind: kind, backend_error_detail: 'provider sent no data for 600s',
        ...upstreamFields,
      },
      blockers: [],
    } as unknown as TurnProvenance);
    mount();
    fireEvent.click(await screen.findByRole('button', { name: '查看详情' }));
    expect(screen.getByText('grok-4.6 的请求失败了，原因见下方。')).toBeTruthy();
    expect(screen.getByText('Agent 后端报告了失败')).toBeTruthy();
    expect(screen.getByText(/失败类型/)).toBeTruthy();
    expect(screen.getByText(shown)).toBeTruthy();
    expect(screen.getByText(/Agent 后端报告:/)).toBeTruthy();
    expect(screen.getByText('provider sent no data for 600s')).toBeTruthy();
    expect(screen.queryByText(/上游返回/)).toBeNull();
    expect(screen.queryByText(/上游 API 拒绝/)).toBeNull();
    expect(screen.queryByText(/由上游供应商的 API 返回/)).toBeNull();
    expect(screen.queryByText('418')).toBeNull();
    expect(screen.queryByText('invalid_request_error')).toBeNull();
    expect(screen.queryByText('untrusted mixed record')).toBeNull();
  });

  it('names Avibe-side terminal failures and localizes every blocker reason', async () => {
    vi.spyOn(modelsApi, 'getTurnProvenance').mockResolvedValue({
      ...record,
      failed_attempts: [],
      terminal_error: {
        ...record.terminal_error, reason: 'engine_down', http_status: null, upstream_error_code: null,
        upstream_detail: undefined,
      },
      blockers: [{ source_id: 'src_a', model_id: 'grok-4.6', reason: 'cooldown' }],
    } as unknown as TurnProvenance);
    mount();
    fireEvent.click(await screen.findByRole('button', { name: '查看详情' }));
    expect(screen.getByText('grok-4.6 的请求失败了，原因见下方。')).toBeTruthy();
    expect(screen.queryByText(/上游 API 拒绝/)).toBeNull();
    expect(screen.queryByText(/由上游供应商的 API 返回/)).toBeNull();
    expect(screen.getByText(/冷却中/)).toBeTruthy();
  });
});
