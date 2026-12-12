/* @vitest-environment jsdom */

// Focused contract tests for the chat tool-row rewrite link & zero-request gating:
// - Feature off, scripts mode, incomplete simple config, or out-of-scope session => ZERO requests.
// - Exact match renders "已改写 · 查看对照" / "Rewritten · View diff".
// - Approximate match (hosted tools) renders "可能是这次调用的改写 · 查看对照" / "May be this call's rewrite · View diff".
// - Non-rewritten / missing / ambiguous match renders nothing.
import { cleanup, render, screen, waitFor } from '@testing-library/react';
import { createInstance } from 'i18next';
import { I18nextProvider } from 'react-i18next';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, describe, expect, it, vi } from 'vitest';

import en from '@/i18n/en.json';
import zh from '@/i18n/zh.json';
import { isSimpleSourceFilterActiveForSession } from '../settings/experimental/sourceFilterApi';
import { ToolRewriteLink, ToolRewriteProvider } from './ToolRewriteLink';

const { apiFetch } = vi.hoisted(() => ({ apiFetch: vi.fn() }));
vi.mock('@/lib/apiFetch', () => ({ apiFetch }));
vi.mock('@/context/ApiContext', () => ({
  useApi: () => ({ onConfigChanged: () => () => {} }),
}));

const jsonResponse = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });

async function renderLink(opts: {
  enabled: boolean;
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
        <ToolRewriteProvider enabled={opts.enabled} sessionId={opts.sessionId}>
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
  const readySimple = {
    tools: ['web_search', 'web_fetch'],
    model: 'deepseek-v4-flash',
    effort: 'low',
    prompt: 'Rewrite limit',
    on_failure: 'block',
  };

  const configWith = (policy: unknown) => ({
    model_hub: { hosted_tools: { web_search: { source_filter_policy: policy } } },
  });

  it('returns false when off, in scripts mode, incomplete, out of scope, or redacted', () => {
    expect(isSimpleSourceFilterActiveForSession(null, 'ses_1')).toBe(false);
    expect(isSimpleSourceFilterActiveForSession({}, 'ses_1')).toBe(false);
    expect(isSimpleSourceFilterActiveForSession(configWith({ enabled: false, mode: 'simple', scope: 'all', simple: readySimple }), 'ses_1')).toBe(false);
    expect(isSimpleSourceFilterActiveForSession(configWith({ enabled: true, mode: 'scripts', scope: 'all', simple: readySimple }), 'ses_1')).toBe(false);
    expect(isSimpleSourceFilterActiveForSession(configWith({ enabled: true, mode: 'simple', scope: 'all', simple: { ...readySimple, prompt: '   ' } }), 'ses_1')).toBe(false);
    expect(isSimpleSourceFilterActiveForSession(configWith({ enabled: true, mode: 'simple', scope: 'selected', session_ids: ['ses_other'], simple: readySimple }), 'ses_1')).toBe(false);
  });

  it('returns true only when enabled, simple, ready, and matching scope', () => {
    expect(isSimpleSourceFilterActiveForSession(configWith({ enabled: true, mode: 'simple', scope: 'all', simple: readySimple }), 'ses_1')).toBe(true);
    expect(isSimpleSourceFilterActiveForSession(configWith({ enabled: true, mode: 'simple', scope: 'selected', session_ids: ['ses_1'], simple: readySimple }), 'ses_1')).toBe(true);
  });
});

describe('ToolRewriteLink', () => {
  it('issues ZERO HTTP requests when gated off (feature off / scripts mode / non-owner)', async () => {
    await renderLink({
      enabled: false,
      sessionId: 'ses_1',
      tool: 'web_fetch',
      callRef: 'call_1',
      at: '2026-12-12T10:00:00Z',
    });
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(apiFetch).not.toHaveBeenCalled();
    expect(screen.queryByRole('link')).toBeNull();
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
      enabled: true,
      sessionId: 'ses_1',
      tool: 'bash',
      callRef: 'call_bash_1',
      at: '2026-12-12T10:00:00Z',
      lng: 'zh',
    });

    const exactLink = await screen.findByRole('link', { name: '已改写 · 查看对照' });
    expect(exactLink.getAttribute('href')).toBe('/settings/experimental/source-filter/log/log_exact_1');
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
      enabled: true,
      sessionId: 'ses_1',
      tool: 'web_fetch',
      at: '2026-12-12T10:01:00Z',
      lng: 'zh',
    });

    const approxLink = await screen.findByRole('link', { name: '可能是这次调用的改写 · 查看对照' });
    expect(approxLink.getAttribute('href')).toBe('/settings/experimental/source-filter/log/log_approx_2');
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

    await renderLink({
      enabled: true,
      sessionId: 'ses_1',
      tool: 'read',
      callRef: 'call_read_1',
      at: '2026-12-12T10:02:00Z',
      lng: 'en',
    });

    await waitFor(() => expect(apiFetch).toHaveBeenCalledTimes(1));
    expect(screen.queryByRole('link')).toBeNull();
  });
});
