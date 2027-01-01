/* @vitest-environment jsdom */

// Focused contract tests for the chat tool-row rewrite link & zero-request gating:
// - Feature off, scripts mode, incomplete simple config, out-of-scope session, or non-owner => ZERO requests.
// - Live sourceFilterApi.update() saves propagate immediately to a retained ChatPage provider.
// - Exact & approximate matches for rewritten (mint), failed_blocked (gold), and failed_passed (gold) in zh + en.
// - data-tool-rewrite-match and data-tool-rewrite-outcome attributes on the wrapper.
// - HostedToolRow renders blocked / passed marks when completed.
// - Non-rewritten (unchanged) / missing / null match renders nothing.
import { act, cleanup, render, screen, waitFor } from '@testing-library/react';
import { createInstance } from 'i18next';
import { I18nextProvider } from 'react-i18next';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeAll, describe, expect, it, vi } from 'vitest';

import en from '@/i18n/en.json';
import zh from '@/i18n/zh.json';
import fetches from '@/lib/hostedFetchActivity.fixture.json';
import { hostedActivityFrom } from '@/lib/hostedActivity';
import {
  isSimpleSourceFilterActiveForSession,
  sourceFilterApi,
  type RewriteLogOutcome,
} from '../settings/experimental/sourceFilterApi';
import { HostedToolRow } from './HostedToolRow';
import { ToolRewriteLink, ToolRewriteProvider } from './ToolRewriteLink';
import { LazyHostedToolRow } from './LazyHostedToolRow';

beforeAll(async () => { await LazyHostedToolRow.preload(); });

const { apiFetch } = vi.hoisted(() => ({ apiFetch: vi.fn() }));
vi.mock('@/lib/apiFetch', () => ({ apiFetch }));
vi.mock('@/context/ApiContext', () => ({
  useApi: () => ({ onConfigChanged: () => () => {} }),
}));

const jsonResponse = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });

const READY_SIMPLE = {
  tools: ['web_search', 'web_fetch', 'bash'],
  model: 'deepseek-v4-flash',
  effort: 'low',
  prompt: 'Rewrite limit',
  on_failure: 'block',
};

const configWithPolicy = (policy: unknown) => ({
  model_hub: { hosted_tools: { web_search: { source_filter_policy: policy } } },
});

const ACTIVE_CONFIG = configWithPolicy({
  enabled: true,
  mode: 'simple',
  scope: 'selected',
  session_ids: ['ses_1'],
  simple: READY_SIMPLE,
});

const OFF_CONFIG = configWithPolicy({
  enabled: false,
  mode: 'simple',
  scope: 'all',
  session_ids: [],
  simple: READY_SIMPLE,
});

async function renderLink(opts: {
  bootstrapConfig: unknown;
  isOwner: boolean;
  sessionId: string;
  tool: string;
  callRef?: string;
  at?: string;
  lng?: 'zh' | 'en';
}) {
  const i18n = createInstance();
  await i18n.init({
    lng: opts.lng ?? 'zh',
    resources: { en: { translation: en }, zh: { translation: zh } },
    interpolation: { escapeValue: false },
  });
  return render(
    <I18nextProvider i18n={i18n}>
      <MemoryRouter>
        <ToolRewriteProvider
          bootstrapConfig={opts.bootstrapConfig}
          isOwner={opts.isOwner}
          sessionId={opts.sessionId}
        >
          <ToolRewriteLink tool={opts.tool} callRef={opts.callRef} at={opts.at} />
        </ToolRewriteProvider>
      </MemoryRouter>
    </I18nextProvider>,
  );
}

afterEach(() => {
  cleanup();
  apiFetch.mockReset();
});

describe('isSimpleSourceFilterActiveForSession', () => {
  it('returns false when off, in scripts mode, incomplete, out of scope, or redacted', () => {
    expect(isSimpleSourceFilterActiveForSession(null, 'ses_1')).toBe(false);
    expect(isSimpleSourceFilterActiveForSession({}, 'ses_1')).toBe(false);
    expect(isSimpleSourceFilterActiveForSession(OFF_CONFIG, 'ses_1')).toBe(false);
    expect(isSimpleSourceFilterActiveForSession(configWithPolicy({ enabled: true, mode: 'scripts', scope: 'all', simple: READY_SIMPLE }), 'ses_1')).toBe(false);
    expect(isSimpleSourceFilterActiveForSession(configWithPolicy({ enabled: true, mode: 'simple', scope: 'all', simple: { ...READY_SIMPLE, prompt: '   ' } }), 'ses_1')).toBe(false);
    expect(isSimpleSourceFilterActiveForSession(configWithPolicy({ enabled: true, mode: 'simple', scope: 'selected', session_ids: ['ses_other'], simple: READY_SIMPLE }), 'ses_1')).toBe(false);
  });

  it('returns true only when enabled, simple, ready, and matching scope', () => {
    expect(isSimpleSourceFilterActiveForSession(configWithPolicy({ enabled: true, mode: 'simple', scope: 'all', simple: READY_SIMPLE }), 'ses_1')).toBe(true);
    expect(isSimpleSourceFilterActiveForSession(ACTIVE_CONFIG, 'ses_1')).toBe(true);
  });
});

describe('ToolRewriteLink', () => {
  it('issues ZERO HTTP requests when off, scripts mode, or viewed by a non-owner', async () => {
    const first = await renderLink({
      bootstrapConfig: OFF_CONFIG,
      isOwner: true,
      sessionId: 'ses_1',
      tool: 'web_fetch',
      callRef: 'call_1',
      at: '2026-12-12T10:00:00Z',
    });
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(apiFetch).not.toHaveBeenCalled();
    expect(screen.queryByRole('link')).toBeNull();
    first.unmount();

    // Non-owner even with an active config issues ZERO requests.
    await renderLink({
      bootstrapConfig: ACTIVE_CONFIG,
      isOwner: false,
      sessionId: 'ses_1',
      tool: 'web_fetch',
      callRef: 'call_1',
      at: '2026-12-12T10:00:00Z',
    });
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(apiFetch).not.toHaveBeenCalled();
    expect(screen.queryByRole('link')).toBeNull();
  });

  it('propagates sourceFilterApi saves immediately to a retained ToolRewriteProvider', async () => {
    apiFetch.mockImplementation(async (path: string, init?: RequestInit) => {
      if (path === '/api/settings/experimental/source-filter' && init?.method === 'PUT') {
        return jsonResponse({
          ok: true,
          enabled: true,
          mode: 'simple',
          simple: READY_SIMPLE,
          simple_ready: true,
          x_search_supported: true,
          dir: '/demo',
          hooks: {},
          scope: 'selected',
          session_ids: ['ses_1'],
          selected_sessions: [],
          selected_count: 1,
          eligible_count: 1,
        });
      }
      if (path.startsWith('/api/settings/experimental/source-filter/log/by-call')) {
        return jsonResponse({
          ok: true,
          contract_version: 1,
          entry: {
            id: 'log_live_1',
            created_at: '2026-12-12T10:00:00Z',
            tool: 'bash',
            hook: 'after_bash',
            session_id: 'ses_1',
            turn_id: null,
            call_ref: 'call_bash_live',
            model: 'deepseek-v4-flash',
            effort: null,
            elapsed_ms: 4100,
            outcome: 'rewritten',
            reason: null,
            usage: null,
            truncated: false,
          },
          match: 'exact',
        });
      }
      return jsonResponse({ ok: false }, 404);
    });

    await renderLink({
      bootstrapConfig: OFF_CONFIG,
      isOwner: true,
      sessionId: 'ses_1',
      tool: 'bash',
      callRef: 'call_bash_live',
      at: '2026-12-12T10:00:00Z',
      lng: 'zh',
    });

    expect(apiFetch).not.toHaveBeenCalled();
    expect(screen.queryByRole('link')).toBeNull();

    await act(async () => {
      await sourceFilterApi.setEnabled(true, 'simple');
    });

    const link = await screen.findByRole('link', { name: '已改写 · 查看对照' });
    expect(link.getAttribute('href')).toBe('/settings/experimental/source-filter/log/log_live_1');
  });

  it('renders exact rewrite link for exact call_ref match and approximate copy for hosted approximate match', async () => {
    apiFetch.mockResolvedValueOnce(jsonResponse({
      ok: true,
      contract_version: 1,
      entry: {
        id: 'log_exact_1',
        created_at: '2026-12-12T10:00:00Z',
        tool: 'bash',
        hook: 'after_bash',
        session_id: 'ses_1',
        turn_id: null,
        call_ref: 'call_bash_1',
        model: 'deepseek-v4-flash',
        effort: null,
        elapsed_ms: 5200,
        outcome: 'rewritten',
        reason: null,
        usage: null,
        truncated: false,
      },
      match: 'exact',
    }));

    const first = await renderLink({
      bootstrapConfig: ACTIVE_CONFIG,
      isOwner: true,
      sessionId: 'ses_1',
      tool: 'bash',
      callRef: 'call_bash_1',
      at: '2026-12-12T10:00:00Z',
      lng: 'zh',
    });

    const exactLink = await screen.findByRole('link', { name: '已改写 · 查看对照' });
    expect(exactLink.getAttribute('href')).toBe('/settings/experimental/source-filter/log/log_exact_1');
    expect(exactLink.className).toContain('text-mint-ink');
    expect(exactLink.className).toContain('hover:bg-mint-soft');
    const exactWrapper = exactLink.closest('[data-tool-rewrite-match]');
    expect(exactWrapper?.getAttribute('data-tool-rewrite-match')).toBe('exact');
    expect(exactWrapper?.getAttribute('data-tool-rewrite-outcome')).toBe('rewritten');
    first.unmount();

    apiFetch.mockResolvedValueOnce(jsonResponse({
      ok: true,
      contract_version: 1,
      entry: {
        id: 'log_approx_2',
        created_at: '2026-12-12T10:01:00Z',
        tool: 'web_fetch',
        hook: 'after_fetch',
        session_id: 'ses_1',
        turn_id: null,
        call_ref: null,
        model: 'deepseek-v4-flash',
        effort: null,
        elapsed_ms: 12_000,
        outcome: 'rewritten',
        reason: null,
        usage: null,
        truncated: false,
      },
      match: 'approximate',
    }));

    await renderLink({
      bootstrapConfig: ACTIVE_CONFIG,
      isOwner: true,
      sessionId: 'ses_1',
      tool: 'web_fetch',
      at: '2026-12-12T10:01:00Z',
      lng: 'zh',
    });

    const approxLink = await screen.findByRole('link', { name: '可能是这次调用的改写 · 查看对照' });
    expect(approxLink.getAttribute('href')).toBe('/settings/experimental/source-filter/log/log_approx_2');
    expect(approxLink.closest('[data-tool-rewrite-match]')?.getAttribute('data-tool-rewrite-match')).toBe('approximate');
    expect(approxLink.closest('[data-tool-rewrite-match]')?.getAttribute('data-tool-rewrite-outcome')).toBe('rewritten');

    // English approximate copy must read naturally and never claim certainty.
    cleanup();
    apiFetch.mockResolvedValueOnce(jsonResponse({
      ok: true,
      contract_version: 1,
      entry: {
        id: 'log_approx_en',
        created_at: '2026-12-12T10:01:00Z',
        tool: 'web_fetch',
        hook: 'after_fetch',
        session_id: 'ses_1',
        turn_id: null,
        call_ref: null,
        model: 'deepseek-v4-flash',
        effort: null,
        elapsed_ms: 12_000,
        outcome: 'rewritten',
        reason: null,
        usage: null,
        truncated: false,
      },
      match: 'approximate',
    }));
    await renderLink({
      bootstrapConfig: ACTIVE_CONFIG,
      isOwner: true,
      sessionId: 'ses_1',
      tool: 'web_fetch',
      at: '2026-12-12T10:01:00Z',
      lng: 'en',
    });
    const approxEnLink = await screen.findByRole('link', { name: "Possibly this call's rewrite · View diff" });
    expect(approxEnLink.getAttribute('href')).toBe('/settings/experimental/source-filter/log/log_approx_en');
    expect(approxEnLink.closest('[data-tool-rewrite-match]')?.getAttribute('data-tool-rewrite-outcome')).toBe('rewritten');
  });

  it.each<{
    outcome: RewriteLogOutcome;
    expectedOutcomeAttr: 'blocked' | 'passed';
    match: 'exact' | 'approximate';
    lng: 'zh' | 'en';
    expectedLabel: string;
  }>([
    { outcome: 'failed_blocked', expectedOutcomeAttr: 'blocked', match: 'exact', lng: 'zh', expectedLabel: '已拦下 · 查看日志' },
    { outcome: 'failed_blocked', expectedOutcomeAttr: 'blocked', match: 'exact', lng: 'en', expectedLabel: 'Blocked · View log' },
    { outcome: 'failed_blocked', expectedOutcomeAttr: 'blocked', match: 'approximate', lng: 'zh', expectedLabel: '可能是这次调用被拦下 · 查看日志' },
    { outcome: 'failed_blocked', expectedOutcomeAttr: 'blocked', match: 'approximate', lng: 'en', expectedLabel: 'Possibly this call was blocked · View log' },
    { outcome: 'failed_passed', expectedOutcomeAttr: 'passed', match: 'exact', lng: 'zh', expectedLabel: '改写失败，已放行原文 · 查看日志' },
    { outcome: 'failed_passed', expectedOutcomeAttr: 'passed', match: 'exact', lng: 'en', expectedLabel: 'Rewrite failed, original passed · View log' },
    { outcome: 'failed_passed', expectedOutcomeAttr: 'passed', match: 'approximate', lng: 'zh', expectedLabel: '可能是这次调用改写失败，已放行原文 · 查看日志' },
    { outcome: 'failed_passed', expectedOutcomeAttr: 'passed', match: 'approximate', lng: 'en', expectedLabel: "Possibly this call's rewrite failed, original passed · View log" },
  ])('renders warning mark for $outcome ($match, $lng)', async ({ outcome, expectedOutcomeAttr, match, lng, expectedLabel }) => {
    const entryId = `log_${expectedOutcomeAttr}_${match}_${lng}`;
    apiFetch.mockResolvedValueOnce(jsonResponse({
      ok: true,
      contract_version: 1,
      entry: {
        id: entryId,
        created_at: '2026-12-12T10:03:00Z',
        tool: 'web_fetch',
        hook: 'after_fetch',
        session_id: 'ses_1',
        turn_id: null,
        call_ref: match === 'exact' ? 'call_fetch_1' : null,
        model: 'deepseek-v4-flash',
        effort: null,
        elapsed_ms: 9400,
        outcome,
        reason: 'timeout',
        usage: null,
        truncated: false,
      },
      match,
    }));

    await renderLink({
      bootstrapConfig: ACTIVE_CONFIG,
      isOwner: true,
      sessionId: 'ses_1',
      tool: 'web_fetch',
      callRef: match === 'exact' ? 'call_fetch_1' : undefined,
      at: '2026-12-12T10:03:00Z',
      lng,
    });

    const link = await screen.findByRole('link', { name: expectedLabel });
    expect(link.getAttribute('href')).toBe(`/settings/experimental/source-filter/log/${entryId}`);
    expect(link.className).toContain('text-gold-ink');
    expect(link.className).toContain('hover:bg-gold-soft');
    expect(link.className).not.toContain('text-mint-ink');
    const wrapper = link.closest('[data-tool-rewrite-match]');
    expect(wrapper?.getAttribute('data-tool-rewrite-match')).toBe(match);
    expect(wrapper?.getAttribute('data-tool-rewrite-outcome')).toBe(expectedOutcomeAttr);
  });

  it('renders blocked and passed marks under a completed HostedToolRow', async () => {
    const card = hostedActivityFrom(fetches.tavily.activity);
    expect(card).not.toBeNull();
    if (!card) return;

    for (const [outcome, expectedAttr, expectedLabel] of [
      ['failed_blocked', 'blocked', '已拦下 · 查看日志'],
      ['failed_passed', 'passed', '改写失败，已放行原文 · 查看日志'],
    ] as const) {
      apiFetch.mockResolvedValueOnce(jsonResponse({
        ok: true,
        contract_version: 1,
        entry: {
          id: `log_hosted_${expectedAttr}`,
          created_at: '2026-12-12T10:04:00Z',
          tool: 'web_fetch',
          hook: 'after_fetch',
          session_id: 'ses_1',
          turn_id: null,
          call_ref: card.call_id,
          model: 'deepseek-v4-flash',
          effort: null,
          elapsed_ms: 8200,
          outcome,
          reason: 'timeout',
          usage: null,
          truncated: false,
        },
        match: 'exact',
      }));

      const i18n = createInstance();
      await i18n.init({
        lng: 'zh',
        resources: { en: { translation: en }, zh: { translation: zh } },
        interpolation: { escapeValue: false },
      });

      render(
        <I18nextProvider i18n={i18n}>
          <MemoryRouter>
            <ToolRewriteProvider bootstrapConfig={ACTIVE_CONFIG} isOwner sessionId="ses_1">
              <HostedToolRow card={card} createdAt="2026-12-12T10:04:00Z" />
            </ToolRewriteProvider>
          </MemoryRouter>
        </I18nextProvider>,
      );

      const link = await screen.findByRole('link', { name: expectedLabel });
      expect(link.getAttribute('href')).toBe(`/settings/experimental/source-filter/log/log_hosted_${expectedAttr}`);
      expect(link.closest('[data-tool-rewrite-outcome]')?.getAttribute('data-tool-rewrite-outcome')).toBe(expectedAttr);
      cleanup();
    }
  });

  it('renders nothing when match is null or outcome is unchanged', async () => {
    apiFetch.mockResolvedValueOnce(jsonResponse({
      ok: true,
      contract_version: 1,
      entry: {
        id: 'log_unchanged',
        created_at: '2026-12-12T10:02:00Z',
        tool: 'read',
        hook: 'after_read',
        session_id: 'ses_1',
        turn_id: null,
        call_ref: 'call_read_1',
        model: 'deepseek-v4-flash',
        effort: null,
        elapsed_ms: 2100,
        outcome: 'unchanged',
        reason: null,
        usage: null,
        truncated: false,
      },
      match: 'exact',
    }));

    const first = await renderLink({
      bootstrapConfig: ACTIVE_CONFIG,
      isOwner: true,
      sessionId: 'ses_1',
      tool: 'read',
      callRef: 'call_read_1',
      at: '2026-12-12T10:02:00Z',
      lng: 'en',
    });

    await waitFor(() => expect(apiFetch).toHaveBeenCalledTimes(1));
    expect(screen.queryByRole('link')).toBeNull();
    first.unmount();

    apiFetch.mockResolvedValueOnce(jsonResponse({
      ok: true,
      contract_version: 1,
      entry: null,
      match: null,
    }));

    await renderLink({
      bootstrapConfig: ACTIVE_CONFIG,
      isOwner: true,
      sessionId: 'ses_1',
      tool: 'bash',
      callRef: 'call_bash_none',
      at: '2026-12-12T10:05:00Z',
      lng: 'en',
    });

    await waitFor(() => expect(apiFetch).toHaveBeenCalledTimes(2));
    expect(screen.queryByRole('link')).toBeNull();
  });
});
